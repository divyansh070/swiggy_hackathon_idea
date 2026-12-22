"""M3 tests: ledger + API end to end with a fake Swiggy client. No network, temp DB."""
import json
from contextlib import asynccontextmanager
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest
from fake_swiggy import MODEL_C, FakeSwiggy
from fastapi.testclient import TestClient

from src import planner
from src.api import create_app
from src.ledger import Ledger, LedgerError
from src.metrics import pooling_saving

T0 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)  # Monday, ISO week 2026-W51


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(planner, "load_tax_model", lambda: dict(MODEL_C))
    clock, fake = Clock(), FakeSwiggy()

    @asynccontextmanager
    async def client_factory():
        yield fake

    ledger = Ledger(tmp_path / "mc.db", now=clock)
    app = create_app(ledger, client_factory, samples_path=tmp_path / "s.jsonl", fee_model=lambda: MODEL_C)
    return TestClient(app), fake, clock, ledger


def student(c, name, top_up=0):
    sid = c.post("/students", json={"name": name}).json()["id"]
    if top_up:
        assert c.post("/topup", json={"student_id": sid, "amount": top_up}).status_code == 200
    return sid


def balances(c):
    return {b["id"]: b["balance"] for b in c.get("/balances").json()}


# --- full flow ----------------------------------------------------------------------------

def test_topup_plan_confirm_flow(env):
    c, fake, _, _ = env
    a, b, d = (student(c, n, 200) for n in ("Student A", "Student B", "Student C"))

    r = c.post("/plan", json={"members": [a, b, d], "query": "thali", "veg": True})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["budget"] == 600 and p["budget_source"] == "pooled balances"
    assert p["restaurant"]["name"] == "Pehli Rasoi" and p["items"][0]["quantity"] == 3
    assert p["bill"]["to_pay"] == 164 and p["fees_per_person"] == pytest.approx(11.67)
    assert p["split"] == {str(a): 54.68, str(b): 54.66, str(d): 54.66}
    assert p["check_budget"]["fits"] and p["check_budget"]["total_shortfall"] == 0
    assert p["order_placed"] is False
    assert fake.calls[-2:] == ["flush_food_cart", "get_food_cart"]  # cart emptied and verified
    assert balances(c) == {a: 200, b: 200, d: 200}  # planning debits nothing

    calls_before = list(fake.calls)
    o = c.post(f"/confirm/{p['plan_id']}").json()
    assert o["status"] == "SIMULATED" and o["already_confirmed"] is False
    assert o["splits"] == {str(a): 54.68, str(b): 54.66, str(d): 54.66}
    # confirm re-verifies the bill with Swiggy (cart rebuilt, read, flushed), never orders
    assert fake.calls[len(calls_before):] == ["get_addresses", "get_food_cart", "update_food_cart",
                                              "get_food_cart", "flush_food_cart", "get_food_cart"]
    assert balances(c) == {a: 145.32, b: 145.34, d: 145.34}
    assert [x["order_id"] for x in c.get("/orders").json()] == [o["order_id"]]


def test_confirm_reverifies_price_and_blocks_on_change(env):
    c, fake, _, _ = env
    a = student(c, "A", 500)
    pid = c.post("/plan", json={"members": [a], "query": "thali", "veg": True}).json()["plan_id"]
    fake.to_pay = 170  # Swiggy's price moved after the plan was shown
    r = c.post(f"/confirm/{pid}")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "price_changed"
    assert r.json()["detail"]["diff"]["prices"]["to_pay"] == {"was": 164, "now": 170}
    assert balances(c) == {a: 500} and c.get("/orders").json() == []  # nothing debited
    assert fake.calls[-2:] == ["flush_food_cart", "get_food_cart"]


def test_double_confirm_is_idempotent(env):
    c, *_ = env
    a, b = student(c, "A", 300), student(c, "B", 300)
    pid = c.post("/plan", json={"members": [a, b], "query": "thali", "veg": True}).json()["plan_id"]
    first = c.post(f"/confirm/{pid}").json()
    second = c.post(f"/confirm/{pid}").json()
    assert second["order_id"] == first["order_id"] and second["already_confirmed"] is True
    assert balances(c) == {a: 218.0, b: 218.0}  # debited once: 164 / 2 = 82 each
    assert len(c.get("/orders").json()) == 1


# --- shortfall ----------------------------------------------------------------------------

