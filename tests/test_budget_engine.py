import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from budget_engine import (  # noqa: E402
    DEFAULT_TAX_MODEL, _validated, estimate_taxes, fee_breakdown, estimate_to_pay, fit_tax_model, load_tax_model,
    packaging_for, rank_candidates, save_tax_model, split,
)

SAMPLES = ROOT / "docs" / "samples_masked"


def load(name):
    return json.loads((SAMPLES / name).read_text())


CART = load("05_get_food_cart.json")["data"]["pricing"]
MENU = load("02_search_menu_veg_thali.json")["items"]
PEHLI = "1417272"
# Model C as fitted on the real cart samples; tests pin it so a refit doesn't move them.
MODEL_C = {**DEFAULT_TAX_MODEL, "platform_fee": 17.98, "packaging": {PEHLI: 10.5, "303330": 0.0}}


def per_order(**amounts):
    return {rid: {"mode": "per_order", "amount": v} for rid, v in amounts.items()}


def test_model_c_reproduces_masked_sample_exactly():
    # Pehli Rasoi ₹129: 6.45 GST + 17.98 platform + 10.50 packaging = 34.93
    assert estimate_taxes(CART["item_total"], MODEL_C, PEHLI) == pytest.approx(CART["taxes_and_charges"])


def test_stored_model_file_loads():
    m = load_tax_model()
    assert set(m) == set(DEFAULT_TAX_MODEL) and isinstance(m["packaging"], dict)


def test_estimate_covers_real_bill_without_overshooting():
    est = estimate_to_pay(CART["item_total"], CART["delivery_charge"], MODEL_C, PEHLI)
    assert est == 173.0  # 163.93 * 1.05 margin, rounded up
    assert CART["to_pay"] <= est <= CART["to_pay"] * 1.06
    assert est == int(est)  # whole rupees


def test_estimate_rejects_negative():
    with pytest.raises(ValueError):
        estimate_to_pay(-1, 0)


def test_rank_cheapest_dish_estimate():
    # ₹119 thali at Pehli Rasoi: (119 + 5.95 + 17.98 + 10.50) * 1.05 = 161.1 -> 162.
    assert [c["dish"] for c in rank_candidates(MENU, 162, 1, True, model=MODEL_C)] == ["Normal thali"]
    assert rank_candidates(MENU, 161, 1, True, model=MODEL_C) == []


def test_rank_budget_filters_and_orders():
    carts = rank_candidates(MENU, budget=300, n_people=1, veg_only=True, model=MODEL_C)
    names = [c["dish"] for c in carts]
    # ₹119 (Pehli Rasoi, NEW, est 162) and ₹150 (Eco Thali, 4.3, unknown kitchen so max
    # packaging: est 196) fit; ₹290 (est 350) doesn't.
    # Pehli Rasoi gets the median rating (4.3) and wins on price.
    assert names == ["Normal thali", "Eco Thali"]
    assert carts[0]["rating"] == 4.3 and carts[0]["rating_imputed"] is True
    assert carts[1]["rating_imputed"] is False
    assert carts[0]["cartItems"] == [{"menu_item_id": "206596620", "quantity": 1}]


def test_rank_one_cart_per_restaurant_keeps_best():
    carts = rank_candidates(MENU, budget=10_000, n_people=2, veg_only=True, model=MODEL_C)
    ids = [c["restaurant_id"] for c in carts]
    assert len(ids) == len(set(ids))
    bfi = next(c for c in carts if c["restaurant_id"] == "1069191")
    # Big Fat Indian has ₹340 (rated 4.5) and ₹290 (restaurant 4.4); cheaper wins on value.
    assert bfi["dish"] == "Bfi Veg Thali"
    values = [c["value"] for c in carts]
    assert values == sorted(values, reverse=True)


def test_rank_veg_only_and_stock():
    items = [
        {"name": "Chicken", "price": 100, "isVeg": False, "menu_item_id": "1", "restaurant_id": "r1", "inStock": 1, "rating": "5"},
        {"name": "Gone", "price": 100, "isVeg": True, "menu_item_id": "2", "restaurant_id": "r2", "inStock": 0, "rating": "5"},
    ]
    assert rank_candidates(items, 1000, 1, veg_only=True) == []
    assert [c["dish"] for c in rank_candidates(items, 1000, 1, veg_only=False)] == ["Chicken"]


