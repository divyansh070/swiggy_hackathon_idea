"""Plan a group meal within budget, read Swiggy's real bill, then empty the cart. Never orders.

python -m src.plan_meal --query thali --people 3 --budget 450 --veg [--address-index 0]
    [--sort value|cheapest] [--dump-cart]
"""
import argparse
import json
from datetime import datetime
from pathlib import Path

import anyio

from .budget_engine import SORTS, estimate_to_pay, load_tax_model, rank_candidates, split

ROOT = Path(__file__).resolve().parent.parent
SAMPLES_PATH = ROOT / "data" / "cart_samples.jsonl"
DUMP_DIR = ROOT / "docs" / "samples"  # gitignored: raw carts carry names and addresses
MAX_ATTEMPTS = 3
MAX_SEARCH_PAGES = 3


class CartNotEmpty(RuntimeError):
    pass


def fees_per_person(pricing: dict, people: int) -> float:
    """Everything on top of the food (delivery, taxes, fees), per head."""
    return round((pricing["to_pay"] - pricing["item_total"]) / people, 2)


def record_sample(pricing: dict, people: int, restaurant_id, path: Path = SAMPLES_PATH) -> dict:
    """Append the bill numbers for refit_tax. Only ID kept: the restaurant's (public)."""
    row = {
        "restaurant_id": str(restaurant_id),
        "item_total": float(pricing["item_total"]),
        "delivery": float(pricing.get("delivery_charge", 0)),
        "taxes_and_charges": float(pricing["taxes_and_charges"]),
        "to_pay": float(pricing["to_pay"]),
        "people": people,
        "fees_per_person": fees_per_person(pricing, people),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(row) + "\n")
    return row


async def _search(sw, query, address_id, veg):
    items, offset = [], 0
    for _ in range(MAX_SEARCH_PAGES):
        args = {"query": query, "addressId": address_id, "offset": offset}
        if veg:
            args["vegFilter"] = 1
        page = await sw.call("search_menu", **args)
        items += page.get("items", [])
        if not page.get("hasMore"):
            break
        offset = page["nextOffset"]
    return items


def load_samples(path: Path = SAMPLES_PATH) -> list:
    """Rows of cart_samples.jsonl; [] if the file doesn't exist yet."""
    if not Path(path).exists():
        return []
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def dump_cart(raw: dict, dump_dir: Path, stamp: str, attempt: int) -> Path:
    """Write get_food_cart's raw structured content, one file per bill read."""
    dump_dir.mkdir(parents=True, exist_ok=True)
    path = dump_dir / f"cart_{stamp}_{attempt}.json"
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
    return path


async def plan(sw, query, people, budget, veg, address_index=0, sort_by="value",
               samples_path: Path = SAMPLES_PATH, out=print, dump_dir: Path | None = None) -> dict | None:
    """Returns the chosen cart with its real bill, or None if nothing fit.

    dump_dir: if set, every get_food_cart bill read is also saved there raw.
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    addresses = (await sw.call("get_addresses"))["addresses"]
    if not 0 <= address_index < len(addresses):
        raise ValueError(f"--address-index must be 0..{len(addresses) - 1}")
    addr = addresses[address_index]
    address_id = addr["id"]
    out(f"Delivering to saved address #{address_index} ({addr.get('addressTag', '?')})")

    model = load_tax_model()
    items = await _search(sw, query, address_id, veg)
    carts = rank_candidates(items, budget, people, veg, sort_by=sort_by, model=model)
    out(f"{len(items)} dishes found, {len(carts)} restaurants fit ₹{budget} on estimate")
    if not carts:
        return None

    # The flush below would also wipe a cart the user built themselves: refuse instead.
    existing = await sw.call("get_food_cart", addressId=address_id)
    if (existing.get("data") or {}).get("items"):
        raise CartNotEmpty("Your Swiggy cart already has items. Empty it yourself, then rerun.")

    try:
        for attempt, cart in enumerate(carts[:MAX_ATTEMPTS], 1):
            rid, name = cart["restaurant_id"], cart["restaurant_name"]
            menu = await sw.call("get_restaurant_menu", restaurantId=rid, addressId=address_id, pageSize=1)
            if not menu["restaurant"].get("isOpen"):
                out(f"- {name}: closed, skipping")
                continue
            await sw.call("update_food_cart", restaurantId=rid, restaurantName=name,
                          cartItems=cart["cartItems"], addressId=address_id)
            raw = await sw.call("get_food_cart", addressId=address_id, restaurantName=name)
            if dump_dir is not None:
                out(f"- raw cart saved to {dump_cart(raw, dump_dir, stamp, attempt)}")
            data = raw["data"]
            want = {str(i["menu_item_id"]): i["quantity"] for i in cart["cartItems"]}
            got = {str(i["menu_item_id"]): i["quantity"] for i in (data or {}).get("items", [])}
            if not data or got != want:
                out(f"- {name}: cart didn't match what we added ({got}), skipping")
                continue
            p = data["pricing"]
            record_sample(p, people, rid, samples_path)
            est = estimate_to_pay(p["item_total"], p.get("delivery_charge", 0), model, rid)
            if p["to_pay"] > budget:
                out(f"- {name}: real bill ₹{p['to_pay']} is over ₹{budget}, trying next")
                continue
            _print_bill(out, cart, p, est, budget, people, model)
            return {**cart, "pricing": p, "estimate_actual_delivery": est}
        out(f"No cart under ₹{budget} in the top {MAX_ATTEMPTS} candidates.")
        return None
    finally:
        await sw.call("flush_food_cart")
        out("Cart emptied (no order placed).")


def _print_bill(out, cart, p, est, budget, people, model):
    out(f"\n{cart['restaurant_name']}: {cart['cartItems'][0]['quantity']} x {cart['dish']}")
    out(f"  Item total        ₹{p['item_total']}")
    out(f"  Delivery          ₹{p.get('delivery_charge', 0)}")
    out(f"  Taxes & charges   ₹{p['taxes_and_charges']}")
    out(f"  To pay            ₹{p['to_pay']}  (budget ₹{budget}, ₹{budget - p['to_pay']:.2f} left)")
    out(f"  Fees per person   ₹{fees_per_person(p, people):.2f}")
    out(f"  Ranking estimate  ₹{cart['est_to_pay']} (assumed ₹{model['assumed_delivery']:g} delivery);"
        f" with the real delivery ₹{est} ({est - p['to_pay']:+.2f} vs real)")
    shares = split(p["to_pay"], [f"Person {i + 1}" for i in range(people)])
    out("  Split: " + ", ".join(f"{m} ₹{s:.2f}" for m, s in shares.items()))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--query", required=True)
    ap.add_argument("--people", type=int, required=True)
    ap.add_argument("--budget", type=float, required=True)
    ap.add_argument("--veg", action="store_true")
    ap.add_argument("--address-index", type=int, default=0)
    ap.add_argument("--sort", choices=SORTS, default="value")
    ap.add_argument("--dump-cart", action="store_true",
                    help="save each raw get_food_cart response to docs/samples/ (gitignored)")
    a = ap.parse_args(argv)
    if a.people < 1 or a.budget <= 0:
        ap.error("--people must be >= 1 and --budget > 0")

    from .swiggy_client import SwiggyFood  # keeps tests free of the network stack

    async def run():
        async with SwiggyFood() as sw:
            await plan(sw, a.query, a.people, a.budget, a.veg, a.address_index, a.sort,
                       dump_dir=DUMP_DIR if a.dump_cart else None)

    anyio.run(run)


if __name__ == "__main__":
    main()
