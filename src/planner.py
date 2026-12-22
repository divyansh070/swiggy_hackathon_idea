"""Plan a group meal within budget against Swiggy's real bill. Never orders; always empties the cart.

plan(client, ...) works with any client that has `async call(tool, **args) -> dict`
(src.swiggy_client.SwiggyFood, or a fake in tests).
"""
import json
from datetime import datetime
from pathlib import Path

from .budget_engine import estimate_to_pay, load_tax_model, rank_candidates, split

ROOT = Path(__file__).resolve().parent.parent
SAMPLES_PATH = ROOT / "data" / "cart_samples.jsonl"
DUMP_DIR = ROOT / "docs" / "samples"  # gitignored: raw carts carry names and addresses
MAX_ATTEMPTS = 3
MAX_SEARCH_PAGES = 3


class CartNotEmpty(RuntimeError):
    """The user's Swiggy cart already has items; we won't touch (or flush) it."""


class NoFit(RuntimeError):
    """No candidate's real bill fit the budget."""


BILL_KEYS = ("item_total", "delivery_charge", "taxes_and_charges", "to_pay")


def bill_of(data: dict) -> dict:
    """The real bill from get_food_cart's data: pricing + live coupon discount."""
    p = data["pricing"]
    return {**{k: p.get(k, 0) for k in BILL_KEYS},
            "discount": float((data.get("offers") or {}).get("coupon_discount") or 0)}


def cart_lines(data: dict) -> list:
    """Line items without anything personal: id, name, qty, Swiggy's price for the line."""
    return [{"menu_item_id": str(i["menu_item_id"]), "name": i.get("name"), "quantity": i["quantity"],
             "final_price": i.get("final_price", i.get("total")), "in_stock": i.get("in_stock", 1)}
            for i in (data or {}).get("items", [])]


async def address_for(client, address_index: int) -> dict:
    """get_addresses first (CLAUDE.md); every ID comes from this result."""
    addresses = (await client.call("get_addresses"))["addresses"]
    if not 0 <= address_index < len(addresses):
        raise ValueError(f"address_index must be 0..{len(addresses) - 1}")
    return addresses[address_index]


async def require_empty_cart(client, address_id) -> None:
    """Our flush would also wipe a cart the user built themselves: refuse instead."""
    existing = await client.call("get_food_cart", addressId=address_id)
    if (existing.get("data") or {}).get("items"):
        raise CartNotEmpty("The Swiggy cart already has items. Empty it in the app, then retry.")


async def flush_and_verify(client, address_id) -> bool:
    """Empty the cart, then read it back: True only if Swiggy says it is empty."""
    await client.call("flush_food_cart")
    left = await client.call("get_food_cart", addressId=address_id)
    return not (left.get("data") or {}).get("items")


MAX_COUPON_TRIES = 3


def coupon_candidates(resp: dict) -> list:
    """Codes from fetch_food_coupons, best hinted discount first; ones marked not applicable dropped.
    Field names are read defensively: live runs so far returned no coupons (COD-only filter), and the
    discount that counts is the one the cart reports after apply_food_coupon, not this hint."""
    seen, out = set(), []
    for sec in resp.get("coupon_sections") or []:
        for c in sec.get("coupons") or sec.get("items") or []:
            code = c.get("coupon_code") or c.get("code") or c.get("couponCode")
            ok = c.get("is_applicable", c.get("isApplicable", c.get("applicable", True)))
            if not code or ok is False or code in seen:
                continue
            seen.add(code)
            hint = c.get("discount_amount") or c.get("discountAmount") or c.get("discount") or 0
            out.append((code, float(hint) if isinstance(hint, (int, float)) else 0.0))
    return sorted(out, key=lambda x: -x[1])


