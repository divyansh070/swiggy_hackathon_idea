"""Budget engine: estimate the bill, find carts that fit a budget, split the bill.

Pure Python, no network. Money is in rupees; split() works in paise to avoid float drift.
"""
import json
import math
import statistics
from pathlib import Path

TAX_MODEL_PATH = Path(__file__).resolve().parent.parent / "data" / "tax_model.json"
# Fee model C: taxes_and_charges = gst_rate * item_total + platform_fee
#   + packaging[restaurant_id] + (small_cart_fee if item_total < small_cart_below).
# Swiggy's bill only gives the lump; the components were inferred from cart samples
# (see src/analyze_fees.py). Packaging is per restaurant, GST included; a restaurant we
# have no sample for gets the largest packaging seen, so we err high.
# assumed_delivery is only for ranking; the real to_pay from get_food_cart is the gate.
DEFAULT_TAX_MODEL = {
    "gst_rate": 0.05,          # GST on restaurant food
    "platform_fee": 17.98,     # per order, GST included; same on ₹90..₹300 carts
    "small_cart_fee": 0.0,     # none seen yet
    "small_cart_below": 0.0,   # item_total below this pays small_cart_fee
    "margin": 0.05,
    "assumed_delivery": 0.0,
    "packaging": {},           # restaurant_id -> ₹ incl. GST
}
NUMERIC_KEYS = tuple(k for k in DEFAULT_TAX_MODEL if k != "packaging")
SORTS = ("value", "cheapest")


def _validated(model: dict) -> dict:
    clean = {k: float(model.get(k, DEFAULT_TAX_MODEL[k])) for k in NUMERIC_KEYS}
    clean["packaging"] = {str(r): float(v) for r, v in (model.get("packaging") or {}).items()}
    if any(v < 0 for v in clean.values() if isinstance(v, float)) or \
            any(v < 0 for v in clean["packaging"].values()):
        raise ValueError(f"fee model values must be >= 0: {clean}")
    return clean


def load_tax_model(path: Path = TAX_MODEL_PATH) -> dict:
    """Fee model from JSON; a missing file or key falls back to DEFAULT_TAX_MODEL."""
    stored = json.loads(Path(path).read_text()) if Path(path).exists() else {}
    return _validated(stored)


def save_tax_model(model: dict, path: Path = TAX_MODEL_PATH) -> None:
    """Write the fee model to JSON; missing keys take defaults, extra keys are dropped."""
    clean = _validated(model)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(clean, indent=2, sort_keys=False) + "\n")


def packaging_for(model: dict, restaurant_id=None) -> float:
    """Known restaurant: its packaging. Unknown restaurant: the largest seen (0 if none).

    None means a sample row logged before restaurant_id existed: counted as no packaging.
    """
    if restaurant_id is None:
        return 0.0
    pack = model.get("packaging") or {}
    return pack.get(str(restaurant_id), max(pack.values(), default=0.0))


def estimate_taxes(item_total: float, model: dict, restaurant_id=None) -> float:
    """Model C's taxes_and_charges, no margin."""
    small = model["small_cart_fee"] if item_total < model["small_cart_below"] else 0.0
    return (item_total * model["gst_rate"] + model["platform_fee"] + small
            + packaging_for(model, restaurant_id))


def fee_breakdown(bill: dict, model: dict, restaurant_id=None) -> dict:
    """Split Swiggy's real taxes_and_charges lump into model C's parts (inferred, not Swiggy's).

    `other` is whatever the model doesn't explain (can be negative); the parts always add up
    to the real taxes_and_charges.
    """
    item_total, real = bill["item_total"], bill["taxes_and_charges"]
    parts = {
        "gst": round(item_total * model["gst_rate"], 2),
        "platform_fee": round(model["platform_fee"], 2),
        "packaging": round(packaging_for(model, restaurant_id), 2),
        "small_cart_fee": round(model["small_cart_fee"] if item_total < model["small_cart_below"] else 0.0, 2),
    }
    parts["other"] = round(real - sum(parts.values()), 2) + 0.0
    return {**parts, "taxes_and_charges": real, "inferred": True}


def fit_tax_model(rows: list, gst_rate: float = DEFAULT_TAX_MODEL["gst_rate"]) -> dict:
    """Fit platform_fee and packaging[restaurant_id] from cart sample rows.

    rows: dicts with item_total, taxes_and_charges and optionally restaurant_id.
    GST is fixed (statutory), so residual = taxes - gst_rate * item_total.
    Rows without restaurant_id count as no packaging, so their median residual is the
    platform fee. With no such rows, the lowest restaurant residual is (assumes at least
    one restaurant charges no packaging). Each restaurant's packaging is its median residual
    above that, never negative.
    """
    if not rows:
        raise ValueError("need at least one cart sample")
    for r in rows:
        if r["item_total"] <= 0 or r["taxes_and_charges"] < 0:
            raise ValueError(f"item_total must be > 0 and taxes >= 0: {r}")
    def resid(r):
        return r["taxes_and_charges"] - gst_rate * r["item_total"]

    baseline = [resid(r) for r in rows if r.get("restaurant_id") is None]
    by_rest = {}
    for r in rows:
        if r.get("restaurant_id") is not None:
            by_rest.setdefault(str(r["restaurant_id"]), []).append(resid(r))
    per_rest = {rid: statistics.median(v) for rid, v in by_rest.items()}
    platform = statistics.median(baseline) if baseline else min(per_rest.values())
    if platform < 0:
        raise ValueError(f"fitted platform fee is negative ({platform:.2f}); check gst_rate")
    return {
        "gst_rate": gst_rate,
        "platform_fee": round(platform, 4),
        "packaging": {rid: round(max(0.0, v - platform), 4) for rid, v in sorted(per_rest.items())},
    }


def estimate_to_pay(item_total: float, delivery: float, model: dict = None,
                    restaurant_id=None) -> float:
    """Upper-bound estimate of Swiggy's to_pay for a cart, in whole rupees."""
    if item_total < 0 or delivery < 0:
        raise ValueError("item_total and delivery must be >= 0")
    m = _validated(model) if model else load_tax_model()
    raw = item_total + estimate_taxes(item_total, m, restaurant_id) + delivery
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
    m = _validated(model) if model else load_tax_model()
    # ponytail: one dish x n_people per cart, not mixed baskets; add a knapsack when
    # people want different dishes.
    fits = []
    for it in menu_items:
        if not it.get("inStock", 1) or (veg_only and not it.get("isVeg")):
            continue
        item_total = it["price"] * n_people
        to_pay = estimate_to_pay(item_total, m["assumed_delivery"], m, it["restaurant_id"])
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
