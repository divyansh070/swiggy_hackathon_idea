import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from budget_engine import TAXES_RATIO, estimate_to_pay, rank_candidates, split  # noqa: E402

SAMPLES = ROOT / "docs" / "samples_masked"


def load(name):
    return json.loads((SAMPLES / name).read_text())


CART = load("05_get_food_cart.json")["data"]["pricing"]
MENU = load("02_search_menu_veg_thali.json")["items"]


def test_ratio_matches_sample():
    assert TAXES_RATIO == pytest.approx(CART["taxes_and_charges"] / CART["item_total"])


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
    # ₹119 (Pehli Rasoi, unrated) and ₹150 (Eco Thali, rated 4.3) fit; ₹290+ dishes don't.
    assert names == ["Eco Thali", "Normal thali"]
    assert carts[0]["cartItems"] == [{"menu_item_id": "188325533", "quantity": 1}]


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