def test_rank_no_fit_and_bad_people():
    assert rank_candidates(MENU, budget=50, n_people=1, veg_only=True, model=MODEL_C) == []
    with pytest.raises(ValueError):
        rank_candidates(MENU, 500, 0, True)


def test_split_remainder_to_first():
    shares = split(CART["to_pay"], ["Student A", "Student B", "Student C"])
    assert shares == {"Student A": 54.68, "Student B": 54.66, "Student C": 54.66}
    assert round(sum(shares.values()), 2) == CART["to_pay"]


def test_split_even_and_errors():
    assert split(100, ["a", "b"]) == {"a": 50.0, "b": 50.0}
    for bad in ([], ["a", "a"]):
        with pytest.raises(ValueError):
            split(100, bad)
    with pytest.raises(ValueError):
        split(-1, ["a"])


FLAT = {"gst_rate": 0.0, "platform_fee": 0.0, "margin": 0.0, "assumed_delivery": 0.0}  # to_pay = price


def dish(name, price, rating=None, rid=None):
    d = {"name": name, "price": price, "isVeg": True, "inStock": 1,
         "menu_item_id": name, "restaurant_id": rid or name}
    if rating is not None:
        d["rating"] = rating
    return d


def test_unrated_gets_median_of_fitting_candidates():
    items = [dish("a", 100, "3.0"), dish("b", 100, "4.0"), dish("c", 100, "5.0"),
             dish("new", 100, "NEW"), dish("pricey", 1000, "1.0")]  # pricey doesn't fit
    carts = rank_candidates(items, 200, 1, True, model=FLAT)
    new = next(c for c in carts if c["dish"] == "new")
    assert new["rating"] == 4.0 and new["rating_imputed"]
    assert "pricey" not in [c["dish"] for c in carts]


def test_sort_by_value_vs_cheapest():
    items = [dish("cheap", 100, "3.0"), dish("good", 120, "5.0")]  # to_pay 100 vs 120
    by_value = rank_candidates(items, 500, 1, True, model=FLAT)
    by_price = rank_candidates(items, 500, 1, True, sort_by="cheapest", model=FLAT)
    assert [c["dish"] for c in by_value] == ["good", "cheap"]
    assert [c["dish"] for c in by_price] == ["cheap", "good"]
    with pytest.raises(ValueError):
        rank_candidates(items, 500, 1, True, sort_by="rating")


def test_cheapest_keeps_cheapest_dish_per_restaurant():
    items = [dish("x", 100, "3.0", rid="r"), dish("y", 120, "5.0", rid="r")]
    assert [c["dish"] for c in rank_candidates(items, 500, 1, True, "cheapest", FLAT)] == ["x"]
    assert [c["dish"] for c in rank_candidates(items, 500, 1, True, "value", FLAT)] == ["y"]


def test_assumed_delivery_comes_from_model():
    items = [dish("a", 100, "4.0")]
    assert rank_candidates(items, 100, 1, True, model=FLAT)[0]["est_to_pay"] == 100
    with_delivery = {**FLAT, "assumed_delivery": 39.0}
    assert rank_candidates(items, 100, 1, True, model=with_delivery) == []
    assert rank_candidates(items, 139, 1, True, model=with_delivery)[0]["est_to_pay"] == 139


def test_defaults_are_no_delivery_and_five_percent_margin():
    assert DEFAULT_TAX_MODEL["assumed_delivery"] == 0 and DEFAULT_TAX_MODEL["margin"] == 0.05


# --- fee model C -------------------------------------------------------------------------

def test_packaging_known_unknown_and_legacy():
    assert packaging_for(MODEL_C, PEHLI) == 10.5
    assert packaging_for(MODEL_C, 1417272) == 10.5  # int ids from search results
    assert packaging_for(MODEL_C, "303330") == 0.0
    assert packaging_for(MODEL_C, "never-seen") == 5.25  # unknown: median of known (10.50, 0)
    three = {**MODEL_C, "packaging": {**MODEL_C["packaging"], "big": 30.48}}  # today's real fit
    assert packaging_for(three, "never-seen") == 10.5  # median, not the 30.48 outlier
    assert packaging_for(MODEL_C, None) == 0.0  # sample row from before restaurant_id
    assert packaging_for(DEFAULT_TAX_MODEL, "never-seen") == 0.0  # nothing seen yet


