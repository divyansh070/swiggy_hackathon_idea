"""HostelPool proposed-policy numbers (config/hostelpool.json). Every number here is a
PROPOSAL for Swiggy, never a real Swiggy charge: the UI labels them "Proposed"."""
import json
from pathlib import Path

POLICY_PATH = Path(__file__).resolve().parent.parent / "config" / "hostelpool.json"


def load_policy(path: Path = POLICY_PATH) -> dict:
    return json.loads(Path(path).read_text())
