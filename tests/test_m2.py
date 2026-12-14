"""M2 tests: allowlist, plan_meal flow with a fake client, refit_tax, save_tax_model. No network."""
import json
import sys
from pathlib import Path

import anyio
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src import analyze_fees, plan_meal, refit_tax  # noqa: E402
from src.budget_engine import DEFAULT_TAX_MODEL, load_tax_model, save_tax_model  # noqa: E402
from src.swiggy_client import ALLOWED_TOOLS, SwiggyFood, ToolNotAllowed, check_allowed  # noqa: E402

SAMPLES = ROOT / "docs" / "samples_masked"
ADDRESSES = json.loads((SAMPLES / "01_get_addresses.json").read_text())
SEARCH = json.loads((SAMPLES / "02_search_menu_veg_thali.json").read_text())
SEARCH = {**SEARCH, "hasMore": False}
CART = json.loads((SAMPLES / "05_get_food_cart.json").read_text())
EMPTY_CART = json.loads((SAMPLES / "03b_get_food_cart_empty.json").read_text())
MODEL_C = {**DEFAULT_TAX_MODEL, "platform_fee": 17.98, "packaging": {"1417272": 10.5, "303330": 0.0}}


@pytest.fixture(autouse=True)
def pinned_model(monkeypatch):
    """plan_meal reads data/tax_model.json; pin model C so a refit doesn't move these tests."""
    monkeypatch.setattr(plan_meal, "load_tax_model", lambda: dict(MODEL_C))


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
    assert rows == [{"restaurant_id": "1417272", "item_total": 129.0, "delivery": 0.0,
                     "taxes_and_charges": 34.93, "to_pay": 164.0, "people": 1, "fees_per_person": 35.0}]
    text = "\n".join(lines)
    assert "Split: Person 1 ₹164.00" in text and "addr_demo_1" not in text
    assert "Fees per person   ₹35.00" in text
    assert not list(tmp_path.glob("cart_*.json"))  # no dump unless asked


def test_plan_fees_per_person_for_a_group(tmp_path):
    sw = FakeSwiggy()
    result, lines = run_plan(sw, tmp_path, people=3, budget=10_000)
    rows = [json.loads(x) for x in (tmp_path / "s.jsonl").read_text().splitlines()]
    assert rows[0]["people"] == 3 and rows[0]["fees_per_person"] == pytest.approx(11.67)
    assert "Fees per person   ₹11.67" in "\n".join(lines)


def test_dump_cart_writes_raw_structured_content(tmp_path):
    sw = FakeSwiggy(to_pay=99_999)  # over budget: every attempt's bill gets dumped
    lines = []
    anyio.run(lambda: plan_meal.plan(sw, "thali", 1, 10_000, True, samples_path=tmp_path / "s.jsonl",
                                     out=lines.append, dump_dir=tmp_path / "dumps"))
    files = sorted((tmp_path / "dumps").glob("cart_*_*.json"))
    assert len(files) == 3
    raw = json.loads(files[0].read_text())
    assert raw["data"]["pricing"]["to_pay"] == 99_999 and raw["data"]["items"]


def test_dump_dir_default_is_gitignored():
    import subprocess
    probe = plan_meal.DUMP_DIR / "cart_20261214-120000_1.json"
    assert subprocess.run(["git", "check-ignore", "-q", str(probe)], cwd=ROOT).returncode == 0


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

def test_refit_without_samples(tmp_path):
    lines = []
    assert refit_tax.main([], tmp_path / "none.jsonl", tmp_path / "m.json", lines.append) is None


# --- refit_tax / analyze_fees -------------------------------------------------------------

