"""CLI over src.planner: plan a group meal within budget, show the real bill, empty the cart. Never orders.

python -m src.plan_meal --query thali --people 3 --budget 450 --veg [--address-index 0]
    [--sort value|cheapest] [--dump-cart]
"""
import argparse

import anyio

from .budget_engine import SORTS
from .planner import DUMP_DIR, CartNotEmpty, NoFit, plan


def format_plan(result: dict, budget: float) -> list:
    b, est = result["bill"], result["estimate"]
    item = result["items"][0]
    return [
        f"\n{result['restaurant']['name']}: {item['quantity']} x {item['name']}",
        f"  Item total        ₹{b['item_total']}",
        f"  Delivery          ₹{b['delivery_charge']}",
        f"  Taxes & charges   ₹{b['taxes_and_charges']}",
        f"  To pay            ₹{b['to_pay']}  (budget ₹{budget:g}, ₹{budget - b['to_pay']:.2f} left)",
        f"  Fees per person   ₹{result['fees_per_person']:.2f}",
        f"  Ranking estimate  ₹{est['ranking']} (assumed ₹{est['assumed_delivery']:g} delivery);"
        f" with the real delivery ₹{est['with_real_delivery']}"
        f" ({est['with_real_delivery'] - b['to_pay']:+.2f} vs real)",
        "  Split: " + ", ".join(f"{m} ₹{s:.2f}" for m, s in result["split"].items()),
    ]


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
            try:
                result = await plan(sw, a.query, a.people, a.budget, a.veg, a.sort, a.address_index,
                                    dump_dir=DUMP_DIR if a.dump_cart else None, log=print)
            except (NoFit, CartNotEmpty) as e:
                print(e)
                return
            for line in format_plan(result, a.budget):
                print(line)

    anyio.run(run)


if __name__ == "__main__":
    main()
