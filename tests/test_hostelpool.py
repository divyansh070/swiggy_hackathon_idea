"""HostelPool tests (H0+): accuracy matrix, policy, pockets, captain, pools, gateway. No network."""
import sys
from pathlib import Path

import anyio
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from fake_swiggy import MODEL_C, FakeSwiggy  # noqa: E402
from src import accuracy, planner  # noqa: E402
from src.policy import load_policy  # noqa: E402

BILL = {"item_total": 129, "delivery_charge": 0, "taxes_and_charges": 34.93, "discount": 0, "to_pay": 164}
LINES = [{"menu_item_id": "206596620", "quantity": 1}, {"menu_item_id": "206596599", "quantity": 1}]
PLANNED = {"206596620": 1, "206596599": 1}
PRICES = {"206596620": 119, "206596599": 10}


# --- H0: accuracy matrix -------------------------------------------------------------------

def test_accuracy_all_green_on_real_sample():
    c = accuracy.check(PLANNED, PRICES, LINES, BILL, [82, 82], MODEL_C, "1417272", True)
    assert all(c[k] for k in accuracy.CHECKS), c
    assert c["computed_to_pay"] == 163.93 and c["fee_model_error"] == pytest.approx(0, abs=0.01)


def test_accuracy_flags_each_mismatch():
    c = accuracy.check({"206596620": 2}, {"206596620": 119}, LINES, {**BILL, "to_pay": 170},
                       [100, 64.01], {**MODEL_C, "platform_fee": 30}, "1417272", False)
    assert not any(c[k] for k in accuracy.CHECKS), c


def test_accuracy_discount_counts_in_to_pay():
    bill = {**BILL, "discount": 20, "to_pay": 144}
    assert accuracy.check(PLANNED, PRICES, LINES, bill, [144], MODEL_C, "1417272", True)["to_pay"]


def test_accuracy_live_runner_with_fake_and_report_has_no_pii(tmp_path, monkeypatch):
    monkeypatch.setattr(planner, "load_tax_model", lambda: dict(MODEL_C))
    monkeypatch.setattr(accuracy, "load_tax_model", lambda: dict(MODEL_C))
    sw = FakeSwiggy()
    rows = anyio.run(lambda: accuracy.run_live(sw, 2, 0, log=lambda m: None, samples_path=tmp_path / "s.jsonl"))
    assert len(rows) == 2 and all(r["checks"]["flushed"] and r["checks"]["items"] for r in rows)
    text = accuracy.write_report(rows, tmp_path / "r.md")
    assert "addr_demo_1" not in text and "Student" not in text and "plans checked" in text


def test_accuracy_runner_never_works_around_a_full_cart(tmp_path):
    with pytest.raises(planner.CartNotEmpty):
        anyio.run(lambda: accuracy.run_live(FakeSwiggy(existing_cart=True), 1, 0, log=lambda m: None,
                                            samples_path=tmp_path / "s.jsonl"))


def test_policy_config_has_every_proposed_number():
    p = load_policy()
    assert p["delivery_fee_by_pool_size"] == {"1": "standard", "2": 15, "3": 0}
    assert p["per_meal_cap_for_free_delivery"] == 199 and p["anchor_starter_credit"] == 15
    assert p["pocket_presets"] == [600, 800, 1000] and p["pool_window_minutes"] == 15


# --- H1: Meal Pocket -----------------------------------------------------------------------

import json  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from src.api import create_app  # noqa: E402
from src.ledger import Ledger, LedgerError  # noqa: E402
from src.policy import meals_left, typical_meal_cost  # noqa: E402

T0 = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)
GATE = "Rajendra Bhawan Gate"


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def hp(tmp_path, monkeypatch):
    """App on a temp DB with a fake Swiggy, pinned fee model and policy, and 4 bills of samples."""
    monkeypatch.setattr(planner, "load_tax_model", lambda: dict(MODEL_C))
    samples = tmp_path / "s.jsonl"
    samples.write_text("".join(json.dumps(r) + "\n" for r in [
        {"to_pay": 153, "item_total": 119, "people": 1}, {"to_pay": 278, "item_total": 238, "people": 2},
        {"to_pay": 403, "item_total": 357, "people": 3}, {"to_pay": 600, "item_total": 500, "people": 4}]))
    clock, fake = Clock(), FakeSwiggy()

    @asynccontextmanager
    async def client_factory():
        yield fake

    ledger = Ledger(tmp_path / "hp.db", now=clock)
    pol = load_policy()
    app = create_app(ledger, client_factory, samples_path=samples, fee_model=lambda: MODEL_C, policy=lambda: pol)
    return TestClient(app), fake, clock, ledger, pol


def test_typical_meal_cost_is_median_real_bill_per_person_with_fallback():
    rows = [{"to_pay": 153, "people": 1}, {"to_pay": 278, "people": 2}, {"to_pay": 403, "people": 3},
            {"to_pay": 99}]  # last row predates `people`: skipped
    assert typical_meal_cost(rows, {"typical_meal_price": 140}) == 139.0  # median of 153, 139, 134.33
    assert typical_meal_cost([], {"typical_meal_price": 140}) == 140.0
    assert meals_left(600, 140) == 4 and meals_left(139.99, 140) == 0 and meals_left(5, 0) == 0


def test_pocket_create_set_topup_and_meals_left(hp):
    c, *_ = hp
    s = c.post("/students", json={"name": "Div", "weekly_amount": 600, "gate": GATE}).json()
    assert s["gate"] == GATE and s["weekly_amount"] == 600 and s["balance"] == 0
    r = c.post("/topup", json={"student_id": s["id"], "amount": 600}).json()
    assert r["simulated"] and r["method"] == "UPI · simulated"
    assert r["balance"] == 600 and r["typical_meal_cost"] == 144.5 and r["meals_left"] == 4
    assert r["never_expires"]["label"] == "Proposed"
    p = c.put(f"/pockets/{s['id']}", json={"weekly_amount": 800}).json()
    assert p["weekly_amount"] == 800 and p["gate"] == GATE
    assert [x["meals_left"] for x in c.get("/pockets").json()] == [4]


def test_pocket_rejects_unknown_gate_and_bad_amounts(hp):
    c, *_ = hp
    r = c.post("/students", json={"name": "Div", "gate": "Somewhere Else"})
    assert r.status_code == 400 and r.json()["detail"]["code"] == "unknown_gate"
    sid = c.post("/students", json={"name": "Div"}).json()["id"]
    assert c.put(f"/pockets/{sid}", json={"gate": "Nope"}).status_code == 400
    assert c.put(f"/pockets/{sid}", json={"weekly_amount": -1}).status_code == 422
    assert c.put("/pockets/999", json={"weekly_amount": 600}).status_code == 404
    assert c.post("/topup", json={"student_id": sid, "amount": 100, "method": "card"}).status_code == 422