def test_shortfall_blocks_confirm_until_topped_up(env):
    c, *_ = env
    rich, poor = student(c, "Rich", 200), student(c, "Poor", 10)
    p = c.post("/plan", json={"members": [rich, poor], "query": "thali", "veg": True, "budget": 400}).json()
    chk = p["check_budget"]
    assert p["budget_source"] == "request"
    assert chk["fits"] is False
    assert chk["shortfall"] == {str(rich): 0.0, str(poor): 72.0} and chk["total_shortfall"] == 72.0

    r = c.post(f"/confirm/{p['plan_id']}")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "shortfall"
    assert r.json()["detail"]["check_budget"]["shortfall"][str(poor)] == 72.0
    assert balances(c) == {rich: 200, poor: 10} and c.get("/orders").json() == []  # nothing debited

    c.post("/topup", json={"student_id": poor, "amount": 72})
    assert c.post(f"/confirm/{p['plan_id']}").status_code == 200
    assert balances(c) == {rich: 118, poor: 0}


def test_check_budget_direct(tmp_path):
    led = Ledger(tmp_path / "x.db")
    a, b = led.add_student("A")["id"], led.add_student("B")["id"]
    led.top_up(a, 50)
    chk = led.check_budget([a, b], 100.01)
    assert chk["shares"] == {a: 50.01, b: 50.0} and chk["shortfall"] == {a: 0.01, b: 50.0}
    assert chk["fits"] is False
    for bad in ([], [a, a], [a, 999]):
        with pytest.raises(LedgerError):
            led.check_budget(bad, 10)


# --- errors -------------------------------------------------------------------------------

def test_input_errors(env):
    c, fake, _, _ = env
    a = student(c, "A", 100)
    assert c.post("/students", json={"name": ""}).status_code == 422
    assert c.post("/topup", json={"student_id": 999, "amount": 10}).status_code == 404
    assert c.post("/topup", json={"student_id": a, "amount": 0}).status_code == 422
    assert c.post("/topup", json={"student_id": a, "amount": 10_001}).status_code == 422
    assert c.post("/plan", json={"members": [a, a], "query": "x"}).status_code == 400
    assert c.post("/plan", json={"members": [999], "query": "x"}).status_code == 404
    assert c.post("/confirm/12345").status_code == 404
    broke = student(c, "Broke")
    r = c.post("/plan", json={"members": [broke], "query": "thali"})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "no_balance"
    assert fake.calls == []  # none of these reached Swiggy


def test_plan_no_fit_and_busy_cart(env, tmp_path):
    c, fake, _, ledger = env
    a = student(c, "A", 50)
    r = c.post("/plan", json={"members": [a], "query": "thali", "veg": True})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "no_fit" and ledger.rows("plans") == []
    fake.cart = [{"menu_item_id": 1, "quantity": 1}]  # someone's real cart
    a2 = student(c, "B", 500)
    r = c.post("/plan", json={"members": [a2], "query": "thali", "veg": True})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "cart_not_empty"
    assert "flush_food_cart" not in fake.calls


# --- metrics ------------------------------------------------------------------------------

def test_metrics(env):
    c, _, clock, _ = env
    a, b, d = (student(c, n, 200) for n in ("A", "B", "C"))  # week 51
    pid = c.post("/plan", json={"members": [a, b, d], "query": "thali", "veg": True}).json()["plan_id"]
    c.post(f"/confirm/{pid}")
    clock.t = T0 + timedelta(days=7)  # week 52
    c.post("/topup", json={"student_id": a, "amount": 50})
    c.post("/topup", json={"student_id": a, "amount": 25})
    solo = c.post("/plan", json={"members": [a], "query": "thali", "veg": True}).json()["plan_id"]
    c.post(f"/confirm/{solo}")

    m = c.get("/metrics").json()
    weeks = {(t["student_id"], t["week"]): (t["count"], t["amount"]) for t in m["top_ups_per_student_per_week"]}
    assert weeks[(a, "2026-W51")] == (1, 200) and weeks[(a, "2026-W52")] == (2, 75)
    assert weeks[(b, "2026-W51")] == (1, 200) and (b, "2026-W52") not in weeks
    assert m["topped_up"] == 675 and m["spent"] == 328  # 164 split three ways + 164 solo
    assert m["redemption_rate"] == pytest.approx(328 / 675, abs=1e-4)
    assert m["unused_balance"] == 347 and m["breakage_rate"] == pytest.approx(347 / 675, abs=1e-4)
    assert m["orders_per_week"] == {"2026-W51": 1, "2026-W52": 1}
    assert m["avg_fees_per_person_by_party_size"] == {
        "1": {"orders": 1, "avg_fees_per_person": 35.0},
        "3": {"orders": 1, "avg_fees_per_person": 11.67}}
    # 3 people, ₹129 food at Pehli Rasoi: solo each = 43*5% + 17.98 + 10.50 = 30.63;
    # 3 * 30.63 = 91.89 vs real pooled fees 35.00 -> 56.89 saved. Solo orders save nothing.
    assert m["fees_saved_by_pooling"]["total"] == 56.89
    assert m["fees_saved_by_pooling"]["by_party_size"] == {"3": 56.89}


