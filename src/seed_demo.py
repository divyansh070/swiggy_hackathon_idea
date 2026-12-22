"""Reset the demo: wipe the ledger DB and add four hostelmates with simulated Pocket top-ups, no pools or orders.

python -m src.seed_demo
Only data/hostelpool.db is touched. data/cart_samples.jsonl (real Swiggy bills, used by
Insights) and data/tax_model.json are kept.
"""
import argparse
from pathlib import Path

from .ledger import DB_PATH, Ledger

GATE = "Rajendra Bhawan Gate"
# Jay's ₹120 can't cover a pool meal: the demo shows the Pocket-shortfall path
DEMO_STUDENTS = [("Div", 600), ("Arpit", 600), ("Dhruv", 400), ("Jay", 120)]


def seed(db_path: Path = DB_PATH) -> list:
    db_path = Path(db_path)
    for p in (db_path, db_path.with_name(db_path.name + "-journal")):
        p.unlink(missing_ok=True)
    ledger = Ledger(db_path)
    for name, amount in DEMO_STUDENTS:
        ledger.top_up(ledger.add_student(name, weekly_amount=amount, gate=GATE)["id"], amount)  # a real (simulated) top-up row
    return ledger.balances()


def main(argv=None, db_path: Path = DB_PATH, out=print):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.parse_args(argv)
    balances = seed(db_path)
    out(f"Reset {db_path}")
    for b in balances:
        out(f"  {b['name']:<6} ₹{b['balance']:g}")
    out(f"  total  ₹{sum(b['balance'] for b in balances):g} · gate {GATE} · no pools, no orders")
    return balances


if __name__ == "__main__":
    main()
