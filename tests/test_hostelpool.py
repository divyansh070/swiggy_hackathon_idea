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
    assert p["delivery_fee_by_pool_size"] == {"1": 39, "2": 15, "3": 0}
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
