import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from budget_engine import (  # noqa: E402
    DEFAULT_TAX_MODEL, estimate_to_pay, fit_tax_model, load_tax_model, rank_candidates, split,
)

SAMPLES = ROOT / "docs" / "samples_masked"


def load(name):
    return json.loads((SAMPLES / name).read_text())


CART = load("05_get_food_cart.json")["data"]["pricing"]
MENU = load("02_search_menu_veg_thali.json")["items"]


def test_stored_model_is_fit_of_sample():
    fitted = fit_tax_model([(CART["item_total"], CART["taxes_and_charges"])])
    stored = load_tax_model()
    assert stored["tax_ratio"] == pytest.approx(fitted["tax_ratio"])
    assert stored["fixed_fee"] == fitted["fixed_fee"] == 0
    assert stored == pytest.approx(DEFAULT_TAX_MODEL)


def test_estimate_covers_real_bill_without_overshooting():
    est = estimate_to_pay(CART["item_total"], CART["delivery_charge"])
    assert CART["to_pay"] <= est <= CART["to_pay"] * 1.15
    assert est == int(est)  # whole rupees


def test_estimate_rejects_negative():
    with pytest.raises(ValueError):
        estimate_to_pay(-1, 0)


def test_rank_cheapest_dish_estimate():
    # ₹119 thali: (119*1.2708 + 39 delivery) * 1.1 = 209.2 -> 210. Fits 210, not 209.
    assert [c["dish"] for c in rank_candidates(MENU, 210, 1, True)] == ["Normal thali"]
    assert rank_candidates(MENU, 209, 1, True) == []


def test_rank_budget_filters_and_orders():
    carts = rank_candidates(MENU, budget=400, n_people=1, veg_only=True)
    names = [c["dish"] for c in carts]
    # ₹119 (Pehli Rasoi, NEW) and ₹150 (Eco Thali, 4.3) fit; ₹290+ dishes don't.
    # Pehli Rasoi gets the median rating (4.3) and wins on price.
    assert names == ["Normal thali", "Eco Thali"]
    assert carts[0]["rating"] == 4.3 and carts[0]["rating_imputed"] is True
    assert carts[1]["rating_imputed"] is False
    assert carts[0]["cartItems"] == [{"menu_item_id": "206596620", "quantity": 1}]


def test_rank_one_cart_per_restaurant_keeps_best():
    carts = rank_candidates(MENU, budget=10_000, n_people=2, veg_only=True)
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
    assert rank_candidates(MENU, budget=50, n_people=1, veg_only=True) == []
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


FLAT = {"tax_ratio": 0.0, "fixed_fee": 0.0, "margin": 0.0}  # to_pay = price + 39 delivery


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
    items = [dish("cheap", 100, "3.0"), dish("good", 120, "5.0")]  # to_pay 139 vs 159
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


def test_estimate_uses_fixed_fee_and_margin():
    model = {"tax_ratio": 0.1, "fixed_fee": 10.0, "margin": 0.5}
    assert estimate_to_pay(100, 0, model) == 180.0  # (110 + 10) * 1.5


def test_fit_recovers_exact_line():
    samples = [(x, 0.05 * x + 20) for x in (100, 250, 400)]
    fit = fit_tax_model(samples)
    assert fit["tax_ratio"] == pytest.approx(0.05) and fit["fixed_fee"] == pytest.approx(20)


def test_fit_least_squares_on_noisy_points():
    fit = fit_tax_model([(100, 31), (200, 49), (300, 71)])
    assert fit["tax_ratio"] == pytest.approx(0.2) and fit["fixed_fee"] == pytest.approx(10.333, abs=1e-3)


def test_fit_falls_back_to_origin():
    assert fit_tax_model([(200, 50)]) == {"tax_ratio": 0.25, "fixed_fee": 0.0}
    assert fit_tax_model([(100, 20), (100, 30)])["fixed_fee"] == 0.0  # same item_total
    neg = fit_tax_model([(100, 10), (200, 40)])  # line would be 0.3x - 20
    assert neg["fixed_fee"] == 0.0 and neg["tax_ratio"] == pytest.approx(90 / 500)
    for bad in ([], [(0, 5)], [(100, -1)]):
        with pytest.raises(ValueError):
            fit_tax_model(bad)


def test_load_tax_model_file_handling(tmp_path):
    assert load_tax_model(tmp_path / "missing.json") == DEFAULT_TAX_MODEL
    partial = tmp_path / "partial.json"
    partial.write_text('{"fixed_fee": 5}')
    assert load_tax_model(partial) == {**DEFAULT_TAX_MODEL, "fixed_fee": 5.0}
    bad = tmp_path / "bad.json"
    bad.write_text('{"margin": -0.1}')
    with pytest.raises(ValueError):
        load_tax_model(bad)
