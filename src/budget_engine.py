"""Budget engine: estimate the bill, find carts that fit a budget, split the bill.

Pure Python, no network. Money is in rupees; split() works in paise to avoid float drift.
"""
import json
import math
import statistics
from pathlib import Path

TAX_MODEL_PATH = Path(__file__).resolve().parent.parent / "data" / "tax_model.json"
# Fallback when data/tax_model.json is missing: fitted from one cart
# (docs/samples_masked/05_get_food_cart.json: item_total 129, taxes_and_charges 34.93).
DEFAULT_TAX_MODEL = {"tax_ratio": 34.93 / 129, "fixed_fee": 0.0, "margin": 0.10}
# Same sample: delivery was free, but delivery_charge_strikeoff was 39. Assume we pay it.
ASSUMED_DELIVERY = 39
SORTS = ("value", "cheapest")


def load_tax_model(path: Path = TAX_MODEL_PATH) -> dict:
    """tax_ratio, fixed_fee, margin from JSON; missing file or keys fall back to defaults."""
    model = dict(DEFAULT_TAX_MODEL)
    if Path(path).exists():
        stored = json.loads(Path(path).read_text())
        model.update({k: float(stored[k]) for k in DEFAULT_TAX_MODEL if k in stored})
    if any(model[k] < 0 for k in DEFAULT_TAX_MODEL):
        raise ValueError(f"tax model values must be >= 0: {model}")
    return model


def save_tax_model(model: dict, path: Path = TAX_MODEL_PATH) -> None:
    """Write tax_ratio, fixed_fee, margin to JSON (validated the same way load does)."""
    clean = {k: float(model[k]) for k in DEFAULT_TAX_MODEL}
    if any(v < 0 for v in clean.values()):
        raise ValueError(f"tax model values must be >= 0: {clean}")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(clean, indent=2) + "\n")


def fit_tax_model(cart_samples: list) -> dict:
    """Least-squares fit of taxes = tax_ratio * item_total + fixed_fee.

    cart_samples: [(item_total, taxes_and_charges), ...] from get_food_cart pricing.
    One sample, or all at the same item_total, can't separate the two terms: the fit then
    goes through the origin (fixed_fee 0). A negative intercept is also refit through the
    origin, so the model never promises a discount.
    """
    if not cart_samples:
        raise ValueError("need at least one (item_total, taxes) sample")
    xs = [float(x) for x, _ in cart_samples]
    ys = [float(y) for _, y in cart_samples]
    if any(x <= 0 for x in xs) or any(y < 0 for y in ys):
        raise ValueError("item_total must be > 0 and taxes >= 0")
    n, mx, my = len(xs), sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if n > 1 and sxx > 0:
        ratio = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
        fee = my - ratio * mx
        if ratio >= 0 and fee >= 0:
            return {"tax_ratio": ratio, "fixed_fee": fee}
    ratio = sum(x * y for x, y in zip(xs, ys)) / sum(x * x for x in xs)
    return {"tax_ratio": ratio, "fixed_fee": 0.0}


def estimate_to_pay(item_total: float, delivery: float, model: dict = None) -> float:
    """Upper-bound estimate of Swiggy's to_pay for a cart, in whole rupees."""
    if item_total < 0 or delivery < 0:
        raise ValueError("item_total and delivery must be >= 0")
    m = model or load_tax_model()
    raw = item_total * (1 + m["tax_ratio"]) + m["fixed_fee"] + delivery
    return float(math.ceil(round(raw * (1 + m["margin"]), 2)))


def _rating(item: dict):
    for key in ("rating", "restaurant_rating"):
        try:
            return float(item[key])
        except (KeyError, TypeError, ValueError):  # missing, or "NEW"
            pass
    return None


def rank_candidates(menu_items: list, budget: float, n_people: int, veg_only: bool,
                    sort_by: str = "value", model: dict = None) -> list:
    """Carts (one per restaurant) whose estimated to_pay fits the budget.

    menu_items: search_menu `items` (each needs menu_item_id, price, restaurant_id).
    A cart is n_people of one dish. Value = rating points per ₹100 of per-head cost.
    Unrated dishes (new / campus kitchens) get the median rating of the rated candidates
    that fit, flagged with rating_imputed. sort_by "value" (best first, cheaper breaks
    ties) or "cheapest" (lowest est_to_pay first, value breaks ties).
    """
    if n_people < 1:
        raise ValueError("n_people must be >= 1")
    if sort_by not in SORTS:
        raise ValueError(f"sort_by must be one of {SORTS}")
    m = model or load_tax_model()
    # ponytail: one dish x n_people per cart, not mixed baskets; add a knapsack when
    # people want different dishes.
    fits = []
    for it in menu_items:
        if not it.get("inStock", 1) or (veg_only and not it.get("isVeg")):
            continue
        item_total = it["price"] * n_people
        to_pay = estimate_to_pay(item_total, ASSUMED_DELIVERY, m)
        if to_pay <= budget:
            fits.append((it, item_total, to_pay, _rating(it)))

    rated = [r for *_, r in fits if r is not None]
    median = statistics.median(rated) if rated else 0.0

    def key(c):
        return (-c["value"], c["est_to_pay"]) if sort_by == "value" else (c["est_to_pay"], -c["value"])

    best = {}
    for it, item_total, to_pay, rating in fits:
        per_head = to_pay / n_people
        cart = {
            "restaurant_id": it["restaurant_id"],
            "restaurant_name": it.get("restaurant_name"),
            "cartItems": [{"menu_item_id": it["menu_item_id"], "quantity": n_people}],
            "dish": it["name"],
            "item_total": item_total,
            "est_to_pay": to_pay,
            "per_head": round(per_head, 2),
            "rating": median if rating is None else rating,
            "rating_imputed": rating is None,
        }
        cart["value"] = round(cart["rating"] * 100 / per_head, 4)
        prev = best.get(cart["restaurant_id"])
        if prev is None or key(cart) < key(prev):
            best[cart["restaurant_id"]] = cart
    return sorted(best.values(), key=key)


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
