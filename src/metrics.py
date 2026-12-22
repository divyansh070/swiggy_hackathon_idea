"""Business metrics over the ledger, for GET /metrics and the pitch."""
import json
import math
import statistics
from collections import defaultdict

from .budget_engine import estimate_taxes
from .ledger import Ledger, to_rupees, week_of


def pooling_saving(bill: dict, people: int, restaurant_id, model: dict) -> float:
    """Fees the group avoided vs each member ordering their share alone from the same kitchen.

    Pooled fees are Swiggy's real bill; solo fees come from the fee model (GST on the
    member's share of food + platform fee + packaging + the same delivery charge, per order).
    """
    pooled = bill["to_pay"] - bill["item_total"]
    # one dish each (planner carts are one dish x people), so a solo order is 1 item
    solo_each = (estimate_taxes(bill["item_total"] / people, model, restaurant_id, item_count=1)
                 + bill.get("delivery_charge", 0))
    return round(people * solo_each - pooled, 2)


def real_bill_fees(samples: list) -> dict:
    """Fees per person by party size from real Swiggy bills (data/cart_samples.jsonl).

    Fees = to_pay - item_total (taxes, charges, delivery). Rows logged before `people`
    existed are skipped. `times_less` compares the solo average with the cheapest party size.
    """
    by_size = defaultdict(list)
    for r in samples:
        n = r.get("people")
        if n:
            by_size[int(n)].append((r["to_pay"] - r["item_total"]) / n)
    sizes = {n: {"bills": len(v), "avg_fees_per_person": round(statistics.mean(v), 2)}
             for n, v in sorted(by_size.items())}
    solo = sizes.get(1, {}).get("avg_fees_per_person")
    best = min((v["avg_fees_per_person"] for v in sizes.values()), default=None)
    ratio = round(solo / best, 2) if solo and best and len(sizes) > 1 else None
    return {
        "by_party_size": sizes,
        "times_less": ratio,
        # whole number for the headline: never claims more than the data shows
        "headline_times": math.floor(ratio) if ratio and ratio >= 2 else None,
        "source": "real Swiggy bills (get_food_cart), no orders placed",
    }


def compute(ledger: Ledger, model: dict, samples: list = ()) -> dict:
    students = {s["id"]: s["name"] for s in ledger.rows("students")}
    top_ups = ledger.rows("pocket_topups")
    splits = ledger.rows("pocket_debits")
    envelopes = ledger.rows("pockets")
    plans = {p["id"]: p for p in ledger.rows("plans")}
    orders = ledger.rows("orders")

    per_week = defaultdict(lambda: {"count": 0, "amount": 0})
    for t in top_ups:
        g = per_week[(t["student_id"], week_of(t["ts"]))]
        g["count"] += 1
        g["amount"] += t["amount"]
    topped = sum(t["amount"] for t in top_ups)
    spent = sum(s["amount"] for s in splits)
    unused = sum(e["balance"] for e in envelopes)

    orders_per_week = defaultdict(int)
    fees_by_size = defaultdict(list)
    saved_by_size = defaultdict(float)
    for o in orders:
        orders_per_week[week_of(o["ts"])] += 1
        plan = plans[o["plan_id"]]
        n = len(json.loads(plan["members"]))
        result = json.loads(plan["bill"])
        fees_by_size[n].append(result["fees_per_person"])
        if n > 1:  # a party of one pools nothing
            saved_by_size[n] += pooling_saving(result["bill"], n, result["restaurant"]["id"], model)

    return {
        "top_ups_per_student_per_week": [
            {"student_id": sid, "name": students.get(sid), "week": wk, "count": g["count"],
             "amount": to_rupees(g["amount"])}
            for (sid, wk), g in sorted(per_week.items())],
        "topped_up": to_rupees(topped),
        "spent": to_rupees(spent),
        "redemption_rate": round(spent / topped, 4) if topped else None,
        "unused_balance": to_rupees(unused),  # breakage if it's never spent
        "breakage_rate": round(unused / topped, 4) if topped else None,
        "orders_per_week": dict(sorted(orders_per_week.items())),
        "avg_fees_per_person_by_party_size": {
            n: {"orders": len(v), "avg_fees_per_person": round(statistics.mean(v), 2)}
            for n, v in sorted(fees_by_size.items())},
        "real_bills": real_bill_fees(samples),
        "fees_saved_by_pooling": {
            "total": round(sum(saved_by_size.values()), 2),
            "by_party_size": {n: round(v, 2) for n, v in sorted(saved_by_size.items())},
            "method": "fee model C: each member's share ordered solo vs the real pooled bill",
        },
    }
