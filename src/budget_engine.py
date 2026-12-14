"""Budget engine: estimate the bill, find carts that fit a budget, split the bill.

Pure Python, no network. Money is in rupees; split() works in paise to avoid float drift.
"""
import math

# Calibrated from docs/samples_masked/05_get_food_cart.json (Pehli Rasoi, 2 items):
#   item_total 129, taxes_and_charges 34.93  ->  ratio 0.2708
# ponytail: one data point, all treated as proportional. If part of it is a fixed platform
# fee, small carts are underestimated; refit once we have a few more cart samples.
TAXES_RATIO = 34.93 / 129
SAFETY_MARGIN = 0.10  # on top of the estimate, then rounded up to the next rupee
# Same sample: delivery was free, but delivery_charge_strikeoff was 39. Assume we pay it.
ASSUMED_DELIVERY = 39


def estimate_to_pay(item_total: float, delivery: float) -> float:
    """Upper-bound estimate of Swiggy's to_pay for a cart."""
    if item_total < 0 or delivery < 0:
        raise ValueError("item_total and delivery must be >= 0")
    raw = item_total * (1 + TAXES_RATIO) + delivery
    return float(math.ceil(round(raw * (1 + SAFETY_MARGIN), 2)))


def _rating(item: dict) -> float:
    for key in ("rating", "restaurant_rating"):
        try:
            return float(item[key])
        except (KeyError, TypeError, ValueError):  # missing, or "NEW"
            pass
    return 0.0


def rank_candidates(menu_items: list, budget: float, n_people: int, veg_only: bool) -> list:
    """Carts (one per restaurant) whose estimated to_pay fits the budget, best value first.

    menu_items: search_menu `items` (each needs menu_item_id, price, restaurant_id).
    A cart is n_people of one dish. Value = rating points per ₹100 of per-head cost;
    unrated dishes score 0 and sort last, cheaper first among equals.
    """
    if n_people < 1:
        raise ValueError("n_people must be >= 1")
    # ponytail: one dish x n_people per cart, not mixed baskets; add a knapsack when
    # people want different dishes.
    best = {}
    for it in menu_items:
        if not it.get("inStock", 1) or (veg_only and not it.get("isVeg")):
            continue
        item_total = it["price"] * n_people
        to_pay = estimate_to_pay(item_total, ASSUMED_DELIVERY)
        if to_pay > budget:
            continue
        per_head = to_pay / n_people
        cart = {
            "restaurant_id": it["restaurant_id"],
            "restaurant_name": it.get("restaurant_name"),
            "cartItems": [{"menu_item_id": it["menu_item_id"], "quantity": n_people}],
            "dish": it["name"],
            "item_total": item_total,
            "est_to_pay": to_pay,
            "per_head": round(per_head, 2),
            "value": round(_rating(it) * 100 / per_head, 4),
        }
        key = (-cart["value"], cart["est_to_pay"])
        prev = best.get(cart["restaurant_id"])
        if prev is None or key < (-prev["value"], prev["est_to_pay"]):
            best[cart["restaurant_id"]] = cart
    return sorted(best.values(), key=lambda c: (-c["value"], c["est_to_pay"]))


def split(to_pay: float, members: list) -> dict:
    """Equal shares in rupees; the leftover paise go to the first member."""
    if not members:
        raise ValueError("members must not be empty")
    if len(set(members)) != len(members):
        raise ValueError("members must be unique")
    if to_pay < 0:
        raise ValueError("to_pay must be >= 0")
    paise = round(to_pay * 100)
    share, rem = divmod(paise, len(members))
    return {m: (share + (rem if i == 0 else 0)) / 100 for i, m in enumerate(members)}