def test_pooling_saving_unknown_kitchen_uses_median_packaging():
    bill = {"item_total": 300, "to_pay": 333, "delivery_charge": 0}
    # unknown restaurant: solo each = 75*5% + 17.98 + 5.25 (median of 10.50 and 0) = 26.98; *4 - 33 = 74.92
    assert pooling_saving(bill, 4, "never-seen", MODEL_C) == 74.92
    assert pooling_saving(bill, 4, "303330", MODEL_C) == 53.92  # no packaging there


def test_concurrent_confirms_debit_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    led = Ledger(tmp_path / "c.db")
    a, b = led.add_student("A")["id"], led.add_student("B")["id"]
    led.top_up(a, 100)
    led.top_up(b, 100)
    result = {"restaurant": {"id": "1417272", "name": "Pehli Rasoi"}, "items": [], "fees_per_person": 17.5,
              "bill": {"item_total": 129, "delivery_charge": 0, "taxes_and_charges": 34.93, "to_pay": 164}}
    pid = led.save_plan([a, b], "thali", result)["plan_id"]
    with ThreadPoolExecutor(8) as pool:
        outs = list(pool.map(lambda _: led.confirm(pid), range(8)))
    assert len({o["order_id"] for o in outs}) == 1
    assert sum(not o["already_confirmed"] for o in outs) == 1
    assert {x["id"]: x["balance"] for x in led.balances()} == {a: 18.0, b: 18.0}


# --- M4: web app, names, plan card data, expiry -------------------------------------------

def test_web_app_is_served(env):
    c, *_ = env
    r = c.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    html = r.text
    assert "<title>HostelPool</title>" in html
    assert "Built on Swiggy MCP · prototype: no real orders or payments" in html
    for tab in ("Pocket", "Captain", "Insights"):
        assert tab in html
    for asset, kind in (("/static/app.js", "javascript"), ("/static/style.css", "text/css")):
        r = c.get(asset)
        assert r.status_code == 200 and kind in r.headers["content-type"]


def test_ui_never_injects_html():
    js = (Path(__file__).resolve().parent.parent / "static" / "app.js").read_text()
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "document.write" not in js


