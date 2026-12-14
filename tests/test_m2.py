"""M2 tests: allowlist, plan_meal flow with a fake client, refit_tax, save_tax_model. No network."""
import json
import sys
from pathlib import Path

import anyio
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src import plan_meal, refit_tax  # noqa: E402
from src.budget_engine import DEFAULT_TAX_MODEL, load_tax_model, save_tax_model  # noqa: E402
from src.swiggy_client import ALLOWED_TOOLS, SwiggyFood, ToolNotAllowed, check_allowed  # noqa: E402

SAMPLES = ROOT / "docs" / "samples_masked"
ADDRESSES = json.loads((SAMPLES / "01_get_addresses.json").read_text())
SEARCH = json.loads((SAMPLES / "02_search_menu_veg_thali.json").read_text())
SEARCH = {**SEARCH, "hasMore": False}
CART = json.loads((SAMPLES / "05_get_food_cart.json").read_text())
EMPTY_CART = json.loads((SAMPLES / "03b_get_food_cart_empty.json").read_text())


# --- allowlist -------------------------------------------------------------------------

def test_allowlist_is_exactly_read_search_cart():
    assert ALLOWED_TOOLS == {"get_addresses", "search_menu", "search_restaurants",
                             "get_restaurant_menu", "update_food_cart", "get_food_cart",
                             "flush_food_cart"}


@pytest.mark.parametrize("name", ["place_food_order", "confirm_order", "get_payment_options",
                                  "check_payment_status", "apply_food_coupon", "delete_address",
                                  "create_address", "checkout", "book_table", "GET_ADDRESSES", ""])
def test_blocked_tool_raises_before_network(name):
    class Tripwire:
        async def call_tool(self, *a, **k):
            raise AssertionError("network reached")

    sw = SwiggyFood()
    sw.session = Tripwire()
    with pytest.raises(ToolNotAllowed):
        anyio.run(lambda: sw.call(name))
    with pytest.raises(ToolNotAllowed):
        check_allowed(name)


def test_allowed_tool_returns_structured_content():
    class Result:
        is_error, content, structured_content = False, [], {"ok": 1}

    class Session:
        async def call_tool(self, name, args):
            self.seen = (name, args)
            return Result()

    sw = SwiggyFood()
    sw.session = Session()
    assert anyio.run(lambda: sw.call("get_food_cart", addressId="addr_demo_1")) == {"ok": 1}
    assert sw.session.seen == ("get_food_cart", {"addressId": "addr_demo_1"})


# --- plan_meal with a fake client -----------------------------------------------------------

class FakeSwiggy:
    def __init__(self, to_pay=164, existing_cart=False, closed=(), fail_on=None):
        self.calls, self.to_pay, self.closed, self.fail_on = [], to_pay, set(closed), fail_on
        self.cart = CART["data"]["items"] if existing_cart else None
        self.added = None

    async def call(self, name, **kw):
        check_allowed(name)  # plan must only use allowlisted tools
        self.calls.append(name)
        if name == self.fail_on:
            raise RuntimeError("boom")
        if name == "get_addresses":
            return ADDRESSES
        if name == "search_menu":
            return SEARCH
        if name == "get_restaurant_menu":
            return {"restaurant": {"isOpen": kw["restaurantId"] not in self.closed}}
        if name == "update_food_cart":
            self.added = kw["cartItems"]
            return {"statusMessage": "CART_UPDATED_SUCCESSFULLY"}
        if name == "get_food_cart":
            if self.added is None and self.cart is None:
                return EMPTY_CART
            items = self.cart if self.added is None else [
                {"menu_item_id": int(i["menu_item_id"]), "quantity": i["quantity"]} for i in self.added]
            pricing = {**CART["data"]["pricing"], "to_pay": self.to_pay}
            return {"data": {"items": items, "pricing": pricing}}
        if name == "flush_food_cart":
            self.added = None
            return {"statusMessage": "CART_DELETED_SUCCESSFULLY"}
        raise AssertionError(name)