def test_estimate_components_and_small_cart_fee():
    m = {**FLAT, "gst_rate": 0.05, "platform_fee": 10.0, "packaging": {"r": 5.0},
         "small_cart_fee": 20.0, "small_cart_below": 150.0, "margin": 0.5}
    assert estimate_taxes(100, m, "r") == pytest.approx(5 + 10 + 5 + 20)
    assert estimate_taxes(200, m, "r") == pytest.approx(10 + 10 + 5)  # no small-cart fee
    assert estimate_to_pay(200, 0, m, "r") == 338.0  # 225 * 1.5 = 337.5 -> 338


def test_rank_uses_restaurant_packaging():
    items = [dish("plain", 100, "4.0", rid="303330"), dish("packed", 100, "4.0", rid=PEHLI)]
    carts = {c["dish"]: c["est_to_pay"] for c in rank_candidates(items, 500, 1, True, model=MODEL_C)}
    assert carts == {"plain": 130.0, "packed": 141.0}  # 122.98*1.05=129.13 -> 130; 133.48*1.05=140.15 -> 141


REAL_ROWS = [  # data/cart_samples.jsonl as recorded
    {"item_total": 98.0, "taxes_and_charges": 22.88},
    {"item_total": 90.0, "taxes_and_charges": 22.48},
    {"restaurant_id": PEHLI, "item_total": 119.0, "taxes_and_charges": 34.43},
    {"restaurant_id": "303330", "item_total": 300.0, "taxes_and_charges": 32.98},
]


def test_fit_on_real_rows_is_exact():
    fit = fit_tax_model(REAL_ROWS)
    assert fit["platform_fee"] == pytest.approx(17.98)
    assert fit["packaging"] == {PEHLI: {"mode": "per_order", "amount": 10.5},
                                "303330": {"mode": "per_order", "amount": 0.0}}
    m = {**DEFAULT_TAX_MODEL, **fit}
    for r in REAL_ROWS:
        assert estimate_taxes(r["item_total"], m, r.get("restaurant_id")) == pytest.approx(r["taxes_and_charges"])


def test_fit_without_legacy_rows_uses_lowest_restaurant():
    rows = [{"restaurant_id": "a", "item_total": 100, "taxes_and_charges": 25},   # resid 20
            {"restaurant_id": "a", "item_total": 200, "taxes_and_charges": 30},   # resid 20
            {"restaurant_id": "b", "item_total": 100, "taxes_and_charges": 37}]   # resid 32
    fit = fit_tax_model(rows)
    assert fit["platform_fee"] == 20 and fit["packaging"] == per_order(a=0.0, b=12.0)


def test_fit_clamps_packaging_and_rejects_bad_input():
    rows = [{"item_total": 100, "taxes_and_charges": 25},                       # platform 20
            {"restaurant_id": "cheap", "item_total": 100, "taxes_and_charges": 23}]  # below baseline
    assert fit_tax_model(rows)["packaging"] == per_order(cheap=0.0)
    for bad in ([], [{"item_total": 0, "taxes_and_charges": 5}],
                [{"item_total": 100, "taxes_and_charges": -1}],
                [{"item_total": 100, "taxes_and_charges": 1}]):  # platform would be negative
        with pytest.raises(ValueError):
            fit_tax_model(bad)


def test_load_save_tax_model(tmp_path):
    assert load_tax_model(tmp_path / "missing.json") == DEFAULT_TAX_MODEL
    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"tax_ratio": 0.27, "fixed_fee": 0, "margin": 0.1}')
    assert load_tax_model(legacy) == {**DEFAULT_TAX_MODEL, "margin": 0.1}  # old keys ignored
    p = tmp_path / "m.json"
    save_tax_model({**MODEL_C, "extra": "dropped"}, p)
    assert load_tax_model(p) == _validated(MODEL_C)
    assert load_tax_model(p)["packaging"][PEHLI] == {"mode": "per_order", "amount": 10.5}
    assert set(json.loads(p.read_text())) == set(DEFAULT_TAX_MODEL)
    for bad in ({"margin": -0.1}, {"packaging": {"r": -1}},
                {"packaging": {"r": {"mode": "per_item", "amount": -1}}},
                {"packaging": {"r": {"mode": "per_kg", "amount": 1}}}):
        with pytest.raises(ValueError):
            save_tax_model(bad, p)
        (tmp_path / "bad.json").write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            load_tax_model(tmp_path / "bad.json")


