"""MCP accuracy matrix: does what we planned match what Swiggy's cart says, to the paisa?

python -m src.accuracy --runs 5 [--address-index 0]   # LIVE: real carts, flushed; never orders
Writes docs/accuracy_report.md (no names, addresses or IDs other than public restaurant names).

Per live plan:
  items      planned items/qty == the cart's items/qty
  item_total Σ(menu price × qty) == pricing.item_total
  to_pay     round(item_total + delivery − discount + taxes) == pricing.to_pay
  split      the per-person shares sum to to_pay exactly (paise)
  fee_model  |model C taxes − real taxes| ≤ ₹2
  flushed    the cart is empty after our flush
"""
import argparse
import math
from datetime import datetime, timezone
from pathlib import Path

import anyio

from .budget_engine import estimate_taxes, load_tax_model

REPORT_PATH = Path(__file__).resolve().parent.parent / "docs" / "accuracy_report.md"
FEE_TOLERANCE = 2.0
CHECKS = ("items", "item_total", "to_pay", "split", "fee_model", "flushed")
SCENARIOS = [("thali", 1, True), ("thali", 2, True), ("veg thali", 3, True), ("paneer", 4, True),
             ("biryani", 2, False), ("momos", 3, True), ("dosa", 1, True), ("noodles", 2, True)]


def swiggy_round(x: float) -> int:
    return math.floor(x + 0.5)  # half up, as Swiggy's to_pay is (163.93 -> 164, 0.5 -> 1)


def check(planned: dict, menu_prices: dict, lines: list, bill: dict, shares: list, model: dict,
          restaurant_id, cart_empty: bool) -> dict:
    """planned: {menu_item_id: qty}; menu_prices: {menu_item_id: ₹ from search}; lines: cart lines;
    bill: item_total, delivery_charge, taxes_and_charges, discount, to_pay; shares: ₹ per person."""
    got = {str(l["menu_item_id"]): l["quantity"] for l in lines}
    menu_total = sum(menu_prices[i] * q for i, q in planned.items())
    computed = bill["item_total"] + bill["delivery_charge"] - bill.get("discount", 0) + bill["taxes_and_charges"]
    est = estimate_taxes(bill["item_total"], model, restaurant_id, sum(got.values()))
    fee_err = round(est - bill["taxes_and_charges"], 2) + 0.0
    return {
        "items": got == {str(k): v for k, v in planned.items()},
        "item_total": abs(menu_total - bill["item_total"]) < 0.005,
        "to_pay": swiggy_round(computed) == round(bill["to_pay"]),
        "split": sum(round(s * 100) for s in shares) == round(bill["to_pay"] * 100),
        "fee_model": abs(fee_err) <= FEE_TOLERANCE,
        "flushed": bool(cart_empty),
        "fee_model_error": fee_err,
        "menu_total": menu_total,
        "computed_to_pay": round(computed, 2),
    }


def check_plan(result: dict, model: dict) -> dict:
    """check() for a src.planner.plan result."""
    planned = {i["menu_item_id"]: i["quantity"] for i in result["items"]}
    bill = {**result["bill"], "discount": result.get("discount", 0)}
    return check(planned, result["menu_prices"], result["cart_lines"], bill, list(result["split"].values()),
                 model, result["restaurant"]["id"], result["cart_empty_after_flush"])


def write_report(rows: list, path: Path = REPORT_PATH, note: str = "") -> str:
    """rows: {label, people, restaurant, to_pay, checks} or {label, people, error}."""
    done = [r for r in rows if "checks" in r]
    lines = [
        "# MCP accuracy matrix",
        "",
        f"Generated {datetime.now(timezone.utc).isoformat(timespec='minutes')} from live Swiggy carts "
        "(built, read, flushed; no order placed). No personal data.",
        "",
        "| # | query | people | restaurant | to_pay | " + " | ".join(CHECKS) + " | fee model error |",
        "|---|---|---|---|---|" + "---|" * len(CHECKS) + "---|",
    ]
    for n, r in enumerate(rows, 1):
        if "checks" not in r:
            lines.append(f"| {n} | {r['label']} | {r['people']} | — | — | "
                         + " | ".join("—" for _ in CHECKS) + f" | {r['error']} |")
            continue
        c = r["checks"]
        lines.append(f"| {n} | {r['label']} | {r['people']} | {r['restaurant']} | ₹{r['to_pay']:g} | "
                     + " | ".join("✅" if c[k] else "❌" for k in CHECKS) + f" | ₹{c['fee_model_error']:+.2f} |")
    lines += ["", f"**{len(done)} plans checked.** Pass counts: "
              + ", ".join(f"{k} {sum(r['checks'][k] for r in done)}/{len(done)}" for k in CHECKS) + "."]
    if note:
        lines += ["", note]
    text = "\n".join(lines) + "\n"
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text)
    return text


async def run_live(client, runs: int, address_index: int, log=print, samples_path=None) -> list:
    from .planner import SAMPLES_PATH, CartNotEmpty, NoFit, plan
    model, rows = load_tax_model(), []
    for query, people, veg in (SCENARIOS * 2)[:runs]:
        label = f"{query}{' (veg)' if veg else ''}"
        try:
            res = await plan(client, query, people, 450.0 * people, veg, address_index=address_index, log=log,
                             samples_path=samples_path or SAMPLES_PATH)
        except CartNotEmpty:
            raise  # never work around the user's own cart
        except (NoFit, ValueError, RuntimeError) as e:
            rows.append({"label": label, "people": people, "error": type(e).__name__})
            continue
        except Exception as e:  # the server itself failed: keep what's done, stop spending live calls
            rows.append({"label": label, "people": people, "error": f"stopped: {type(e).__name__}"})
            log(f"Stopping early: {e!r}. Check the Swiggy cart is empty before the next run.")
            break
        rows.append({"label": label, "people": people, "restaurant": res["restaurant"]["name"],
                     "to_pay": res["bill"]["to_pay"], "checks": check_plan(res, model)})
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--address-index", type=int, default=0)
    a = ap.parse_args(argv)
    if not 1 <= a.runs <= 15:
        ap.error("--runs must be 1..15 (live-call budget)")
    from .swiggy_client import SwiggyFood

    async def go():
        async with SwiggyFood() as sw:
            return await run_live(sw, a.runs, a.address_index)

    print(write_report(anyio.run(go)))


if __name__ == "__main__":
    main()