def test_config_exposes_proposed_numbers_and_gates_not_address_indexes(hp):
    cfg = hp[0].get("/config").json()
    assert cfg["label"] == "Proposed" and cfg["gates"] == [GATE] and cfg["pocket_presets"] == [600, 800, 1000]


def test_credits_are_ledger_rows_in_paise(hp):
    _, _, _, ledger, _ = hp
    sid = ledger.add_student("Div")["id"]
    assert ledger.credit(sid, 15, "starter")["balance"] == 15
    assert ledger.credit(sid, 0.5, "refund")["balance"] == 15.5
    assert [(r["amount"], r["kind"]) for r in ledger.rows("pocket_credits")] == [(1500, "starter"), (50, "refund")]
    with pytest.raises(Exception):
        ledger.credit(sid, 5, "gift")  # only starter/refund
    with pytest.raises(LedgerError):
        ledger.credit(sid, 0, "refund")


# --- H2: Pool Captain ----------------------------------------------------------------------

from fake_swiggy import MARKET, FakeMarket, dish  # noqa: E402

from src import captain  # noqa: E402

MODEL = {**MODEL_C, "packaging": {}}  # FakeMarket charges no packaging


@pytest.mark.parametrize("text,veg,cap,query", [
    ("Veg ≤₹145", True, 145, "thali"),
    ("paneer under 150 non-veg ok", False, 150, "paneer"),
    ("veg thali below rs 120", True, 120, "thali"),
    ("biryani", False, None, "biryani"),
    ("nonveg rolls <= 99", False, 99, "rolls"),
])
def test_parse_request(text, veg, cap, query):
    r = captain.parse(text)
    assert (r["veg"], r["cap"], r["query"]) == (veg, cap, query)


def members(*caps):
    names = ["Div", "Arpit", "Dhruv", "Jay"]
    return [{"id": i + 1, "name": names[i], "cap": c} for i, c in enumerate(caps)]


def test_choose_mixed_cart_each_within_own_cap_from_one_restaurant():
    opts = captain.choose(MARKET, members(145, 120, 160, 140), True, ["thali"], model=MODEL)
    best = opts[0]
    assert best["restaurant"]["id"] == "R1"
    assert [(p["name"], p["dish"], p["price"]) for p in best["picks"]] == [
        ("Div", "Veg Thali", 140), ("Arpit", "Mini Thali", 110), ("Dhruv", "Paneer Thali", 160),
        ("Jay", "Veg Thali", 140)]
    assert all(p["price"] <= p["cap"] for o in opts for p in o["picks"])
    assert {p["menu_item_id"] for o in opts for p in o["picks"]} <= {"11", "12", "13", "14", "21", "23"}  # veg only


def test_choose_drops_restaurant_where_someone_cannot_fit_and_same_dish_toggle():
    opts = captain.choose(MARKET, members(145, 110), True, ["thali"], model=MODEL)
    assert [o["restaurant"]["id"] for o in opts] == ["R1"]  # Campus Dhaba has no thali ≤ ₹145
    assert captain.choose(MARKET, members(145, 100), True, ["thali"], model=MODEL) == []  # no thali ≤ ₹100
    same = captain.choose(MARKET, members(145, 120), True, ["thali"], same_dish=True, model=MODEL)[0]
    assert {p["dish"] for p in same["picks"]} == {"Mini Thali"}  # best dish under the lowest cap
    assert captain.cart_items(same["picks"]) == [{"menu_item_id": "13", "quantity": 2}]


def test_choose_open_pool_ranks_first():
    opts = captain.choose(MARKET, members(200), False, ["thali"], model=MODEL, open_pools={"R2": {"code": "ABCD"}})
    assert opts[0]["restaurant"]["id"] == "R2" and opts[0]["join_pool"] == {"code": "ABCD"}


@pytest.mark.parametrize("to_pay,disc,prices", [(600, 0, [140, 110, 160, 140]), (551, 30, [140, 110, 160, 140]),
                                                (164, 0, [119]), (333, 7.5, [99, 99, 101])])
def test_shares_sum_exactly_to_to_pay(to_pay, disc, prices):
    picks = [{"menu_item_id": str(i)} for i in range(len(prices))]
    lines = [{"menu_item_id": str(i), "quantity": 1, "final_price": p} for i, p in enumerate(prices)]
    out = captain.shares(picks, {"to_pay": to_pay, "discount": disc}, lines)
    assert sum(out) == to_pay * 100
    fees, items = (to_pay - sum(prices) + disc) * 100, sum(prices) * 100
    for o, p in zip(out, prices):  # each share = own dish + equal fees − pro-rata discount, within rounding
        assert abs(o - (p * 100 + fees / len(prices) - disc * 100 * p * 100 / items)) <= len(prices)


def create_four(c, balances=(600, 600, 400, 120)):
    ids = []
    for name, bal in zip(["Div", "Arpit", "Dhruv", "Jay"], balances):
        sid = c.post("/students", json={"name": name, "gate": GATE}).json()["id"]
        if bal:
            c.post("/topup", json={"student_id": sid, "amount": bal})
        ids.append(sid)
    return ids


def captain_env(hp, **kw):
    c, _, clock, ledger, pol = hp
    fake = FakeMarket(**kw)

    @asynccontextmanager
    async def cf():
        yield fake
    app = create_app(ledger, cf, samples_path=c.app.state.samples if hasattr(c.app.state, "samples") else
                     Path(str(ledger.path)).with_name("s.jsonl"), fee_model=lambda: MODEL, policy=lambda: pol)
    return TestClient(app), fake, ledger