ROWS = [
    {"item_total": 98.0, "delivery": 0.0, "taxes_and_charges": 22.88, "to_pay": 121.0},
    {"item_total": 90.0, "delivery": 0.0, "taxes_and_charges": 22.48, "to_pay": 112.0},
    {"restaurant_id": "1417272", "item_total": 119.0, "delivery": 0.0, "taxes_and_charges": 34.43,
     "to_pay": 153.0, "people": 1, "fees_per_person": 34.0},
    {"restaurant_id": "303330", "item_total": 300.0, "delivery": 0.0, "taxes_and_charges": 32.98,
     "to_pay": 333.0, "people": 4, "fees_per_person": 8.25},
]


def write_rows(path, rows=ROWS):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_refit_fits_model_c_and_saves_only_with_flag(tmp_path):
    samples, model = write_rows(tmp_path / "s.jsonl"), tmp_path / "m.json"
    lines = []
    new = refit_tax.main([], samples, model, lines.append)
    assert new["platform_fee"] == pytest.approx(17.98)
    assert new["packaging"] == pytest.approx({"1417272": 10.5, "303330": 0.0})
    assert new["margin"] == DEFAULT_TAX_MODEL["margin"]  # carried over, not fitted
    assert not model.exists() and "Not saved" in lines[-1]
    text = "\n".join(lines)
    assert "mean abs error: old ₹2.63, new ₹0.00, loo ₹5.25" in text
    refit_tax.main(["--save"], samples, model, lines.append)
    saved = load_tax_model(model)
    assert saved["packaging"] == pytest.approx(new["packaging"])
    assert {k: v for k, v in saved.items() if k != "packaging"} == \
        pytest.approx({k: v for k, v in new.items() if k != "packaging"})


def test_refit_keeps_non_fitted_settings(tmp_path):
    model = tmp_path / "m.json"
    save_tax_model({**DEFAULT_TAX_MODEL, "margin": 0.2, "assumed_delivery": 25}, model)
    new = refit_tax.main([], write_rows(tmp_path / "s.jsonl"), model, lambda *_: None)
    assert new["margin"] == 0.2 and new["assumed_delivery"] == 25


def test_leave_one_out_treats_single_restaurant_as_unknown():
    loo = refit_tax.leave_one_out(ROWS, dict(DEFAULT_TAX_MODEL))
    # Pehli Rasoi is seen once: without its row it is unknown -> max other packaging (0).
    assert loo[2] == pytest.approx(34.43 - 10.5)
    # 303330 likewise: unknown -> max packaging seen (Pehli's 10.5): overestimates, by design.
    assert loo[3] == pytest.approx(32.98 + 10.5)
    assert refit_tax.leave_one_out(ROWS[:1], dict(DEFAULT_TAX_MODEL)) == [None]


def test_refit_without_samples(tmp_path):
    lines = []
    assert refit_tax.main([], tmp_path / "none.jsonl", tmp_path / "m.json", lines.append) is None


def test_analyze_fees_tables(tmp_path):
    lines = []
    model = analyze_fees.main(["--dish-price", "100"], write_rows(tmp_path / "s.jsonl"), lines.append)
    text = "\n".join(lines)
    assert model["platform_fee"] == pytest.approx(17.98)
    # components add up to Swiggy's total on every row: nothing unexplained
    comp = [l for l in lines if len(l.split()) == 10 and l.split()[0] in ("?", "1417272", "303330")]
    assert len(comp) == 4 and all(l.split()[6] == "0.00" for l in comp)
    # measured: party of 4 pays 8.25 each vs 34.00 solo
    assert any(l.split()[:2] == ["4", "1"] and "8.25" in l for l in lines)
    assert any(l.split()[:2] == ["1", "1"] and "34.00" in l for l in lines)
    # modelled at ₹100 a dish: 4 people -> fees 37.98, 9.50 each
    assert any(l.split() == ["4", "400", "37.98", "9.50", "13.48"] for l in lines)
    assert "unexpl." in text


def test_analyze_fees_without_samples(tmp_path):
    assert analyze_fees.main([], tmp_path / "none.jsonl", lambda *_: None) is None
