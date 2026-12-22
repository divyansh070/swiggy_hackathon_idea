"""Order gateway. The app uses SimulatedGateway only. SwiggyGateway is real code kept locked.

Locks on real ordering (all must be opened, and the fourth can't be from config):
  1. src/swiggy_client.ALLOWED_TOOLS blocks every order/payment tool before the network.
  2. SwiggyGateway refuses to build unless ORDERING_ENABLED=true, and it talks through its own client class.
  3. tests/test_hostelpool.py fails if src/api.py imports or instantiates SwiggyGateway/SwiggyOrderingClient.
  4. SwiggyOrderingClient has no transport in this prototype: even when enabled, call() raises.
Claude Code's .claude/settings.json denies the same tools, so they never run from the CLI either.

SwiggyGateway follows Swiggy's flow get_payment_options -> place_food_order -> check_payment_status ->
confirm_order. Parameter names come from the tools/list snapshot in docs/TOOLS.md (the public manifest repo
https://github.com/Swiggy/swiggy-mcp-server-manifest documents no schemas). place_food_order is hidden from
tools/list by our deny list, so its arguments (addressId, paymentMethod) and response fields (orderId, paasId)
are UNVERIFIED assumptions. Rules: explicit user confirmation, never a blind retry, read status before any
retry, one idempotency key per pool.
"""
import os
import random
import secrets
from datetime import datetime, timedelta

ORDER_TOOLS = frozenset({"get_payment_options", "place_food_order", "check_payment_status", "confirm_order"})
TRACK_STEPS = [("PLACED", "Placed", 0), ("PREPARING", "Preparing", 2), ("PICKED_UP", "Picked up", 15),
               ("AT_GATE", "At {gate}", 25)]  # typical minutes after checkout; scaled to the drawn arrival


def arrival_minutes(order_ref: str, spread: dict) -> float:
    """SIMULATED gate arrival for one order: a triangular draw (deliveries run long more often than short),
    seeded by the order ref so an order always keeps the same arrival."""
    rng = random.Random(f"{spread['seed']}:{order_ref}")
    return round(rng.triangular(spread["min_minutes"], spread["max_minutes"], spread["mode_minutes"]), 1)


class OrderingDisabled(PermissionError):
    pass


class NeedsConfirmation(PermissionError):
    pass


class OrderStatusUnknown(RuntimeError):
    """We can't tell whether Swiggy placed the order. Never re-place: check the Swiggy app."""


class SimulatedGateway:
    """What the app uses: records nothing on Swiggy, returns a simulated order reference."""

    async def place(self, pool: dict, *, confirmed: bool, idempotency_key: str) -> dict:
        if not confirmed:
            raise NeedsConfirmation("the anchor must confirm checkout")
        return {"order_ref": f"SIM-{pool['code']}-{secrets.token_hex(2).upper()}", "status": "SIMULATED",
                "idempotency_key": idempotency_key, "order_placed": False}


class SwiggyOrderingClient:
    """The only class allowed to name order tools. Separate from SwiggyFood (whose allowlist blocks them)."""

    def __init__(self):
        if os.environ.get("ORDERING_ENABLED") != "true":
            raise OrderingDisabled("ORDERING_ENABLED is not 'true'")

    async def call(self, name: str, **arguments):
        if name not in ORDER_TOOLS:
            raise PermissionError(f"{name!r} is not an ordering tool")
        raise OrderingDisabled("no transport in this prototype: real orders are never placed")


class SwiggyGateway:
    """Real Swiggy ordering flow against an injected client (tests use a fake state machine)."""

    def __init__(self, client, address_id: str, payment_method: str = "Cash"):
        if os.environ.get("ORDERING_ENABLED") != "true":
            raise OrderingDisabled("ORDERING_ENABLED is not 'true'")
        if not hasattr(client, "call"):
            raise TypeError("client needs async call(tool, **args)")
        self.client, self.address_id, self.method = client, address_id, payment_method
        self.done = {}  # idempotency_key -> result; a real deployment persists this

    async def _status(self, order_id, paas_id):
        return await self.client.call("check_payment_status", paasId=paas_id, orderId=order_id,
                                      addressId=self.address_id)

    async def place(self, pool: dict, *, confirmed: bool, idempotency_key: str) -> dict:
        if not confirmed:
            raise NeedsConfirmation("explicit user confirmation is required before ordering")
        if idempotency_key in self.done:
            return self.done[idempotency_key]
        await self.client.call("get_payment_options", addressId=self.address_id)
        try:
            placed = await self.client.call("place_food_order", addressId=self.address_id,
                                            paymentMethod=self.method)  # UNVERIFIED argument names
        except TimeoutError:
            # Never re-place: the order may exist. Without an id we can't check it, so stop here.
            raise OrderStatusUnknown("place_food_order timed out; check the Swiggy app before trying again")
        order_id, paas_id = placed["orderId"], placed.get("paasId")
        status = (await self._status(order_id, paas_id)).get("status")
        if status in ("FAILED", "PAYMENT_FAILED"):
            result = {"order_ref": order_id, "status": "PAYMENT_FAILED", "idempotency_key": idempotency_key}
            self.done[idempotency_key] = result
            return result
        if status not in ("SUCCESS", "PLACED"):
            raise OrderStatusUnknown(f"payment status {status!r}; not confirming or retrying")
        confirmed_order = await self.client.call("confirm_order", orderId=order_id, addressId=self.address_id,
                                                 paasId=paas_id)
        result = {"order_ref": order_id, "status": confirmed_order.get("status", "PLACED"),
                  "idempotency_key": idempotency_key}
        self.done[idempotency_key] = result
        return result


def tracking(order_ref: str, gate: str, placed_at: datetime, now: datetime, speed: float = 1.0,
             promised_minutes: float = 30, spread: dict | None = None) -> dict:
    """A SIMULATED tracking timeline, shaped like track_food_order's (status + ETA + steps). The gate arrival is
    drawn per order from `spread` (fixed 25 min without one); steps scale with it. `late`: arrival after the
    promised time (for the late-deliveries guardrail). Times are divided by DEMO_SPEED."""
    arrive = arrival_minutes(order_ref, spread) if spread else TRACK_STEPS[-1][2]
    scale = arrive / TRACK_STEPS[-1][2]
    steps, current = [], None
    for code, label, minutes in TRACK_STEPS:
        at = placed_at + timedelta(minutes=minutes * scale / speed)
        done = now >= at
        steps.append({"status": code, "label": label.format(gate=gate or "your gate"),
                      "at": at.isoformat(timespec="seconds"), "done": done})
        if done:
            current = code
    at_gate = placed_at + timedelta(minutes=arrive / speed)
    promised = placed_at + timedelta(minutes=promised_minutes / speed)
    eta = max(0, round((at_gate - now).total_seconds() / 60, 1))
    return {"orderId": order_ref, "status": current, "etaMinutes": eta, "steps": steps, "simulated": True,
            "arrivalMinutes": arrive, "promisedMinutes": promised_minutes,
            "promisedBy": promised.isoformat(timespec="seconds"), "late": arrive > promised_minutes}
