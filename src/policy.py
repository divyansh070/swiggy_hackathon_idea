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


def delivery_fee(policy: dict, pool_size: int, meal_prices: list, standard: float | None = None) -> dict:
    """PROPOSED delivery fee per order for this pool size (deck: standard alone, ₹15 for two, free from three),
    only if every meal is within per_meal_cap_for_free_delivery; otherwise standard. "standard" is Swiggy's real
    delivery charge read from the bill (None until a bill is read). Display only: shares use Swiggy's real bill."""
    ladder = {int(k): (standard if v == "standard" else v) for k, v in policy["delivery_fee_by_pool_size"].items()}
    if standard is not None:  # pooling never costs more than ordering alone (e.g. a kitchen with free delivery)
        ladder = {k: min(v, standard) for k, v in ladder.items()}
    cap = policy["per_meal_cap_for_free_delivery"]
    top = max(ladder)
    step = min(max(pool_size, 1), top)
    eligible = all(p <= cap for p in meal_prices)
    fee = ladder[step] if eligible else ladder[1]

    def say(v):
        return "standard" if v is None else ("free" if v == 0 else f"₹{v:g}")
    if not eligible:
        label = f"Delivery {say(fee)}: a meal is over ₹{cap}"
    elif step == top:
        label = f"Delivery {say(fee)}"
    else:
        nxt = next(k for k in sorted(ladder) if k > step)
        label = f"Delivery {say(fee)} now, {say(ladder[nxt])} at {nxt}"
    return {"ladder": [{"size": k, "fee": v, "text": say(v), "plus": k == top, "current": k == step and eligible}
                       for k, v in sorted(ladder.items())],
            "fee": fee, "per": "order", "eligible": eligible, "meal_cap": cap, "text": label, "label": "Proposed"}


def starter_credit(policy: dict, joiners: int) -> float:
    """PROPOSED ₹ credit for the anchor when the pool locks with enough joiners (anchor not counted)."""
    return float(policy["anchor_starter_credit"]) if joiners >= policy["starter_credit_min_joiners"] else 0.0


def slot_for(policy: dict, hhmm: str) -> str:
    """The slot this local time falls in, else the next one to open."""
    def mins(t):
        h, m = map(int, t.split(":"))
        return h * 60 + m
    now, slots = mins(hhmm), policy["slots"]
    for name, (start, end) in slots.items():
        s, e = mins(start), mins(end)
        if (s <= now < e) if s < e else (now >= s or now < e):  # late_night wraps midnight
            return name
    return min(slots, key=lambda n: (mins(slots[n][0]) - now) % 1440)


def next_slot(policy: dict, slot: str) -> str:
    names = list(policy["slots"])
    return names[(names.index(slot) + 1) % len(names)]