def test_captain_live_card_mixed_cart_no_coupon(hp):
    c, fake, ledger = captain_env(hp)
    ids = create_four(c)
    caps = [145, 120, 160, 140]
    r = c.post("/captain", json={"members": [{"id": i, "cap": cp} for i, cp in zip(ids, caps)], "text": "Veg thali"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["restaurant"]["name"] == "Thali House" and p["bill_source"] == "Live from Swiggy"
    assert p["bill"]["item_total"] == 550 and p["bill"]["to_pay"] == 595  # 550 + 27.5 + 17.98 = 595.48
    assert p["coupon"] is None and p["coupon_line"] == "No live coupon applies"
    assert sum(round(m["share"] * 100) for m in p["members"]) == 59500
    assert [m["dish"] for m in p["members"]] == ["Veg Thali", "Mini Thali", "Paneer Thali", "Veg Thali"]
    jay = p["members"][3]
    assert jay["short"] > 0 and jay["balance_after"] < 0  # ₹120 Pocket can't cover a ₹151 share
    assert all(m["saving_vs_solo"] > 0 for m in p["members"])
    assert all(p["accuracy"][k] for k in ("items", "item_total", "to_pay", "split", "flushed"))
    assert fake.calls[-2:] == ["flush_food_cart", "get_food_cart"] and fake.added is None
    assert "update_food_cart" in fake.calls and p["order_placed"] is False
    assert ledger.rows("plans")[0]["query"] == "Veg thali"


def test_captain_applies_best_live_coupon_and_shares_still_sum(hp):
    c, fake, _ = captain_env(hp, coupons=[("SMALL", 10, True), ("BIG", 40, True), ("NOPE", 99, False)])
    ids = create_four(c)
    p = c.post("/captain", json={"members": [{"id": i, "cap": 160} for i in ids], "text": "veg thali"}).json()
    assert p["coupon"] == {"code": "BIG", "discount": 40.0} and p["coupon_line"] == "BIG: −₹40 (live)"
    assert p["bill_before_coupon"]["to_pay"] - p["bill"]["to_pay"] == 40
    assert sum(round(m["share"] * 100) for m in p["members"]) == round(p["bill"]["to_pay"] * 100)
    assert "NOPE" not in str(fake.calls) and fake.calls.count("apply_food_coupon") == 3  # BIG, SMALL, BIG again
    assert fake.added is None  # flushed


def test_captain_coupon_refused_or_zero_means_no_coupon(hp):
    c, *_ = captain_env(hp, coupons=[("ZERO", 0, True), ("BAD", 50, True)], refuse={"BAD"})
    ids = create_four(c)
    p = c.post("/captain", json={"members": [{"id": ids[0], "cap": 150}], "text": "veg thali"}).json()
    assert p["coupon"] is None and p["coupon_line"] == "No live coupon applies"


def test_captain_no_restaurant_fits_uses_fallback_then_422(hp):
    c, fake, _ = captain_env(hp)
    ids = create_four(c)
    r = c.post("/captain", json={"members": [{"id": ids[0], "cap": 50}], "text": "veg thali"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "no_restaurant_fits"
    assert "search_restaurants" in fake.calls and "update_food_cart" not in fake.calls
    ok = c.post("/captain", json={"members": [{"id": ids[0], "cap": 100}], "text": "veg roll"}).json()
    assert ok["restaurant"]["name"] == "Late Night Rolls"  # found via restaurant search + menu


def test_captain_skips_closed_restaurant_and_refuses_full_cart(hp):
    c, fake, _ = captain_env(hp, closed={"R1"})
    ids = create_four(c)
    p = c.post("/captain", json={"members": [{"id": ids[0], "cap": 150}], "text": "veg thali"}).json()
    assert p["restaurant"]["name"] == "Campus Dhaba"
    c2, fake2, _ = captain_env(hp, existing_cart=True)
    r = c2.post("/captain", json={"members": [{"id": ids[0], "cap": 150}], "text": "veg thali"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "cart_not_empty"
    assert "flush_food_cart" not in fake2.calls


def test_captain_input_errors(hp):
    c, fake, _ = captain_env(hp)
    ids = create_four(c)
    assert c.post("/captain", json={"members": [{"id": 999}], "text": "thali"}).status_code == 404
    assert c.post("/captain", json={"members": [{"id": ids[0]}, {"id": ids[0]}], "text": "x"}).status_code == 400
    assert c.post("/captain", json={"members": [{"id": ids[0], "cap": -5}], "text": "x"}).status_code == 422
    assert fake.calls == []


# --- H3: Anchor Pools ----------------------------------------------------------------------

from datetime import timedelta  # noqa: E402

from src.policy import delivery_fee, slot_for, starter_credit  # noqa: E402


def pool_env(hp, demo=True, speed=1, **kw):
    c, _, clock, ledger, pol = hp
    fake = FakeMarket(**kw)

    @asynccontextmanager
    async def cf():
        yield fake
    app = create_app(ledger, cf, samples_path=Path(str(ledger.path)).with_name("s.jsonl"), fee_model=lambda: MODEL,
                     policy=lambda: pol, demo_mode=demo, demo_speed=speed)
    return TestClient(app), fake, clock, ledger


def start_pool(c, ids, caps=(145, 120, 160, 140), text="veg thali"):
    p = c.post("/captain", json={"members": [{"id": i, "cap": cp} for i, cp in zip(ids, caps)], "text": text}).json()
    r = c.post("/pools", json={"plan_id": p["plan_id"]})
    assert r.status_code == 201, r.text
    return r.json()


def test_fee_ladder_is_proposed_and_needs_every_meal_within_199():
    pol = load_policy()
    assert [delivery_fee(pol, n, [140] * n, 29)["fee"] for n in (1, 2, 3, 4, 6)] == [29, 15, 0, 0, 0]
    assert delivery_fee(pol, 1, [140])["fee"] is None  # standard: unknown until Swiggy's bill is read
    assert delivery_fee(pol, 1, [140], 29)["text"] == "Delivery ₹29 now, ₹15 at 2"
    assert delivery_fee(pol, 2, [140, 130], 29)["text"] == "Delivery ₹15 now, free at 3"
    assert delivery_fee(pol, 3, [140, 130, 150], 29)["text"] == "Delivery free"
    free_kitchen = delivery_fee(pol, 1, [140], 0)
    assert [st["fee"] for st in free_kitchen["ladder"]] == [0, 0, 0] and free_kitchen["text"] == "Delivery free now, free at 2"
    assert delivery_fee(pol, 2, [140, 140], 10)["fee"] == 10
    f = delivery_fee(pol, 3, [140, 120, 200], 29)
    assert f["fee"] == 29 and not f["eligible"] and not any(s["current"] for s in f["ladder"])
    assert delivery_fee(pol, 2, [199, 199])["eligible"] and delivery_fee(pol, 2, [140, 140])["label"] == "Proposed"
    assert starter_credit(pol, 1) == 0 and starter_credit(pol, 2) == 15 and starter_credit(pol, 3) == 15
    assert slot_for(pol, "20:15") == "dinner" and slot_for(pol, "00:30") == "late_night"


def test_pool_from_captain_join_share_and_ladder_falls(hp):
    c, fake, clock, ledger = pool_env(hp, delivery=29)
    ids = create_four(c)
    pool = start_pool(c, ids)
    code = pool["code"]
    assert pool["status"] == "OPEN" and len(pool["members"]) == 1 and pool["members"][0]["anchor"]
    real_delivery = pool["swiggy_delivery_charge"]["amount"]
    assert pool["fee_ladder"]["fee"] == real_delivery and pool["seconds_left"] == 900
    assert pool["share"]["whatsapp"].startswith("https://wa.me/?text=") and f"/p/{code}" in pool["share"]["url"]
    assert pool["swiggy_delivery_charge"]["label"] == "Live from Swiggy"  # from the Captain's live bill
    assert [i["name"] for i in pool["invites"]] == ["Arpit", "Dhruv", "Jay"]
    fees = [pool["fee_ladder"]["fee"]]
    menu = c.get(f"/pools/{code}/menu", params={"cap": 120, "veg": True}).json()
    assert {d["name"] for d in menu} == {"Mini Thali", "Dal Rice"}
    p = c.post(f"/pools/{code}/join", json={"student_id": ids[1], "menu_item_id": "13", "cap": 120}).json()
    fees.append(p["fee_ladder"]["fee"])
    p = c.post(f"/pools/{code}/join", json={"student_id": ids[2], "menu_item_id": "12"}).json()
    fees.append(p["fee_ladder"]["fee"])
    assert real_delivery == 29 and fees == [29, 15, 0] and p["fee_ladder"]["ladder"][2]["current"]
    assert p["fee_ladder"]["text"] == "Delivery free"
    assert fake.calls.count("get_restaurant_menu") <= 4  # menu cached for the pool (captain check + 1 read)
    assert c.get(f"/p/{code}").status_code == 200 and "HostelPool" in c.get(f"/p/{code}").text
    left = c.post(f"/pools/{code}/leave", json={"student_id": ids[2]}).json()
    assert [m["name"] for m in left["members"]] == ["Div", "Arpit"]
    assert c.post(f"/pools/{code}/leave", json={"student_id": ids[0]}).status_code == 400  # anchor can't leave


def test_join_rules_cap_shortfall_duplicate_and_bad_dish(hp):
    c, *_ = pool_env(hp)
    ids = create_four(c)
    code = start_pool(c, ids)["code"]
    r = c.post(f"/pools/{code}/join", json={"student_id": ids[1], "menu_item_id": "12", "cap": 120})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "over_cap"
    r = c.post(f"/pools/{code}/join", json={"student_id": ids[3], "menu_item_id": "12"})  # Jay: ₹120 Pocket
    assert r.status_code == 409 and r.json()["detail"]["code"] == "pocket_short"
    assert r.json()["detail"]["have"] == 120
    r = c.post(f"/pools/{code}/join", json={"student_id": ids[0], "menu_item_id": "13"})
    assert r.status_code == 400  # anchor already in
    assert c.post(f"/pools/{code}/join", json={"student_id": ids[1], "menu_item_id": "21"}).status_code == 404
    assert c.get("/pools/ZZZZ").status_code == 404


def test_timer_expiry_underfilled_then_resolve_paths(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    a = start_pool(c, ids)
    c.post(f"/pools/{a['code']}/join", json={"student_id": ids[1], "menu_item_id": "13"})
    clock.t = T0 + timedelta(minutes=15)
    exp = c.get(f"/pools/{a['code']}").json()
    assert exp["status"] == "EXPIRED_UNDERFILLED" and not exp["joins_open"]
    assert c.post(f"/pools/{a['code']}/join", json={"student_id": ids[2], "menu_item_id": "12"}).status_code == 409
    assert c.post(f"/pools/{a['code']}/resolve", json={"student_id": ids[1], "choice": "roll"}).status_code == 400
    rolled = c.post(f"/pools/{a['code']}/resolve", json={"student_id": ids[0], "choice": "roll"}).json()
    assert rolled["status"] == "RESOLVED" and rolled["resolution"] == "roll"
    new = c.get(f"/pools/{rolled['rolled_to']}").json()
    assert new["status"] == "OPEN" and new["slot"] != a["slot"] and [m["name"] for m in new["members"]] == ["Div", "Arpit"]
    # another underfilled pool: cancel at ₹0, nothing debited
    clock.t = T0 + timedelta(minutes=30)
    c.get(f"/pools/{new['code']}")
    gone = c.post(f"/pools/{new['code']}/resolve", json={"student_id": ids[0], "choice": "cancel"}).json()
    assert gone["status"] == "CANCELLED" and ledger.rows("pocket_debits") == []


def test_underfilled_pay_split_fee_then_lock(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    a = start_pool(c, ids)["code"]
    c.post(f"/pools/{a}/join", json={"student_id": ids[1], "menu_item_id": "13"})
    clock.t = T0 + timedelta(minutes=16)
    assert c.post(f"/pools/{a}/lock", json={"student_id": ids[0]}).status_code == 409  # must decide first
    assert c.post(f"/pools/{a}/resolve", json={"student_id": ids[0], "choice": "pay_split_fee"}).json()["can_lock"]
    locked = c.post(f"/pools/{a}/lock", json={"student_id": ids[0]}).json()
    assert locked["status"] == "LOCKED" and locked["starter"]["credited"] == 0  # 1 joiner: no starter credit


def test_full_pool_timer_end_lock_due_and_starter_credit_once(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    code = start_pool(c, ids)["code"]
    for sid, mid in ((ids[1], "13"), (ids[2], "12")):
        c.post(f"/pools/{code}/join", json={"student_id": sid, "menu_item_id": mid})
    clock.t = T0 + timedelta(minutes=15)
    due = c.get(f"/pools/{code}").json()
    assert due["status"] == "OPEN" and due["lock_due"] and not due["joins_open"]
    before = {b["id"]: b["balance"] for b in ledger.balances()}
    assert c.post(f"/pools/{code}/lock", json={"student_id": ids[1]}).status_code == 400  # only anchor
    locked = c.post(f"/pools/{code}/lock", json={"student_id": ids[0]}).json()
    assert locked["status"] == "LOCKED" and locked["bill_source"] == "Live from Swiggy"
    assert sum(round(m["share"] * 100) for m in locked["members"]) == round(locked["bill"]["to_pay"] * 100)
    assert locked["starter"]["credited"] == 15
    after = {b["id"]: b["balance"] for b in ledger.balances()}
    assert after[ids[0]] == before[ids[0]] + 15 and after[ids[1]] == before[ids[1]]  # only the starter credit
    assert c.post(f"/pools/{code}/lock", json={"student_id": ids[0]}).status_code == 409  # already locked
    assert [r["kind"] for r in ledger.rows("pocket_credits")] == ["starter"]
    assert fake.added is None and fake.calls[-2:] == ["flush_food_cart", "get_food_cart"]


def test_lock_price_change_needs_anchor_reconfirm(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    code = start_pool(c, ids)["code"]
    c.post(f"/pools/{code}/join", json={"student_id": ids[1], "menu_item_id": "13"})
    fake.price_bump = {"13": 5}  # Mini Thali now ₹115
    r = c.post(f"/pools/{code}/lock", json={"student_id": ids[0]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "needs_reconfirm"
    assert r.json()["detail"]["changes"] == [{"name": "Arpit", "dish": "Mini Thali", "was": 110, "now": 115}]
    assert c.get(f"/pools/{code}").json()["status"] == "OPEN"
    ok = c.post(f"/pools/{code}/lock", json={"student_id": ids[0], "accept_changes": True}).json()
    assert ok["status"] == "LOCKED" and ok["members"][1]["price"] == 115


def test_lock_out_of_stock_member_removed_and_not_charged(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    code = start_pool(c, ids)["code"]
    for sid, mid in ((ids[1], "13"), (ids[2], "12")):
        c.post(f"/pools/{code}/join", json={"student_id": sid, "menu_item_id": mid})
    fake.sold_out = {"12"}
    before = {b["id"]: b["balance"] for b in ledger.balances()}
    r = c.post(f"/pools/{code}/lock", json={"student_id": ids[0]}).json()
    assert r["status"] == "LOCKED" and [m["name"] for m in r["members"]] == ["Div", "Arpit"]
    assert r["removed"] == [{"name": "Dhruv", "dish": "Paneer Thali", "refund": "not charged (removed before checkout)"}]
    assert {b["id"]: b["balance"] for b in ledger.balances()}[ids[2]] == before[ids[2]]
    assert sum(round(m["share"] * 100) for m in r["members"]) == round(r["bill"]["to_pay"] * 100)
    assert r["starter"]["credited"] == 0  # only 1 joiner left
    fake.sold_out = set()
    other = start_pool(c, ids)["code"]
    fake.sold_out = {"11"}  # the anchor's own dish sells out after the pool opened
    r = c.post(f"/pools/{other}/lock", json={"student_id": ids[0]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "anchor_out_of_stock"


def test_simulate_join_demo_only_uses_captain_invites(hp):
    c, *_ = pool_env(hp, demo=False)
    ids = create_four(c)
    code = start_pool(c, ids)["code"]
    assert c.post(f"/pools/{code}/simulate-join").status_code == 404
    c2, *_ = pool_env(hp, demo=True, speed=10)
    p = c2.post("/pools", json={"plan_id": c2.post("/captain", json={
        "members": [{"id": i, "cap": 160} for i in ids[:3]], "text": "veg thali"}).json()["plan_id"]}).json()
    assert p["seconds_left"] == 90  # DEMO_SPEED=10
    for expect in (["Div", "Arpit"], ["Div", "Arpit", "Dhruv"], ["Div", "Arpit", "Dhruv", "Jay"]):
        r = c2.post(f"/pools/{p['code']}/simulate-join")
        if r.status_code == 409:  # Jay's ₹120 Pocket can't cover a meal: that's the shortfall demo
            assert r.json()["detail"]["code"] == "pocket_short"
            break
        assert [m["name"] for m in r.json()["members"]] == expect


def test_captain_suggests_joining_an_open_pool(hp):
    c, *_ = pool_env(hp)
    ids = create_four(c)
    code = start_pool(c, ids, caps=(160,))["code"]
    p = c.post("/captain", json={"members": [{"id": ids[1], "cap": 160}], "text": "veg thali"}).json()
    assert p["join_pool"]["code"] == code


def test_cancel_open_pool_by_anchor_only(hp):
    c, *_ = pool_env(hp)
    ids = create_four(c)
    code = start_pool(c, ids)["code"]
    assert c.post(f"/pools/{code}/cancel", json={"student_id": ids[1]}).status_code == 400
    assert c.post(f"/pools/{code}/cancel", json={"student_id": ids[0]}).json()["status"] == "CANCELLED"


# --- H4: checkout, gate pickup, order gateway ----------------------------------------------

import ast  # noqa: E402

from src import gateway  # noqa: E402


def locked_pool(c, ids, joins=((1, "13"), (2, "12"))):
    code = start_pool(c, ids)["code"]
    for i, mid in joins:
        c.post(f"/pools/{code}/join", json={"student_id": ids[i], "menu_item_id": mid})
    r = c.post(f"/pools/{code}/lock", json={"student_id": ids[0]})
    assert r.status_code == 200, r.text
    return r.json()


def test_checkout_pocket_debits_shares_pins_and_is_idempotent(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    pool = locked_pool(c, ids)
    code = pool["code"]
    before = {b["id"]: b["balance"] for b in ledger.balances()}
    assert c.post(f"/pools/{code}/checkout", json={"student_id": ids[0]}).json()["detail"]["code"] == "needs_confirmation"
    assert c.post(f"/pools/{code}/checkout", json={"student_id": ids[1], "confirm": True}).status_code == 400
    r = c.post(f"/pools/{code}/checkout", json={"student_id": ids[0], "confirm": True}).json()
    assert r["status"] == "CHECKED_OUT" and r["receipt"] == "SIMULATED — no order placed" and r["order_placed"] is False
    assert r["order"]["order_ref"].startswith(f"SIM-{code}")
    after = {b["id"]: b["balance"] for b in ledger.balances()}
    for m in r["members"]:
        assert round(before[m["student_id"]] - after[m["student_id"]], 2) == m["share"]
    pins = [b["pin"] for b in r["order"]["bags"]]
    assert len(set(pins)) == 3 and all(len(p) == 4 and p.isdigit() for p in pins)
    assert r["order"]["bags"][1]["label"] == f"Bag 2/3 · Arpit · PIN {pins[1]}"
    again = c.post(f"/pools/{code}/checkout", json={"student_id": ids[0], "confirm": True}).json()
    assert again["already_checked_out"] and again["order"]["order_ref"] == r["order"]["order_ref"]
    assert {b["id"]: b["balance"] for b in ledger.balances()} == after  # no double debit
    assert not any(t in fake.calls for t in gateway.ORDER_TOOLS)


def test_checkout_shortfall_blocks_everyone_and_upi_cod_leave_pockets(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    pool = locked_pool(c, ids)
    # Arpit spends most of his Pocket elsewhere after joining
    with ledger._tx(write_lock=True) as db:
        db.execute("UPDATE pockets SET balance = 1000 WHERE student_id = ?", (ids[1],))
    before = {b["id"]: b["balance"] for b in ledger.balances()}
    r = c.post(f"/pools/{pool['code']}/checkout", json={"student_id": ids[0], "confirm": True})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "pockets_short" and "Arpit" in r.json()["detail"]["short"]
    assert {b["id"]: b["balance"] for b in ledger.balances()} == before and ledger.rows("pocket_debits") == []
    ok = c.post(f"/pools/{pool['code']}/checkout", json={"student_id": ids[0], "confirm": True, "method": "cod"}).json()
    assert ok["order"]["method"] == "cod" and {b["id"]: b["balance"] for b in ledger.balances()} == before


def test_tracking_timeline_is_simulated_and_advances(hp):
    c, fake, clock, ledger = pool_env(hp, speed=10)
    ids = create_four(c)
    code = locked_pool(c, ids)["code"]
    c.post(f"/pools/{code}/checkout", json={"student_id": ids[0], "confirm": True})
    t = c.get(f"/pools/{code}").json()["tracking"]
    assert t["simulated"] and t["status"] == "PLACED" and t["steps"][-1]["label"] == f"At {GATE}"
    clock.t += timedelta(minutes=4.1)  # 41 demo-minutes at DEMO_SPEED=10: past the slowest simulated arrival
    t = c.get(f"/pools/{code}").json()["tracking"]
    assert t["status"] == "AT_GATE" and t["etaMinutes"] == 0 and all(s["done"] for s in t["steps"])


def test_kitchen_cancel_refunds_every_pocket_instantly(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    code = locked_pool(c, ids)["code"]
    assert c.post(f"/pools/{code}/simulate-kitchen-cancel").status_code == 409  # not checked out yet
    before = {b["id"]: b["balance"] for b in ledger.balances()}
    c.post(f"/pools/{code}/checkout", json={"student_id": ids[0], "confirm": True})
    r = c.post(f"/pools/{code}/simulate-kitchen-cancel").json()
    assert r["status"] == "KITCHEN_CANCELLED" and r["order"]["status"] == "KITCHEN_CANCELLED"
    assert {b["id"]: b["balance"] for b in ledger.balances()} == before
    assert sorted(x["kind"] for x in ledger.rows("pocket_credits")) == ["refund"] * 3 + ["starter"]
    c2, *_ = pool_env(hp, demo=False)
    assert c2.post(f"/pools/{code}/simulate-kitchen-cancel").status_code == 404


class FakeOrderServer:
    """Swiggy's documented order states: place -> PENDING_PAYMENT, status SUCCESS/FAILED, confirm -> PLACED."""

    def __init__(self, payment="SUCCESS", timeout=False):
        self.calls, self.orders, self.payment, self.timeout = [], {}, payment, timeout

    async def call(self, name, **kw):
        self.calls.append(name)
        if name == "get_payment_options":
            return {"methods": ["Cash"]}
        if name == "place_food_order":
            oid = f"O{len(self.orders) + 1}"
            self.orders[oid] = "PENDING_PAYMENT"
            if self.timeout:
                raise TimeoutError("no response")
            return {"orderId": oid, "paasId": "P" + oid, "status": "PENDING_PAYMENT"}
        if name == "check_payment_status":
            return {"status": self.payment}
        if name == "confirm_order":
            self.orders[kw["orderId"]] = "PLACED"
            return {"status": "PLACED"}
        raise AssertionError(name)


def run(coro_fn):
    return anyio.run(coro_fn)


def test_swiggy_gateway_locked_without_env_and_client_never_sends(monkeypatch):
    monkeypatch.delenv("ORDERING_ENABLED", raising=False)
    with pytest.raises(gateway.OrderingDisabled):
        gateway.SwiggyGateway(FakeOrderServer(), "addr")
    with pytest.raises(gateway.OrderingDisabled):
        gateway.SwiggyOrderingClient()
    monkeypatch.setenv("ORDERING_ENABLED", "true")
    client = gateway.SwiggyOrderingClient()
    with pytest.raises(gateway.OrderingDisabled):
        run(lambda: client.call("place_food_order"))  # lock 4: no transport, even when enabled
    with pytest.raises(PermissionError):
        run(lambda: client.call("update_food_cart"))


def test_swiggy_gateway_success_flow_and_idempotency(monkeypatch):
    monkeypatch.setenv("ORDERING_ENABLED", "true")
    srv = FakeOrderServer()
    gw = gateway.SwiggyGateway(srv, "addr")
    with pytest.raises(gateway.NeedsConfirmation):
        run(lambda: gw.place({"code": "X"}, confirmed=False, idempotency_key="pool-1"))
    assert srv.calls == []
    r = run(lambda: gw.place({"code": "X"}, confirmed=True, idempotency_key="pool-1"))
    assert r["status"] == "PLACED" and srv.orders == {"O1": "PLACED"}
    assert srv.calls == ["get_payment_options", "place_food_order", "check_payment_status", "confirm_order"]
    assert run(lambda: gw.place({"code": "X"}, confirmed=True, idempotency_key="pool-1")) == r
    assert srv.calls.count("place_food_order") == 1


def test_swiggy_gateway_payment_failure_and_timeout_never_retry(monkeypatch):
    monkeypatch.setenv("ORDERING_ENABLED", "true")
    srv = FakeOrderServer(payment="FAILED")
    r = run(lambda: gateway.SwiggyGateway(srv, "addr").place({}, confirmed=True, idempotency_key="k"))
    assert r["status"] == "PAYMENT_FAILED" and "confirm_order" not in srv.calls
    srv = FakeOrderServer(timeout=True)
    gw = gateway.SwiggyGateway(srv, "addr")
    with pytest.raises(gateway.OrderStatusUnknown):
        run(lambda: gw.place({}, confirmed=True, idempotency_key="k"))
    assert srv.calls.count("place_food_order") == 1 and "confirm_order" not in srv.calls
    srv = FakeOrderServer(payment="PENDING")
    with pytest.raises(gateway.OrderStatusUnknown):
        run(lambda: gateway.SwiggyGateway(srv, "addr").place({}, confirmed=True, idempotency_key="k"))
    assert "confirm_order" not in srv.calls


def test_api_never_imports_or_builds_swiggy_gateway():
    src = (ROOT / "src" / "api.py").read_text()
    names = {n.id for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Name)}
    names |= {a.name for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ImportFrom) for a in n.names}
    attrs = {n.attr for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Attribute)}
    for forbidden in ("SwiggyGateway", "SwiggyOrderingClient"):
        assert forbidden not in names | attrs and forbidden not in src
    import src.api as api_mod
    assert not hasattr(api_mod, "SwiggyGateway") and not hasattr(api_mod, "SwiggyOrderingClient")
    from src.swiggy_client import ALLOWED_TOOLS
    assert not (ALLOWED_TOOLS & gateway.ORDER_TOOLS)  # lock 1 still holds


# --- H5: Insights -------------------------------------------------------------------------

from src import metrics  # noqa: E402


def test_unit_economics_defaults_reproduce_the_final_deck_table():
    pol = load_policy()
    ue = {k: v for k, v in pol["unit_economics"].items() if not k.startswith("_")}
    r = metrics.unit_economics(**ue)
    assert [x["delivery_cost"] for x in r["rows"]] == [68, 36, 25, 20]
    assert [x["contribution"] for x in r["rows"]] == [-2, 16, 9, 15]
    assert [x["per_100_food"] for x in r["rows"]] == [-1.4, 11.2, 6.2, 10.9]
    assert pol["unit_economics"]["_fitted"] == ["standard_delivery", "other_costs"]
    with pytest.raises(ValueError):
        metrics.unit_economics(meal_price=0)


def test_unit_economics_endpoint_is_editable(hp):
    c = hp[0]
    d = c.get("/unit-economics").json()
    assert [x["contribution"] for x in d["rows"]] == [-2, 16, 9, 15] and d["fitted"]
    r = c.get("/unit-economics", params={"extra_order_cost": 0, "other_costs": 0}).json()
    assert [x["delivery_cost"] for x in r["rows"]] == [68, 34, 23, 17] and r["inputs"]["meal_price"] == 140
    assert c.get("/unit-economics", params={"commission_rate": 2}).status_code == 422


def test_worked_example_same_dish_solo_vs_pool_from_real_rows():
    rows = [{"restaurant_id": "R", "item_total": 119, "to_pay": 153, "people": 1, "item_count": 1},
            {"restaurant_id": "R", "item_total": 476, "to_pay": 528, "people": 4, "item_count": 4},
            {"restaurant_id": "R", "item_total": 437, "to_pay": 487, "people": 3, "item_count": 3},  # mixed dishes
            {"item_total": 98, "to_pay": 121}]
    w = metrics.worked_example(rows)
    assert (w["solo_to_pay"], w["pool_size"], w["pool_each"], w["saving_each"]) == (153, 4, 132, 21)
    assert metrics.worked_example(rows[1:]) is None


def test_insights_kpis_from_pool_lifecycle(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c, balances=(600, 600, 600, 600))
    a = locked_pool(c, ids, joins=((1, "13"), (2, "12"), (3, "11")))  # 4 members, all ≤ ₹199
    c.post(f"/pools/{a['code']}/checkout", json={"student_id": ids[0], "confirm": True})
    b = start_pool(c, ids)["code"]  # underfilled, then cancelled at ₹0
    clock.t = T0 + timedelta(minutes=20)
    c.get(f"/pools/{b}")
    c.post(f"/pools/{b}/resolve", json={"student_id": ids[0], "choice": "cancel"})
    k = c.get("/insights").json()
    kp = k["kpis"]
    assert kp["avg_orders_per_pool"]["value"] == 4 and kp["avg_orders_per_pool"]["target"] == "≥ 2.8"
    assert kp["pool_fill_rate"]["value"] == 0.5 and kp["unfilled_cancel_rate"]["value"] == 0.5
    assert kp["share_of_orders_le_199"]["value"] == 1.0 and kp["topups_per_student_per_week"]["value"] == 1.0
    assert [x["contribution"] for x in k["unit_economics"]["rows"]] == [-2, 16, 9, 15]
    assert k["coupons"]["live_carts_checked"] >= 2 and k["coupons"]["applied"] == 0
    assert k["real_bills"]["by_party_size"]  # from the fixture's sample bills


# --- H6: the demo script, end to end on the seeded data ------------------------------------

def test_demo_script_end_to_end(hp, tmp_path):
    from src import seed_demo
    _, _, clock, _, pol = hp
    db = tmp_path / "demo.db"
    seed_demo.main([], db, lambda *_: None)
    fake = FakeMarket()

    @asynccontextmanager
    async def cf():
        yield fake
    c = TestClient(create_app(Ledger(db, now=clock), cf, samples_path=tmp_path / "s.jsonl", fee_model=lambda: MODEL,
                              policy=lambda: pol, demo_mode=True, demo_speed=10))
    ids = {b["name"]: b["id"] for b in c.get("/balances").json()}
    assert c.put(f"/pockets/{ids['Div']}", json={"weekly_amount": 800}).status_code == 200      # 1 Set Pocket
    plan = c.post("/captain", json={"members": [{"id": i, "cap": 145} for i in ids.values()],    # 2 Ask Captain
                                    "text": "Veg ≤₹145"}).json()
    assert len(plan["members"]) == 4 and all(m["price"] <= 145 for m in plan["members"])
    pool = c.post("/pools", json={"plan_id": plan["plan_id"]}).json()                            # 3 Start pool
    assert pool["share"]["whatsapp"] and pool["seconds_left"] == 90                              # 4 share card
    code = pool["code"]
    assert c.post(f"/pools/{code}/simulate-join").status_code == 200                              # 5 joins
    assert c.post(f"/pools/{code}/simulate-join").status_code == 200
    short = c.post(f"/pools/{code}/simulate-join")
    assert short.json()["detail"]["code"] == "pocket_short"                                       # Jay ₹120
    c.post("/topup", json={"student_id": ids["Jay"], "amount": 200})
    full = c.post(f"/pools/{code}/simulate-join").json()
    assert len(full["members"]) == 4 and full["fee_ladder"]["fee"] == 0
    clock.t += timedelta(seconds=90)
    assert c.get(f"/pools/{code}").json()["lock_due"]
    locked = c.post(f"/pools/{code}/lock", json={"student_id": ids["Div"]}).json()               # 6 coupon + lock
    assert locked["status"] == "LOCKED" and locked["starter"]["credited"] == 15
    out = c.post(f"/pools/{code}/checkout", json={"student_id": ids["Div"], "confirm": True}).json()  # 7 checkout
    assert out["receipt"] == "SIMULATED — no order placed" and len(out["order"]["bags"]) == 4   # 8 gate PINs
    assert out["tracking"]["simulated"]                                                         # 9 tracking
    k = c.get("/insights").json()                                                               # 10 Insights
    assert k["kpis"]["avg_orders_per_pool"]["value"] == 4
    assert fake.added is None and not any(t in fake.calls for t in gateway.ORDER_TOOLS)


def test_accuracy_run_keeps_finished_rows_when_the_server_dies(monkeypatch, tmp_path):
    from src import accuracy, planner as pl
    good = {"restaurant": {"id": "R", "name": "R"}, "bill": {"to_pay": 1}}
    calls = []

    async def fake_plan(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise ConnectionError("server down")
        return good
    monkeypatch.setattr(pl, "plan", fake_plan)
    monkeypatch.setattr(accuracy, "check_plan", lambda res, model: {k: True for k in accuracy.CHECKS} | {"fee_model_error": 0})
    rows = anyio.run(lambda: accuracy.run_live(None, 5, 0, log=lambda *_: None, samples_path=tmp_path / "s"))
    assert len(calls) == 2 and "checks" in rows[0] and rows[1]["error"] == "stopped: ConnectionError"


def test_stock_is_checked_when_a_pool_opens(hp):
    c, fake, clock, ledger = pool_env(hp)
    ids = create_four(c)
    plan = c.post("/captain", json={"members": [{"id": i, "cap": cp} for i, cp in zip(ids, (145, 120, 160, 140))],
                                    "text": "veg thali"}).json()
    fake.sold_out = {"12"}  # Dhruv's Paneer Thali sells out between the Captain and "Start pool"
    n = fake.calls.count("get_restaurant_menu")
    pool = c.post("/pools", json={"plan_id": plan["plan_id"]}).json()
    assert fake.calls.count("get_restaurant_menu") > n
    assert pool["stock_check"]["at_open"] and pool["stock_check"]["sold_out_at_open"] == ["Paneer Thali"]
    assert [i["name"] for i in pool["invites"]] == ["Arpit", "Jay"]
    fake.sold_out = {"11"}  # the anchor's own dish
    r = c.post("/pools", json={"plan_id": plan["plan_id"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "anchor_out_of_stock"
    fake.sold_out = {"13"}
    r = c.post("/pools", json={"anchor_id": ids[1], "restaurant_id": "R1", "menu_item_id": "13"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "dish_not_found"
    ok = c.post("/pools", json={"anchor_id": ids[1], "restaurant_id": "R1", "menu_item_id": "14"}).json()
    assert ok["stock_check"]["at_open"]


def test_open_pool_nearby_copy_on_captain(hp):
    c, *_ = pool_env(hp)
    ids = create_four(c)
    code = start_pool(c, ids, caps=(160,))["code"]
    dish = c.get(f"/pools/{code}/menu", params={"cap": 160}).json()[0]["menu_item_id"]
    assert c.post(f"/pools/{code}/join", json={"student_id": ids[1], "menu_item_id": dish}).status_code == 200
    hp[2].t += timedelta(minutes=3, seconds=10)
    near = c.get("/pools").json()
    assert near[0]["code"] == code and near[0]["text"] == "Open pool nearby: 2 in, 12 min left"
    p = c.post("/captain", json={"members": [{"id": ids[2], "cap": 160}], "text": "veg thali"}).json()
    assert p["join_pool"]["text"] == "Open pool nearby: 2 in, 12 min left"


def test_gate_pickup_collected_marks_the_bag(hp):
    c, fake, clock, ledger = pool_env(hp, speed=10)
    ids = create_four(c)
    code = locked_pool(c, ids)["code"]
    out = c.post(f"/pools/{code}/checkout", json={"student_id": ids[0], "confirm": True}).json()
    assert out["pickup_point"] == "Gate 2" and out["order"]["bags"][1]["text"] == "Bag 2 of 3, labelled"
    r = c.post(f"/pools/{code}/collect", json={"student_id": ids[1]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_at_gate"
    clock.t += timedelta(minutes=4.1)
    bags = c.post(f"/pools/{code}/collect", json={"student_id": ids[1]}).json()["order"]["bags"]
    assert [bool(b["collected_at"]) for b in bags] == [False, True, False]
    again = c.post(f"/pools/{code}/collect", json={"student_id": ids[1]}).json()["order"]["bags"]
    assert again[1]["collected_at"] == bags[1]["collected_at"]
    assert c.post(f"/pools/{code}/collect", json={"student_id": ids[3]}).status_code == 400  # Jay isn't in it


def test_ui_copy_matches_slide_3(hp):
    c = hp[0]
    js = c.get("/static/app.js").text
    for copy in ("Pool locked: ", "Pay from Pocket", '"Collected"', "Join pool", "At ${p.pickup_point}"):
        assert copy in js


def test_payment_sheet_defaults_to_swiggy_money_pocket(hp):
    html = hp[0].get("/").text
    sheet = html[html.index('<dialog id="checkout"'):html.index("</dialog>", html.index('<dialog id="checkout"'))]
    options = [line for line in sheet.splitlines() if 'name="pay"' in line]
    assert "Swiggy Money (Pocket)" in options[0] and "checked" in options[0] and 'value="pocket"' in options[0]
    assert all("simulated" in o for o in options) and len(options) == 3


def test_seeded_demo_pool_mixes_dishes_from_one_kitchen(hp, tmp_path):
    from src import seed_demo
    from fake_swiggy import dish
    _, _, clock, _, pol = hp
    db = tmp_path / "demo.db"
    lines = []
    seed_demo.main([], db, lines.append)
    assert "Jay is short" in lines[-1]
    kitchen = [dish("41", "Rajma Rice Bowl", 140, "K", "Roorkee Kitchen"), dish("42", "Paneer Roll", 130, "K", "Roorkee Kitchen"),
               dish("43", "Veg Thali", 150, "K", "Roorkee Kitchen"), dish("44", "Chicken Bowl", 145, "K", "Roorkee Kitchen", veg=False),
               dish("45", "Dal Rice", 90, "K", "Roorkee Kitchen"), dish("46", "Family Thali", 320, "K", "Roorkee Kitchen")]
    fake = FakeMarket(items=kitchen)

    @asynccontextmanager
    async def cf():
        yield fake
    c = TestClient(create_app(Ledger(db, now=clock), cf, samples_path=tmp_path / "s.jsonl", fee_model=lambda: MODEL,
                              policy=lambda: pol, demo_mode=True, demo_speed=10))
    ids = {b["name"]: b["id"] for b in c.get("/balances").json()}
    plan = c.post("/captain", json={"members": [{"id": ids["Div"], "cap": 145}], "text": "Veg ≤₹145"}).json()
    code = c.post("/pools", json={"plan_id": plan["plan_id"]}).json()["code"]
    for _ in range(2):
        r = c.post(f"/pools/{code}/simulate-join").json()
    assert [m["name"] for m in r["members"]] == ["Div", "Arpit", "Dhruv"]
    assert sorted(m["dish"] for m in r["members"]) == ["Paneer Roll", "Rajma Rice Bowl", "Veg Thali"]
    assert all(130 <= m["price"] <= 150 for m in r["members"]) and r["fee_ladder"]["text"] == "Delivery free"
    jay = c.post(f"/pools/{code}/simulate-join")
    assert jay.status_code == 409 and jay.json()["detail"]["code"] == "pocket_short"
    locked = c.post(f"/pools/{code}/lock", json={"student_id": ids["Div"]}).json()
    assert locked["status"] == "LOCKED" and len(locked["members"]) == 3


def test_late_deliveries_guardrail_from_simulated_deliveries(hp):
    from src.gateway import arrival_minutes, tracking
    spread = load_policy()["simulated_delivery"]
    draws = [arrival_minutes(f"SIM-{i}", spread) for i in range(4000)]
    assert min(draws) >= 18 and max(draws) <= 40 and len(set(draws)) > 100       # a spread, not a constant
    assert arrival_minutes("SIM-1", spread) == arrival_minutes("SIM-1", spread)   # seeded per order
    late = sum(d > 30 for d in draws) / len(draws)
    assert abs(late - 0.303) < 0.03  # triangular(18, 40, 25): P(> 30) = 10² / (22 × 15) ≈ 30%
    t = tracking("SIM-1", "G", T0, T0 + timedelta(hours=1), 1, 30, spread)
    assert t["arrivalMinutes"] == arrival_minutes("SIM-1", spread) and t["late"] == (t["arrivalMinutes"] > 30)
    assert [s["at"] for s in t["steps"]] == sorted(s["at"] for s in t["steps"])
    c, fake, clock, ledger = pool_env(hp, speed=10)
    ids = create_four(c, balances=(900, 900, 900, 900))
    assert c.get("/insights").json()["kpis"]["late_deliveries"]["value"] is None
    refs = []
    for _ in range(4):
        code = locked_pool(c, ids)["code"]
        refs.append(c.post(f"/pools/{code}/checkout", json={"student_id": ids[0], "confirm": True}).json()["order"]["order_ref"])
    clock.t += timedelta(minutes=4.1)
    k = c.get("/insights").json()["kpis"]["late_deliveries"]
    expect = sum(arrival_minutes(r, spread) > 30 for r in refs) / 4
    assert k["orders"] == 4 and k["value"] == expect and k["label"] == "Simulated deliveries"
    assert k["target"] == "< 5%" and "seeded draw of 18–40 min" in k["source"]