def run_plan(sw, tmp_path, **kw):
    args = dict(query="thali", people=1, budget=400, veg=True)
    args.update(kw)
    lines = []
    result = anyio.run(lambda: plan_meal.plan(sw, samples_path=tmp_path / "s.jsonl", out=lines.append, **args))
    return result, lines


def test_plan_happy_path_reads_bill_records_sample_and_flushes(tmp_path):
    sw = FakeSwiggy()
    result, lines = run_plan(sw, tmp_path)
    assert result["dish"] == "Normal thali" and result["pricing"]["to_pay"] == 164
    assert sw.calls == ["get_addresses", "search_menu", "get_food_cart", "get_restaurant_menu",
                        "update_food_cart", "get_food_cart", "flush_food_cart"]
    rows = [json.loads(x) for x in (tmp_path / "s.jsonl").read_text().splitlines()]
    assert rows == [{"item_total": 129.0, "delivery": 0.0, "taxes_and_charges": 34.93, "to_pay": 164.0}]
    text = "\n".join(lines)
    assert "Split: Person 1 ₹164.00" in text and "addr_demo_1" not in text


def test_plan_over_budget_tries_at_most_three_then_flushes(tmp_path):
    sw = FakeSwiggy(to_pay=99_999)
    result, lines = run_plan(sw, tmp_path, budget=10_000)
    assert result is None
    assert sw.calls.count("update_food_cart") == 3
    assert sw.calls[-1] == "flush_food_cart" and sw.calls.count("flush_food_cart") == 1
    assert len((tmp_path / "s.jsonl").read_text().splitlines()) == 3


def test_plan_skips_closed_restaurant(tmp_path):
    sw = FakeSwiggy(closed={"1417272"})  # Pehli Rasoi closed -> Eco Thali next
    result, _ = run_plan(sw, tmp_path)
    assert result["dish"] == "Eco Thali"


def test_plan_refuses_to_touch_existing_cart(tmp_path):
    sw = FakeSwiggy(existing_cart=True)
    with pytest.raises(plan_meal.CartNotEmpty):
        run_plan(sw, tmp_path)
    assert "update_food_cart" not in sw.calls and "flush_food_cart" not in sw.calls


def test_plan_flushes_even_when_a_call_fails(tmp_path):
    sw = FakeSwiggy(fail_on="update_food_cart")
    with pytest.raises(RuntimeError):
        run_plan(sw, tmp_path)
    assert sw.calls[-1] == "flush_food_cart"


def test_plan_bad_address_index(tmp_path):
    with pytest.raises(ValueError):
        run_plan(FakeSwiggy(), tmp_path, address_index=9)


# --- refit_tax / save_tax_model ----------------------------------------------------------

def test_save_tax_model_roundtrip(tmp_path):
    p = tmp_path / "m.json"
    save_tax_model({"tax_ratio": 0.2, "fixed_fee": 5, "margin": 0.1, "extra": "dropped"}, p)
    assert load_tax_model(p) == {"tax_ratio": 0.2, "fixed_fee": 5.0, "margin": 0.1}
    assert set(json.loads(p.read_text())) == set(DEFAULT_TAX_MODEL)
    with pytest.raises(ValueError):
        save_tax_model({"tax_ratio": -1, "fixed_fee": 0, "margin": 0}, p)


def test_refit_prints_and_saves_only_with_flag(tmp_path):
    samples, model = tmp_path / "s.jsonl", tmp_path / "m.json"
    samples.write_text("".join(json.dumps({"item_total": x, "delivery": 0, "taxes_and_charges": 0.05 * x + 20,
                                           "to_pay": 0}) + "\n" for x in (100, 250, 400)))
    lines = []
    new = refit_tax.main([], samples, model, lines.append)
    assert new == pytest.approx({"tax_ratio": 0.05, "fixed_fee": 20, "margin": 0.1})
    assert not model.exists() and "Not saved" in lines[-1]
    refit_tax.main(["--save"], samples, model, lines.append)
    assert load_tax_model(model) == pytest.approx(new)


def test_refit_without_samples(tmp_path):
    lines = []
    assert refit_tax.main([], tmp_path / "none.jsonl", tmp_path / "m.json", lines.append) is None
