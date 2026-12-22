"""HostelPool API: Meal Pocket + Anchor Pools + Pool Captain AI on Swiggy MCP. Never orders, never pays.

uvicorn src.api:create_app --factory --workers 1
Web app at /, JSON API alongside it. Errors are {"detail": {"code": ..., "message": ...}}.
"""
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import anyio
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import captain, metrics
from .accuracy import check as accuracy_check
from .policy import address_index, load_policy, meals_left, typical_meal_cost
from .budget_engine import fee_breakdown, load_tax_model
from .ledger import (MAX_TOP_UP, DuplicateName, InsufficientBalance, Ledger, LedgerError, NotFound,
                     PlanExpired)
from .planner import (SAMPLES_PATH, CartNotEmpty, NoFit, address_for, diff_bill, load_samples, plan,
                      price_cart, record_sample)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def fail(status: int, code: str, message: str, **extra):
    """Errors carry a stable code so the UI can pick a friendly message."""
    raise HTTPException(status, {"code": code, "message": message, **extra})


class StudentIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    weekly_amount: float = Field(default=0, ge=0, le=MAX_TOP_UP)
    gate: str | None = Field(default=None, max_length=80)


class PocketIn(BaseModel):
    weekly_amount: float | None = Field(default=None, ge=0, le=MAX_TOP_UP)
    gate: str | None = Field(default=None, max_length=80)


class TopUpIn(BaseModel):
    student_id: int
    amount: float = Field(gt=0, le=MAX_TOP_UP)
    method: Literal["upi"] = "upi"  # simulated UPI sheet; no money moves


class CaptainMember(BaseModel):
    id: int
    cap: float | None = Field(default=None, gt=0, le=2000)


class CaptainIn(BaseModel):
    members: list[CaptainMember] = Field(min_length=1, max_length=10)
    text: str = Field(min_length=1, max_length=120)
    same_dish: bool = False


class PlanIn(BaseModel):
    members: list[int] = Field(min_length=1, max_length=20)
    query: str = Field(min_length=1, max_length=80)
    budget: float | None = Field(default=None, gt=0)
    veg: bool = False
    sort: Literal["value", "cheapest"] = "value"
    address_index: int = Field(default=0, ge=0)


@asynccontextmanager
async def _swiggy():
    from .swiggy_client import SwiggyFood  # network stack only when actually planning
    async with SwiggyFood() as sw:
        yield sw