def test_student_by_name_and_unique_names(env):
    c, *_ = env
    a = student(c, "Asha", 120)
    r = c.get("/students/by-name", params={"name": "  asha "})
    assert r.status_code == 200 and r.json() == {"id": a, "name": "Asha", "balance": 120.0, "weekly_amount": 500.0, "gate": None}
    r = c.get("/students/by-name", params={"name": "nobody"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
    r = c.post("/students", json={"name": "ASHA "})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "duplicate_name"
    assert [s["name"] for s in c.get("/balances").json()] == ["Asha"]


def test_plan_card_data(env):
    c, *_ = env
    a, b, d = student(c, "Asha", 200), student(c, "Bilal", 200), student(c, "Chen", 40)
    p = c.post("/plan", json={"members": [a, b, d], "query": "thali", "veg": True, "budget": 600}).json()
    assert [(m["name"], m["share"], m["balance_after"], m["shortfall"]) for m in p["members"]] == [
        ("Asha", 54.68, 145.32, 0.0), ("Bilal", 54.66, 145.34, 0.0), ("Chen", 54.66, -14.66, 14.66)]
    fb = p["fee_breakdown"]
    assert (fb["gst"], fb["platform_fee"], fb["packaging"]) == (6.45, 17.98, 10.5)  # Pehli Rasoi, ₹129 food
    assert fb["other"] == 0.0 and fb["inferred"] is True
    assert round(fb["gst"] + fb["platform_fee"] + fb["packaging"] + fb["small_cart_fee"] + fb["other"], 2) \
        == p["bill"]["taxes_and_charges"]
    assert p["saving_per_person"] == 18.96  # 56.89 saved by 3 people (see test_metrics)
    assert p["expires_at"] == "2026-12-14T12:15:00+00:00"
    solo = c.post("/plan", json={"members": [a], "query": "thali", "veg": True}).json()
    assert solo["saving_per_person"] == 0.0


def test_plan_expires_after_15_minutes(env):
    c, _, clock, ledger = env
    a = student(c, "Asha", 500)
    fresh = c.post("/plan", json={"members": [a], "query": "thali", "veg": True}).json()["plan_id"]
    stale = c.post("/plan", json={"members": [a], "query": "thali", "veg": True}).json()["plan_id"]
    clock.t = T0 + timedelta(minutes=15)  # exactly 15 minutes: still fine
    assert c.post(f"/confirm/{fresh}").status_code == 200
    clock.t = T0 + timedelta(minutes=15, seconds=1)
    r = c.post(f"/confirm/{stale}")
    assert r.status_code == 410 and r.json()["detail"]["code"] == "plan_expired"
    assert balances(c) == {a: 336.0} and len(ledger.rows("orders")) == 1  # only the fresh one debited
    # an order that was confirmed in time stays retrievable by re-confirming, however late
    clock.t = T0 + timedelta(days=1)
    again = c.post(f"/confirm/{fresh}")
    assert again.status_code == 200 and again.json()["already_confirmed"] is True


# --- demo polish: real-bill series, seed, icons -----------------------------------------------

from src import seed_demo  # noqa: E402
from src.metrics import real_bill_fees  # noqa: E402

REAL = [  # shape of data/cart_samples.jsonl
    {"item_total": 98.0, "taxes_and_charges": 22.88, "to_pay": 121.0},  # pre-`people` row: skipped
    {"item_total": 119.0, "taxes_and_charges": 34.43, "to_pay": 153.0, "people": 1},
    {"item_total": 238.0, "taxes_and_charges": 40.38, "to_pay": 278.0, "people": 2},
    {"item_total": 357.0, "taxes_and_charges": 46.33, "to_pay": 403.0, "people": 3},
    {"item_total": 357.0, "taxes_and_charges": 46.33, "to_pay": 403.0, "people": 3},
    {"item_total": 300.0, "taxes_and_charges": 32.98, "to_pay": 333.0, "people": 4},
]


def test_real_bill_fees_by_party_size():
    r = real_bill_fees(REAL)
    assert {n: v["avg_fees_per_person"] for n, v in r["by_party_size"].items()} == \
        {1: 34.0, 2: 20.0, 3: 15.33, 4: 8.25}
    assert r["by_party_size"][3]["bills"] == 2
    assert r["times_less"] == 4.12 and r["headline_times"] == 4  # 34 / 8.25, rounded down


def test_real_bill_headline_only_when_data_supports_it():
    assert real_bill_fees([])["headline_times"] is None
    assert real_bill_fees(REAL[1:2])["headline_times"] is None  # solo only: nothing to compare
    no_solo = real_bill_fees(REAL[2:])
    assert no_solo["times_less"] is None and no_solo["headline_times"] is None
    small_gap = [{"item_total": 100, "to_pay": 130, "people": 1}, {"item_total": 200, "to_pay": 230, "people": 2}]
    assert real_bill_fees(small_gap)["headline_times"] == 2  # 30 vs 15: exactly 2x, claimable
    small_gap[1]["to_pay"] = 232  # 30 vs 16: 1.88x, too small for an "N×" headline
    assert real_bill_fees(small_gap)["headline_times"] is None


def test_metrics_endpoint_includes_real_bills(env, tmp_path):
    c, *_ = env
    (tmp_path / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in REAL))
    m = c.get("/metrics").json()
    assert m["real_bills"]["headline_times"] == 4
    assert m["real_bills"]["by_party_size"]["4"]["avg_fees_per_person"] == 8.25
    assert m["avg_fees_per_person_by_party_size"] == {}  # app orders are a separate series


def test_seed_demo_wipes_and_seeds(tmp_path):
    db = tmp_path / "mc.db"
    old = Ledger(db)
    x = old.add_student("Old Student")["id"]
    old.top_up(x, 999)
    old.save_plan([x], "thali", {"restaurant": {"id": "1", "name": "R"}, "items": [], "fees_per_person": 0,
                                 "bill": {"item_total": 1, "delivery_charge": 0, "taxes_and_charges": 0, "to_pay": 1}})
    lines = []
    seed_demo.main([], db, lines.append)
    led = Ledger(db)
    assert [(b["name"], b["balance"]) for b in led.balances()] == \
        [("Div", 500.0), ("Arpit", 500.0), ("Dhruv", 500.0), ("Jay", 120.0)]
    assert {b["gate"] for b in led.balances()} == {"Rajendra Bhawan Gate"}
    assert led.rows("plans") == [] and led.orders() == []
    assert [t["amount"] for t in led.rows("pocket_topups")] == [50000, 50000, 50000, 12000]  # paise
    assert "total  ₹1620" in "\n".join(lines)


def test_tab_icons_are_svg_and_wallet_shows_total(env):
    c, *_ = env
    html = c.get("/").text
    nav = html[html.index('<nav class="tabs"'):html.index("</nav>")]
    assert nav.count("<svg") == 4 and 'aria-hidden="true"' in nav
    for glyph in "◎◍▮":
        assert glyph not in html
    assert 'id="wallet-total"' in html
    js = c.get("/static/app.js").text
    assert "pay up to ${times}× less in fees" in js and "From real Swiggy bills" in js
