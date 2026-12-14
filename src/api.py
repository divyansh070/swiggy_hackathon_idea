"""Meal Credit API. Budget envelopes + group carts on Swiggy MCP. Never orders, never pays.

uvicorn src.api:create_app --factory --workers 1
"""
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import anyio
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import metrics
from .budget_engine import load_tax_model
from .ledger import MAX_TOP_UP, InsufficientBalance, Ledger, LedgerError, NotFound
from .planner import SAMPLES_PATH, CartNotEmpty, NoFit, plan


class StudentIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    weekly_budget: float = Field(default=0, ge=0)


class TopUpIn(BaseModel):
    student_id: int
    amount: float = Field(gt=0, le=MAX_TOP_UP)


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
               samples_path: Path = SAMPLES_PATH, fee_model=load_tax_model) -> FastAPI:
    """client_factory: () -> async context manager yielding a client with `async call()`.
    fee_model: () -> fee model dict (read per request, so a refit applies without restart)."""
    app = FastAPI(title="Meal Credit", description="Simulated budget envelopes. No orders, no payments.")
    ledger = ledger or Ledger()
    # One Swiggy account = one cart: two plans at once would overwrite each other's cart.
    # ponytail: in-process lock, so run a single worker; move to a DB/redis lock for more.
    cart_lock = anyio.Lock()

    def ledger_call(fn, *args):
        try:
            return fn(*args)
        except NotFound as e:
            raise HTTPException(404, str(e))
        except InsufficientBalance as e:
            raise HTTPException(409, {"error": str(e), "check_budget": e.check})
        except LedgerError as e:
            raise HTTPException(400, str(e))

    @app.post("/students", status_code=201)
    def add_student(body: StudentIn):
        return ledger_call(ledger.add_student, body.name, body.weekly_budget)

    @app.post("/topup")
    def top_up(body: TopUpIn):
        return {**ledger_call(ledger.top_up, body.student_id, body.amount), "simulated": True}

    @app.get("/balances")
    def balances():
        return ledger.balances()

    @app.post("/plan")
    async def make_plan(body: PlanIn):
        pooled = ledger_call(ledger.pooled_balance, body.members)
        budget = body.budget if body.budget is not None else pooled
        if budget <= 0:
            raise HTTPException(400, "members have no balance: top up first, or pass a budget")
        async with cart_lock:
            try:
                async with client_factory() as client:
                    result = await plan(client, body.query, len(body.members), budget, body.veg,
                                        body.sort, body.address_index, samples_path=samples_path)
            except NoFit as e:
                raise HTTPException(422, str(e))
            except CartNotEmpty as e:
                raise HTTPException(409, str(e))
            except ValueError as e:
                raise HTTPException(400, str(e))
        saved = ledger_call(ledger.save_plan, body.members, body.query, result)
        check = saved["check_budget"]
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
            "order_placed": False,
        }

    @app.post("/confirm/{plan_id}")
    def confirm(plan_id: int):
        return ledger_call(ledger.confirm, plan_id)

    @app.get("/orders")
    def orders():
        return ledger.orders()

    @app.get("/metrics")
    def get_metrics():
        return metrics.compute(ledger, fee_model())

    return app

