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
