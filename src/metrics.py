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


# --- HostelPool Insights (H5) -----------------------------------------------------------------

UE_FIELDS = ("meal_price", "commission_rate", "trip_cost", "extra_order_cost", "platform_fee", "gst_rate",
             "standard_delivery", "pair_delivery", "starter_credit", "other_costs")


def unit_economics(meal_price=140, commission_rate=0.23, trip_cost=68, extra_order_cost=4, platform_fee=15,
                   gst_rate=0.18, standard_delivery=31.9, pair_delivery=15, starter_credit=15, other_costs=5.9,
                   sizes=(1, 2, 3, 4), fitted=()) -> dict:
    """EXAMPLE MODEL (final deck, slide 4), assumptions editable. Per order, for a pool of n from one kitchen
    to one gate:
      delivery cost = (trip_cost + extra_order_cost × (n − 1)) / n            → ₹68 / ₹36 / ₹25 / ₹20
      contribution  = commission_rate × meal + (platform fee + delivery fee paid) / (1 + GST)
                      − starter credit share (15 / n, pools of 3+) − other_costs − delivery cost
    The deck gives meal, commission and the trip cost but not this formula; standard_delivery and other_costs
    are back-solved so the defaults reproduce its table (−₹2, +₹16, +₹9, +₹15). See BUILD_LOG."""
    if meal_price <= 0 or not 0 <= commission_rate <= 1 or gst_rate < 0:
        raise ValueError("meal_price > 0, 0 <= commission_rate <= 1, gst_rate >= 0")
    rows = []
    for n in sizes:
        cost = (trip_cost + extra_order_cost * (n - 1)) / n
        fee = standard_delivery if n == 1 else (pair_delivery if n == 2 else 0)
        starter = starter_credit / n if n >= 3 else 0
        value = commission_rate * meal_price + (platform_fee + fee) / (1 + gst_rate) - starter - other_costs - cost
        rows.append({"orders": n, "delivery_cost": round(cost), "delivery_fee": fee,
                     "contribution": round(value), "per_100_food": round(value / meal_price * 100, 1)})
    inputs = dict(zip(UE_FIELDS, (meal_price, commission_rate, trip_cost, extra_order_cost, platform_fee, gst_rate,
                                  standard_delivery, pair_delivery, starter_credit, other_costs)))
    return {"rows": rows, "budget_order_can_carry": 40, "inputs": inputs, "fitted": list(fitted),
            "label": "Example model — assumptions editable"}


def worked_example(samples: list) -> dict | None:
    """The same dish (same restaurant, same unit price) bought solo and by the biggest party, from REAL bills."""
    groups = defaultdict(dict)
    for r in samples:
        n, rid = r.get("people"), r.get("restaurant_id")
        if not n or not rid or r.get("item_count", n) != n:
            continue
        groups[(rid, round(r["item_total"] / n, 2))].setdefault(n, r)
    best = None
    for (rid, unit), by_n in groups.items():
        if 1 in by_n and max(by_n) >= 3 and (best is None or max(by_n) > best[2]):
            best = (rid, unit, max(by_n), by_n)
    if not best:
        return None
    rid, unit, n, by_n = best
    solo, pool = by_n[1], by_n[n]
    each = round(pool["to_pay"] / n, 2)
    return {"restaurant_id": rid, "dish_price": unit, "solo_to_pay": solo["to_pay"], "pool_size": n,
            "pool_to_pay": pool["to_pay"], "pool_each": each, "saving_each": round(solo["to_pay"] - each, 2),
            "source": "Live from Swiggy (get_food_cart bills, no orders placed)"}


def pool_kpis(pools: list, members: list, top_ups: list, students: int) -> dict:
    """Deck north-star & guardrail KPIs from app data. pools/members/top_ups: raw rows."""
    finished = [p for p in pools if p["status"] != "OPEN"]
    checked = [p for p in pools if p["status"] in ("CHECKED_OUT", "KITCHEN_CANCELLED")]
    in_pool = defaultdict(list)
    for m in members:
        if m["status"] == "IN":
            in_pool[m["pool_id"]].append(m)
    filled = [p for p in finished if p["status"] in ("LOCKED", "CHECKED_OUT", "KITCHEN_CANCELLED")
              and len(in_pool[p["id"]]) >= 3]
    unfilled_cancel = [p for p in finished if p["resolution"] == "cancel"]
    meals = [m for p in checked for m in in_pool[p["id"]]]
    weeks = {week_of(t["ts"]) for t in top_ups}
    ratio = lambda a, b: round(a / b, 4) if b else None  # noqa: E731
    return {
        "avg_orders_per_pool": {"value": round(statistics.mean(len(in_pool[p["id"]]) for p in checked), 2)
                                if checked else None, "target": "≥ 2.8", "pools": len(checked)},
        "pool_fill_rate": {"value": ratio(len(filled), len(finished)), "pools": len(finished)},
        "unfilled_cancel_rate": {"value": ratio(len(unfilled_cancel), len(finished)), "target": "< 3%"},
        "topups_per_student_per_week": {"value": round(len(top_ups) / (students * len(weeks)), 2)
                                        if students and weeks else None},
        "share_of_orders_le_199": {"value": ratio(sum(m["price"] <= 19900 for m in meals), len(meals)),
                                   "meals": len(meals)},
        "source": "HostelPool app data (simulated pools and Pockets)",
    }
