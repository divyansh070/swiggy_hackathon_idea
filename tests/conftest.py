"""Guard: no test may write to the real data files (live Swiggy bills, fee model, policy)."""
import hashlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GUARDED = [ROOT / "data" / "cart_samples.jsonl", ROOT / "data" / "tax_model.json", ROOT / "config" / "hostelpool.json"]


def _digest():
    return {p: hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None for p in GUARDED}


@pytest.fixture(autouse=True, scope="session")
def real_data_untouched():
    before = _digest()
    yield
    changed = [str(p) for p, d in _digest().items() if d != before[p]]
    assert not changed, f"tests modified real data files: {changed}"
