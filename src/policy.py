"""HostelPool proposed-policy numbers (config/hostelpool.json). Every number here is a
PROPOSAL for Swiggy, never a real Swiggy charge: the UI labels them "Proposed"."""
import json
import math
import statistics
from pathlib import Path

POLICY_PATH = Path(__file__).resolve().parent.parent / "config" / "hostelpool.json"


def load_policy(path: Path = POLICY_PATH) -> dict:
    return json.loads(Path(path).read_text())


def typical_meal_cost(samples: list, policy: dict) -> float:
    """Median real to_pay per person from Swiggy bills (cart_samples); config fallback."""
    per_person = sorted(r["to_pay"] / r["people"] for r in samples if r.get("people"))
    if not per_person:
        return float(policy["typical_meal_price"])
    return round(statistics.median(per_person), 2)


def meals_left(balance: float, typical: float) -> int:
    return math.floor(balance / typical) if typical > 0 else 0


def address_index(policy: dict, gate: str | None) -> int:
    """A gate label -> the saved Swiggy address index it delivers to (we never store address text)."""
    gates = policy["gates"]
    if gate is None:
        return next(iter(gates.values()))
    if gate not in gates:
        raise ValueError(f"unknown gate {gate!r}; known: {sorted(gates)}")
    return gates[gate]