async def _best_coupon(client, address_id, restaurant_id, restaurant_name):
    """Try up to MAX_COUPON_TRIES live coupons; leave the best one (real discount > 0) applied.
    Returns (code, cart data) or (None, None)."""
    cands = coupon_candidates(await client.call("fetch_food_coupons", restaurantId=restaurant_id,
                                                addressId=address_id))[:MAX_COUPON_TRIES]
    best, last = (0.0, None, None), None
    for code, _ in cands:
        try:
            await client.call("apply_food_coupon", couponCode=code, addressId=address_id)
        except RuntimeError:
            continue  # Swiggy refused this code for this cart
        last = code
        data = (await client.call("get_food_cart", addressId=address_id, restaurantName=restaurant_name))["data"]
        if data and bill_of(data)["discount"] > best[0]:
            best = (bill_of(data)["discount"], code, data)
    if best[1] and best[1] != last:  # a later, worse code replaced it: put the best back
        await client.call("apply_food_coupon", couponCode=best[1], addressId=address_id)
        best = (*best[:2], (await client.call("get_food_cart", addressId=address_id,
                                              restaurantName=restaurant_name))["data"])
    return (best[1], best[2]) if best[1] else (None, None)


async def price_cart(client, address_id, restaurant_id, restaurant_name, cart_items: list,
                     coupons: bool = False, log=lambda msg: None) -> dict:
    """Build this exact cart, read Swiggy's real bill (and, with coupons, the bill after the best live
    coupon), flush, verify empty. Never orders.

    Returns {bill, lines, cart_empty_after_flush} plus, with coupons, {bill_before, coupon}.
    Raises CartNotEmpty before touching a cart that already has the user's items.
    """
    await require_empty_cart(client, address_id)
    try:
        await client.call("update_food_cart", restaurantId=restaurant_id, restaurantName=restaurant_name,
                          cartItems=cart_items, addressId=address_id)
        data = (await client.call("get_food_cart", addressId=address_id, restaurantName=restaurant_name))["data"]
        out = {"bill": bill_of(data) if data else None, "lines": cart_lines(data)}
        if coupons and data:
            code, after = await _best_coupon(client, address_id, restaurant_id, restaurant_name)
            out["bill_before"] = out["bill"]
            out["coupon"] = {"code": code, "discount": bill_of(after)["discount"]} if code else None
            if after:
                out.update(bill=bill_of(after), lines=cart_lines(after))
    finally:
        empty = await flush_and_verify(client, address_id)
        log("Cart emptied (no order placed)." if empty else "WARNING: cart not empty after flush")
    return {**out, "cart_empty_after_flush": empty}


def diff_bill(old: dict, new: dict, want: dict, lines: list) -> dict:
    """What changed between the bill we showed and a fresh one. want: {menu_item_id: qty}."""
    got = {l["menu_item_id"]: l["quantity"] for l in lines if l.get("in_stock", 1)}
    missing = sorted(i for i in want if got.get(i, 0) < want[i])
    changed = {k: {"was": old.get(k), "now": new.get(k)}
               for k in ("item_total", "to_pay") if new and old.get(k) != new.get(k)}
    return {"changed": bool(changed or missing or not new), "prices": changed, "out_of_stock": missing}


def fees_per_person(pricing: dict, people: int) -> float:
    """Everything on top of the food (delivery, taxes, fees), per head."""
    return round((pricing["to_pay"] - pricing["item_total"]) / people, 2)


def record_sample(pricing: dict, people: int, restaurant_id, path: Path = SAMPLES_PATH,
                  item_count: int | None = None) -> dict:
    """Append the bill numbers for refit_tax. Only ID kept: the restaurant's (public)."""
    row = {
        "restaurant_id": str(restaurant_id),
        "item_total": float(pricing["item_total"]),
        "delivery": float(pricing.get("delivery_charge", 0)),
        "taxes_and_charges": float(pricing["taxes_and_charges"]),
        "to_pay": float(pricing["to_pay"]),
        "people": people,
        "item_count": item_count if item_count is not None else people,  # one dish x people
        "fees_per_person": fees_per_person(pricing, people),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(row) + "\n")
    return row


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


async def _search(client, query, address_id, veg):
    items, offset = [], 0
    for _ in range(MAX_SEARCH_PAGES):
        args = {"query": query, "addressId": address_id, "offset": offset}
        if veg:
            args["vegFilter"] = 1
        page = await client.call("search_menu", **args)
        items += page.get("items", [])
        if not page.get("hasMore"):
            break
        offset = page["nextOffset"]
    return items