def create_app(ledger: Ledger | None = None, client_factory=_swiggy,
               samples_path: Path = SAMPLES_PATH, fee_model=load_tax_model, policy=load_policy) -> FastAPI:
    """client_factory: () -> async context manager yielding a client with `async call()`.
    fee_model / policy: () -> dict, read per request so edits apply without a restart."""
    app = FastAPI(title="HostelPool", description="Prototype on Swiggy MCP. No orders, no payments.")
    ledger = ledger or Ledger()
    # One Swiggy account = one cart: two plans at once would overwrite each other's cart.
    # ponytail: in-process lock, so run a single worker; move to a DB/redis lock for more.
    cart_lock = anyio.Lock()

    def ledger_call(fn, *args):
        try:
            return fn(*args)
        except NotFound as e:
            fail(404, "not_found", str(e))
        except DuplicateName as e:
            fail(409, "duplicate_name", str(e))
        except InsufficientBalance as e:
            fail(409, "shortfall", str(e), check_budget=e.check)
        except PlanExpired as e:
            fail(410, "plan_expired", str(e))
        except LedgerError as e:
            fail(400, "bad_request", str(e))

    def check_gate(gate):
        if gate is not None:
            try:
                address_index(policy(), gate)
            except ValueError as e:
                fail(400, "unknown_gate", str(e))

    def pocket_view(b: dict) -> dict:
        typical = typical_meal_cost(load_samples(samples_path), policy())
        return {**b, "meals_left": meals_left(b["balance"], typical), "typical_meal_cost": typical,
                "never_expires": {"text": "Never expires — stays normal Swiggy Money", "label": "Proposed"}}

    @app.get("/config")
    def get_config():
        """Proposed-policy numbers for the UI (every one is labelled Proposed there)."""
        p = policy()
        return {**{k: v for k, v in p.items() if k != "gates"}, "gates": sorted(p["gates"]),
                "typical_meal_cost": typical_meal_cost(load_samples(samples_path), p), "label": "Proposed"}

    @app.post("/students", status_code=201)
    def add_student(body: StudentIn):
        check_gate(body.gate)
        return ledger_call(ledger.add_student, body.name, body.weekly_amount, body.gate)

    @app.get("/pockets")
    def pockets():
        return [pocket_view(b) for b in ledger.balances()]

    @app.put("/pockets/{student_id}")
    def set_pocket(student_id: int, body: PocketIn):
        check_gate(body.gate)
        return pocket_view(ledger_call(ledger.set_pocket, student_id, body.weekly_amount, body.gate))

    @app.post("/topup")
    def top_up(body: TopUpIn):
        return {**pocket_view(ledger_call(ledger.top_up, body.student_id, body.amount)),
                "simulated": True, "method": "UPI · simulated"}

    @app.get("/balances")
    def balances():
        return ledger.balances()

    @app.get("/students/by-name")
    def student_by_name(name: str):
        return ledger_call(ledger.student_by_name, name)

    @app.post("/plan")
    async def make_plan(body: PlanIn):
        pooled = ledger_call(ledger.pooled_balance, body.members)
        budget = body.budget if body.budget is not None else pooled
        if budget <= 0:
            fail(400, "no_balance", "members have no balance: top up first, or pass a budget")
        async with cart_lock:
            try:
                async with client_factory() as client:
                    result = await plan(client, body.query, len(body.members), budget, body.veg,
                                        body.sort, body.address_index, samples_path=samples_path)
            except NoFit as e:
                fail(422, "no_fit", str(e))
            except CartNotEmpty as e:
                fail(409, "cart_not_empty", str(e))
            except ValueError as e:
                fail(400, "bad_request", str(e))
        saved = ledger_call(ledger.save_plan, body.members, body.query, result)
        check = saved["check_budget"]
        model, n, rid = fee_model(), len(body.members), result["restaurant"]["id"]
        names = {s["id"]: s["name"] for s in ledger.balances()}
        return {
            "plan_id": saved["plan_id"],
            "budget": budget,
            "budget_source": "request" if body.budget is not None else "pooled balances",
            "restaurant": result["restaurant"],
            "items": result["items"],
            "bill": result["bill"],
            "fees_per_person": result["fees_per_person"],
            "estimate": result["estimate"],
            "split": check["shares"],  # by student id; leftover paise to the first member
            "check_budget": check,
            "members": [
                {"id": m, "name": names[m], "share": check["shares"][m], "balance": check["balances"][m],
                 "balance_after": round(check["balances"][m] - check["shares"][m], 2),
                 "shortfall": check["shortfall"][m]}
                for m in body.members],
            "fee_breakdown": fee_breakdown(result["bill"], model, rid, sum(i["quantity"] for i in result["items"])),
            "saving_per_person": round(metrics.pooling_saving(result["bill"], n, rid, model) / n, 2)
            if n > 1 else 0.0,
            "expires_at": saved["expires_at"],
            "order_placed": False,
        }

    async def live_price(address_index, restaurant, cart_items, coupons=False):
        """Rebuild a cart on Swiggy and read the real bill (flushed after). Maps cart errors."""
        async with cart_lock:
            try:
                async with client_factory() as client:
                    addr = await address_for(client, address_index)
                    return await price_cart(client, addr["id"], restaurant["id"], restaurant["name"], cart_items,
                                            coupons=coupons)
            except CartNotEmpty as e:
                fail(409, "cart_not_empty", str(e))

    @app.post("/captain")
    async def ask_captain(body: CaptainIn):
        """Pool Captain: each friend's own dish from ONE restaurant, within their cap, priced live
        (real bill + best live coupon), cart flushed. Saved as a plan with per-dish shares."""
        ids = [m.id for m in body.members]
        pockets = {b["id"]: b for b in ledger.balances()}
        missing = [i for i in ids if i not in pockets]
        if missing:
            fail(404, "not_found", f"unknown student ids: {missing}")
        if len(set(ids)) != len(ids):
            fail(400, "bad_request", "members must be unique")
        anchor_gate = pockets[ids[0]]["gate"]
        try:
            idx = address_index(policy(), anchor_gate)
        except ValueError as e:
            fail(400, "unknown_gate", str(e))
        members = [{"id": m.id, "name": pockets[m.id]["name"], "cap": m.cap} for m in body.members]
        model = fee_model()
        async with cart_lock:
            try:
                async with client_factory() as client:
                    res = await captain.plan_pool(client, body.text, members, idx, model, body.same_dish,
                                                  open_pools=open_pools())
            except captain.NoRestaurantFits as e:
                fail(422, "no_restaurant_fits", str(e))
            except CartNotEmpty as e:
                fail(409, "cart_not_empty", str(e))
        live = res["live"]
        opt, bill, n = live["option"], live["bill"], len(members)
        rid = opt["restaurant"]["id"]
        record_sample(live["bill_before"], n, rid, samples_path, item_count=n)
        share_p = captain.shares(opt["picks"], bill, live["lines"])
        unit = {l["menu_item_id"]: l["final_price"] / l["quantity"] for l in live["lines"]}
        rows = []
        for pick, sp in zip(opt["picks"], share_p):
            price = unit[pick["menu_item_id"]]
            solo = captain.solo_cost(price, bill, model, rid)
            bal = pockets[pick["member_id"]]["balance"]
            rows.append({**pick, "price": price, "share": sp / 100, "solo_estimate": round(solo, 2),
                         "saving_vs_solo": round(solo - sp / 100, 2), "balance": bal,
                         "balance_after": round(bal - sp / 100, 2), "short": max(0, round(sp / 100 - bal, 2))})
        items = [{**i, "name": next(p["dish"] for p in opt["picks"] if p["menu_item_id"] == i["menu_item_id"])}
                 for i in captain.cart_items(opt["picks"])]
        checks = accuracy_check({i["menu_item_id"]: i["quantity"] for i in items},
                                {p["menu_item_id"]: p["price"] for p in opt["picks"]}, live["lines"], bill,
                                [r["share"] for r in rows], model, rid, live["cart_empty_after_flush"])
        result = {"restaurant": {"id": rid, "name": opt["restaurant"]["name"]}, "items": items, "bill": bill,
                  "fees_per_person": round((bill["to_pay"] - bill["item_total"]) / n, 2),
                  "address": {"index": idx}, "coupon": live["coupon"], "picks": opt["picks"]}
        saved = ledger_call(ledger.save_plan, ids, body.text, result, dict(zip(ids, share_p)))
        return {
            "plan_id": saved["plan_id"], "expires_at": saved["expires_at"],
            "request": res["request"], "restaurant": result["restaurant"], "rating": opt["restaurant"]["rating"],
            "join_pool": opt["join_pool"],
            "members": rows,
            "bill": bill, "bill_before_coupon": live["bill_before"], "bill_source": "Live from Swiggy",
            "coupon": live["coupon"],
            "coupon_line": (f"{live['coupon']['code']}: −₹{live['coupon']['discount']:g} (live)" if live["coupon"]
                            else "No live coupon applies"),
            "estimate": {"to_pay": opt["est_to_pay"], "error": round(opt["est_to_pay"] - bill["to_pay"], 2)},
            "alternatives": [{"restaurant": o["restaurant"], "est_to_pay": o["est_to_pay"], "join_pool": o["join_pool"],
                              "dishes": [p["dish"] for p in o["picks"]]} for o in res["options"][1:4]],
            "accuracy": checks,
            "cart_empty_after_flush": live["cart_empty_after_flush"],
            "order_placed": False,
        }

    def open_pools():
        return {}  # H3 fills this from the pools table

    @app.post("/confirm/{plan_id}")
    async def confirm(plan_id: int):
        """Re-verify the price with Swiggy before debiting: a changed bill or a sold-out item is a
        409 price_changed and nothing is debited (plan again to see the new price)."""
        state = ledger_call(ledger.plan_state, plan_id)
        if state["ready"]:
            r = state["result"]
            items = [{"menu_item_id": i["menu_item_id"], "quantity": i["quantity"]} for i in r["items"]]
            fresh = await live_price(r["address"]["index"], r["restaurant"], items, coupons=bool(r.get("coupon")))
            diff = diff_bill(r["bill"], fresh["bill"], {i["menu_item_id"]: i["quantity"] for i in items},
                             fresh["lines"])
            if diff["changed"]:
                fail(409, "price_changed", "Swiggy's price or stock changed since this plan", diff=diff)
        return ledger_call(ledger.confirm, plan_id)

    @app.get("/orders")
    def orders():
        return ledger.orders()

    @app.get("/metrics")
    def get_metrics():
        return metrics.compute(ledger, fee_model(), load_samples(samples_path))

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app