def test_fee_breakdown_parts_add_up_to_real_lump():
    bill = {"item_total": 300, "taxes_and_charges": 33.50}
    fb = fee_breakdown(bill, MODEL_C, "303330")
    assert (fb["gst"], fb["platform_fee"], fb["packaging"], fb["other"]) == (15.0, 17.98, 0.0, 0.52)
    assert round(sum(fb[k] for k in ("gst", "platform_fee", "packaging", "small_cart_fee", "other")), 2) == 33.50
    unknown = fee_breakdown({"item_total": 100, "taxes_and_charges": 20.0}, MODEL_C, "never-seen")
    assert unknown["packaging"] == 5.25 and unknown["other"] == -8.23  # model overshoots: shown, not hidden


# --- per-item packaging ----------------------------------------------------------------------

def rows_for(rid, residual_fn, counts, platform=20.0, price=100.0):
    """Rows whose taxes are 5% GST + platform + residual_fn(n), with legacy rows pinning platform."""
    legacy = [{"item_total": 100.0, "taxes_and_charges": 5.0 + platform}]
    return legacy + [{"restaurant_id": rid, "item_count": n, "item_total": price * n,
                      "taxes_and_charges": round(0.05 * price * n + platform + residual_fn(n), 2)}
                     for n in counts]


def test_fit_picks_per_item_when_counts_differ_and_it_explains_better():
    fit = fit_tax_model(rows_for("r", lambda n: 8.0 * n, [1, 2, 4]))
    assert fit["packaging"] == {"r": {"mode": "per_item", "amount": 8.0}}


def test_fit_keeps_per_order_when_flat_or_undecidable():
    # Pehli Rasoi's real pattern: ₹10.50 whether 1, 2 or 3 thalis
    assert fit_tax_model(rows_for("r", lambda n: 10.5, [1, 2, 3]))["packaging"]["r"]["mode"] == "per_order"
    # one item count only: both modes fit equally, so per_order (a tie never flips)
    assert fit_tax_model(rows_for("r", lambda n: 9.0 * n, [3, 3]))["packaging"] == per_order(r=27.0)
    # an unknown item count anywhere: can't test per_item
    rows = rows_for("r", lambda n: 8.0 * n, [1, 2])
    del rows[1]["item_count"]
    assert fit_tax_model(rows)["packaging"]["r"]["mode"] == "per_order"


def test_per_item_packaging_scales_and_unknown_takes_median_for_that_cart():
    m = {**DEFAULT_TAX_MODEL, **FLAT, "packaging": {"flat": 12.0, "each": {"mode": "per_item", "amount": 5.0}}}
    assert packaging_for(m, "each", 1) == 5.0 and packaging_for(m, "each", 4) == 20.0
    assert packaging_for(m, "flat", 4) == 12.0
    assert packaging_for(m, "never-seen", 1) == 8.5   # median(12 flat, 1 x 5)
    assert packaging_for(m, "never-seen", 4) == 16.0  # median(12 flat, 4 x 5)
    assert packaging_for(m, None, 4) == 0.0           # legacy row
    assert estimate_taxes(100, m, "each", 3) == estimate_taxes(100, m, "flat", 1) + 3.0


def test_rank_charges_per_item_packaging_per_head():
    items = [{"menu_item_id": "x", "name": "Thali", "restaurant_id": "each", "restaurant_name": "R",
              "price": 100, "isVeg": 1, "inStock": 1}]
    m = {**FLAT, "packaging": {"each": {"mode": "per_item", "amount": 10.0}}}
    assert rank_candidates(items, 10_000, 3, False, model=m)[0]["est_to_pay"] == 330.0  # 300 + 3 x 10