async def plan(client, query: str, people: int, budget: float, veg: bool, sort: str = "value",
               address_index: int = 0, *, samples_path: Path = SAMPLES_PATH,
               dump_dir: Path | None = None, log=lambda msg: None) -> dict:
    """Find the best cart whose REAL to_pay fits the budget.

    Returns {restaurant, items, bill, fees_per_person, split, estimate, people, query, address}.
    Raises NoFit if nothing fits, CartNotEmpty if the user's cart already has items,
    ValueError on bad input. The Swiggy cart is always flushed once we've touched it.
    dump_dir: if set, every get_food_cart bill read is also saved there raw.
    """
    if people < 1 or budget <= 0:
        raise ValueError("people must be >= 1 and budget > 0")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    addr = await address_for(client, address_index)
    address_id = addr["id"]
    log(f"Delivering to saved address #{address_index} ({addr.get('addressTag', '?')})")

    model = load_tax_model()
    items = await _search(client, query, address_id, veg)
    carts = rank_candidates(items, budget, people, veg, sort_by=sort, model=model)
    log(f"{len(items)} dishes found, {len(carts)} restaurants fit ₹{budget:g} on estimate")
    if not carts:
        raise NoFit(f"no {query!r} cart for {people} is estimated under ₹{budget:g}")

    await require_empty_cart(client, address_id)
    menu_prices = {str(i["menu_item_id"]): i["price"] for i in items}
    result = None
    try:
        for attempt, cart in enumerate(carts[:MAX_ATTEMPTS], 1):
            rid, name = cart["restaurant_id"], cart["restaurant_name"]
            menu = await client.call("get_restaurant_menu", restaurantId=rid, addressId=address_id, pageSize=1)
            if not menu["restaurant"].get("isOpen"):
                log(f"- {name}: closed, skipping")
                continue
            await client.call("update_food_cart", restaurantId=rid, restaurantName=name,
                              cartItems=cart["cartItems"], addressId=address_id)
            raw = await client.call("get_food_cart", addressId=address_id, restaurantName=name)
            if dump_dir is not None:
                log(f"- raw cart saved to {dump_cart(raw, dump_dir, stamp, attempt)}")
            data = raw["data"]
            want = {str(i["menu_item_id"]): i["quantity"] for i in cart["cartItems"]}
            got = {str(i["menu_item_id"]): i["quantity"] for i in (data or {}).get("items", [])}
            if not data or got != want:
                log(f"- {name}: cart didn't match what we added ({got}), skipping")
                continue
            p = data["pricing"]
            record_sample(p, people, rid, samples_path, item_count=sum(got.values()))
            if p["to_pay"] > budget:
                log(f"- {name}: real bill ₹{p['to_pay']} is over ₹{budget:g}, trying next")
                continue
            bill = {k: p.get(k, 0) for k in BILL_KEYS}
            result = {
                "restaurant": {"id": str(rid), "name": name},
                "items": [{**i, "name": cart["dish"]} for i in cart["cartItems"]],
                "bill": bill,
                "fees_per_person": fees_per_person(p, people),
                "split": split(p["to_pay"], [f"Person {i + 1}" for i in range(people)]),
                "estimate": {
                    "ranking": cart["est_to_pay"],
                    "assumed_delivery": model["assumed_delivery"],
                    "with_real_delivery": estimate_to_pay(p["item_total"], p.get("delivery_charge", 0), model, rid,
                                                         sum(got.values())),
                },
                "people": people,
                "query": query,
                "address": {"index": address_index, "tag": addr.get("addressTag")},
                "cart_lines": cart_lines(data),
                "menu_prices": {i: menu_prices.get(i) for i in want},
                "discount": bill_of(data)["discount"],
            }
            break
        else:
            raise NoFit(f"no cart under ₹{budget:g} in the top {MAX_ATTEMPTS} candidates")
    finally:
        empty = await flush_and_verify(client, address_id)
        log("Cart emptied (no order placed)." if empty else "WARNING: cart not empty after flush")
    return {**result, "cart_empty_after_flush": empty}
