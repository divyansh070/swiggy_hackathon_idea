"""HostelPool API: Meal Pocket + Anchor Pools + Pool Captain AI on Swiggy MCP. Never orders, never pays.

uvicorn src.api:create_app --factory --workers 1
Web app at /, JSON API alongside it. Errors are {"detail": {"code": ..., "message": ...}}.
"""
import json
import math
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import anyio
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import captain, metrics
from .accuracy import check as accuracy_check
from .policy import (address_index, delivery_fee, load_policy, meals_left, next_slot, slot_for, starter_credit,
                     typical_meal_cost)
from .gateway import NeedsConfirmation, SimulatedGateway, tracking
from .pools import OverCap, PocketShort, PocketsShort, PoolBook, PoolClosed, PoolError, seconds_left
from .budget_engine import fee_breakdown, load_tax_model
from .ledger import (MAX_TOP_UP, DuplicateName, InsufficientBalance, Ledger, LedgerError, NotFound,
                     PlanExpired)
from .planner import (SAMPLES_PATH, CartNotEmpty, NoFit, address_for, diff_bill, load_samples, plan,
                      price_cart, record_sample)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
IST = ZoneInfo("Asia/Kolkata")
MENU_PAGES = 3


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


class PoolIn(BaseModel):
    plan_id: int | None = None                       # from a Captain result: anchor = its first member
    anchor_id: int | None = None                     # or: anchor + restaurant + dish
    restaurant_id: str | None = Field(default=None, max_length=40)
    menu_item_id: str | None = Field(default=None, max_length=40)
    cap: float | None = Field(default=None, gt=0, le=2000)


class JoinIn(BaseModel):
    student_id: int
    menu_item_id: str = Field(min_length=1, max_length=40)
    cap: float | None = Field(default=None, gt=0, le=2000)


class ActorIn(BaseModel):
    student_id: int


class ResolveIn(BaseModel):
    student_id: int
    choice: Literal["pay_split_fee", "roll", "cancel"]


class CheckoutIn(BaseModel):
    student_id: int
    method: Literal["pocket", "upi", "cod"] = "pocket"
    confirm: bool = False  # the anchor's explicit "yes, check out"


class LockIn(BaseModel):
    student_id: int
    accept_changes: bool = False  # anchor re-confirms after seeing a price diff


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
               samples_path: Path = SAMPLES_PATH, fee_model=load_tax_model, policy=load_policy,
               demo_mode: bool | None = None, demo_speed: float | None = None) -> FastAPI:
    """client_factory: () -> async context manager yielding a client with `async call()`.
    fee_model / policy: () -> dict, read per request so edits apply without a restart.
    demo_mode / demo_speed default to env DEMO_MODE=1 / DEMO_SPEED (10 -> a 15-min pool runs 90 s)."""
    demo_mode = os.environ.get("DEMO_MODE") == "1" if demo_mode is None else demo_mode
    demo_speed = float(os.environ.get("DEMO_SPEED", "1")) if demo_speed is None else demo_speed
    if demo_speed <= 0:
        raise ValueError("DEMO_SPEED must be > 0")
    app = FastAPI(title="HostelPool", description="Prototype on Swiggy MCP. No orders, no payments.")
    ledger = ledger or Ledger()
    book = PoolBook(ledger)
    gateway = SimulatedGateway()  # the only gateway the app ever builds (see src/gateway.py locks)
    menus = {}  # pool code -> (expires_at, dishes): one menu read per pool lifetime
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
        except PocketShort as e:
            fail(409, "pocket_short", str(e), need=e.need, have=e.have)
        except PocketsShort as e:
            fail(409, "pockets_short", str(e), short=e.short)
        except OverCap as e:
            fail(422, "over_cap", str(e))
        except PoolClosed as e:
            fail(409, "pool_closed", str(e))
        except PoolError as e:
            fail(400, "pool_error", str(e))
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
            "join_pool": nearby(opt["join_pool"]),
            "members": rows,
            "bill": bill, "bill_before_coupon": live["bill_before"], "bill_source": "Live from Swiggy",
            "coupon": live["coupon"],
            "coupon_line": (f"{live['coupon']['code']}: −₹{live['coupon']['discount']:g} (live)" if live["coupon"]
                            else "No live coupon applies"),
            "estimate": {"to_pay": opt["est_to_pay"], "error": round(opt["est_to_pay"] - bill["to_pay"], 2)},
            "alternatives": [{"restaurant": o["restaurant"], "est_to_pay": o["est_to_pay"], "join_pool": nearby(o["join_pool"]),
                              "dishes": [p["dish"] for p in o["picks"]]} for o in res["options"][1:4]],
            "accuracy": checks,
            "cart_empty_after_flush": live["cart_empty_after_flush"],
            "order_placed": False,
        }

    def track(pool: dict, now):
        o = pool["order"]
        pol = policy()
        return tracking(o["order_ref"], pool["gate"], datetime.fromisoformat(o["ts"]), now, demo_speed,
                        pol["promised_delivery_minutes"], pol["simulated_delivery"])

    def late_deliveries():
        """Guardrail KPI from SIMULATED tracking: of the orders that reached the gate, how many after the promise."""
        now = ledger.now()
        done = [t for t in (track(ledger_call(book.get, p["code"]), now) for p in book.rows()
                            if p["status"] == "CHECKED_OUT") if t["status"] == "AT_GATE"]
        late = sum(t["late"] for t in done)
        sd = policy()["simulated_delivery"]
        return {"value": round(late / len(done), 4) if done else None, "target": "< 5%", "orders": len(done),
                "label": "Simulated deliveries",
                "source": "Simulated deliveries: each order's gate arrival is a seeded draw of "
                          f"{sd['min_minutes']}–{sd['max_minutes']} min (most often {sd['mode_minutes']}), "
                          f"late if after the promised {policy()['promised_delivery_minutes']} min"}

    def open_pools():
        return book.open_by_restaurant()

    def nearby(info: dict | None) -> dict | None:
        """Slide 3 copy: "Open pool nearby: 2 in, 12 min left"."""
        if not info:
            return None
        left = max(0, (datetime.fromisoformat(info["closes_at"]) - ledger.now()).total_seconds())
        mins = max(1, math.ceil(left / 60))
        return {**info, "minutes_left": mins, "text": f"Open pool nearby: {info['members']} in, {mins} min left"}

    @app.get("/pools")
    def list_open_pools():
        """Open pools still taking joins, for the Captain screen."""
        return [nearby(i) for i in open_pools().values()]

    # --- Anchor Pools -------------------------------------------------------------------------

    def window():
        return timedelta(minutes=policy()["pool_window_minutes"]) / demo_speed

    def need_for(prices: list, rid, who: int) -> float:
        """Estimated share of member `who` (index) if the pool had these dishes."""
        return captain.estimate(prices, fee_model(), rid)["shares"][who]

    async def menu_for(pool: dict, fresh: bool = False) -> list:
        hit = menus.get(pool["code"])
        if hit and hit[0] > ledger.now() and not fresh:
            return hit[1]
        dishes = []
        async with client_factory() as client:
            addr = await address_for(client, pool["address_index"])
            for page in range(1, MENU_PAGES + 1):
                m = await client.call("get_restaurant_menu", restaurantId=pool["restaurant"]["id"],
                                      addressId=addr["id"], page=page, pageSize=8)
                for cat in m.get("categories", []):
                    for group in [cat, *cat.get("subcategories", [])]:
                        dishes += [{"menu_item_id": str(d["id"]), "name": d["name"], "price": d["price"],
                                    "isVeg": d.get("isVeg"), "inStock": d.get("inStock", 1)}
                                   for d in group.get("items", [])]
                if not m.get("hasMore") and not (m.get("pagination") or {}).get("hasMore"):
                    break
        dishes = list({d["menu_item_id"]: d for d in dishes}.values())
        menus[pool["code"]] = (datetime.fromisoformat(pool["closes_at"]) + timedelta(minutes=30), dishes)
        return dishes

    def pool_view(pool: dict, request: Request | None = None) -> dict:
        pol, model = policy(), fee_model()
        rid, members = pool["restaurant"]["id"], pool["members"]
        prices = [m["price"] for m in members]
        locked = pool["status"] in ("LOCKED", "CHECKED_OUT", "KITCHEN_CANCELLED") and pool["live"]
        est = captain.estimate(prices, model, rid)
        now = ledger.now()
        left = seconds_left(pool, now)
        base = str(request.base_url).rstrip("/") if request else ""
        link = f"{base}/p/{pool['code']}"
        real = (pool["live"] or {}).get("bill")
        fee = delivery_fee(pol, len(members), prices, real["delivery_charge"] if real else None)
        text = (f"HostelPool at {pool['restaurant']['name']} → {pool['gate'] or 'our gate'}. "
                f"{len(members)} in. {fee['text']} (Proposed). "
                f"Add your dish before {datetime.fromisoformat(pool['closes_at']).astimezone(IST):%H:%M}: {link}")
        return {
            **pool,
            "members": [{**m, "est_share": est["shares"][i] if not locked else None} for i, m in enumerate(members)],
            "bill": real if locked else None, "bill_source": "Live from Swiggy" if locked else None,
            "estimate": None if locked else est,
            "coupon": (pool["live"] or {}).get("coupon") if locked else None,
            "fee_ladder": fee,
            "pickup_point": policy().get("gate_pickup_points", {}).get(pool["gate"]) or pool["gate"],
            "stock_check": {"at_open": bool((pool["live"] or {}).get("stock_checked_at_open")),
                            "sold_out_at_open": (pool["live"] or {}).get("sold_out_at_open", []),
                            "label": "Live from Swiggy"},
            "swiggy_delivery_charge": {"amount": real["delivery_charge"] if real else None,
                                       "label": "Live from Swiggy" if real else "read at lock"},
            "starter": {"amount": float(pol["anchor_starter_credit"]), "min_joiners": pol["starter_credit_min_joiners"],
                        "joiners": len(members) - 1, "credited": pool["starter_credit"], "label": "Proposed"},
            "seconds_left": left, "now": now.isoformat(timespec="seconds"),
            "joins_open": pool["status"] == "OPEN" and left > 0,
            "can_lock": pool["status"] == "OPEN" or (pool["status"] == "RESOLVED" and pool["resolution"] == "pay_split_fee"),
            "lock_due": pool["status"] == "OPEN" and left == 0,  # timer ended full: anchor locks now
            "share": {"url": link, "text": text, "whatsapp": "https://wa.me/?text=" + quote(text)},
            "demo_mode": demo_mode, "demo_speed": demo_speed,
            "tracking": track(pool, now) if pool["order"] and pool["status"] == "CHECKED_OUT" else None,
            "order_placed": False,
        }

    @app.post("/pools/{code}/checkout")
    async def checkout_pool(code: str, body: CheckoutIn, request: Request):
        """SIMULATED checkout through SimulatedGateway: debits Pockets (method pocket), issues gate PINs.
        No Swiggy order or payment tool is ever called."""
        pool = ledger_call(book.get, code)
        if pool["order"]:
            return {**pool_view(pool, request), "already_checked_out": True}
        try:
            order = await gateway.place(pool, confirmed=body.confirm, idempotency_key=f"pool-{pool['id']}")
        except NeedsConfirmation as e:
            fail(400, "needs_confirmation", str(e))
        done = ledger_call(book.checkout, code, body.student_id, body.method, order["order_ref"])
        return {**pool_view(done, request), "already_checked_out": done["already_checked_out"],
                "receipt": "SIMULATED — no order placed"}

    @app.post("/pools/{code}/collect")
    def collect_bag(code: str, body: ActorIn, request: Request):
        """The student collected their labelled bag at the gate (simulated pickup; the bag must be at the gate)."""
        pool = pool_view(ledger_call(book.get, code), request)
        if not pool["tracking"] or pool["tracking"]["status"] != "AT_GATE":
            fail(409, "not_at_gate", "the bag isn't at the gate yet")
        return pool_view(ledger_call(book.collect, code, body.student_id), request)

    @app.post("/pools/{code}/simulate-kitchen-cancel")
    def kitchen_cancel(code: str, request: Request):
        """DEMO_MODE only: the kitchen cancels after checkout; every Pocket is refunded instantly."""
        if not demo_mode:
            fail(404, "not_found", "demo helpers are off (set DEMO_MODE=1)")
        res = ledger_call(book.kitchen_cancel, code)
        return {**pool_view(res, request), "refunds": res["refunds"]}

    @app.post("/pools", status_code=201)
    async def create_pool(body: PoolIn, request: Request):
        pol = policy()
        slot = slot_for(pol, ledger.now().astimezone(IST).strftime("%H:%M"))
        if body.plan_id is not None:
            r = ledger_call(ledger.plan_state, body.plan_id)["result"]
            if "picks" not in r:
                fail(400, "bad_request", "that plan isn't a Captain result")
            anchor, *rest = r["picks"]
            pockets = {b["id"]: b for b in ledger.balances()}
            gate = pockets[anchor["member_id"]]["gate"]
            # Stock is checked before the pool opens (deck, slide 3), not only at lock
            probe = {"code": f"new-{r['restaurant']['id']}", "address_index": r["address"]["index"],
                     "restaurant": r["restaurant"], "closes_at": (ledger.now() + window()).isoformat()}
            stock = {d["menu_item_id"]: d["inStock"] for d in await menu_for(probe, fresh=True)}
            if not stock.get(str(anchor["menu_item_id"])):
                fail(409, "anchor_out_of_stock", f"{anchor['dish']} is out of stock at {r['restaurant']['name']} right now")
            sold_out = [p for p in rest if not stock.get(str(p["menu_item_id"]))]
            dish = {"menu_item_id": anchor["menu_item_id"], "name": anchor["dish"], "price": anchor["price"]}
            pool = ledger_call(lambda: book.create(
                anchor["member_id"], r["restaurant"], dish, gate=gate, address_index=r["address"]["index"], slot=slot,
                window=window(), cap=anchor.get("cap"), invites=[p for p in rest if p not in sold_out],
                live={"bill": r["bill"], "coupon": r.get("coupon"), "source": "captain",
                      "stock_checked_at_open": True, "sold_out_at_open": [p["dish"] for p in sold_out]},
                need=need_for([anchor["price"]], r["restaurant"]["id"], 0)))
            menus[pool["code"]] = menus.pop(probe["code"])
            return pool_view(pool, request)
        if body.anchor_id is None or not body.restaurant_id or not body.menu_item_id:
            fail(400, "bad_request", "give plan_id, or anchor_id + restaurant_id + menu_item_id")
        pockets = {b["id"]: b for b in ledger.balances()}
        if body.anchor_id not in pockets:
            fail(404, "not_found", f"unknown student id {body.anchor_id}")
        gate = pockets[body.anchor_id]["gate"]
        try:
            idx = address_index(pol, gate)
        except ValueError as e:
            fail(400, "unknown_gate", str(e))
        probe = {"code": f"new-{body.restaurant_id}", "address_index": idx, "restaurant": {"id": body.restaurant_id},
                 "closes_at": (ledger.now() + window()).isoformat()}
        dishes = await menu_for(probe, fresh=True)
        d = next((x for x in dishes if x["menu_item_id"] == body.menu_item_id and x["inStock"]), None)
        if d is None:
            fail(404, "dish_not_found", "that dish isn't on this restaurant's menu right now")
        async with client_factory() as client:
            addr = await address_for(client, idx)
            m = await client.call("get_restaurant_menu", restaurantId=body.restaurant_id, addressId=addr["id"], pageSize=1)
        if not m["restaurant"].get("isOpen"):
            fail(409, "restaurant_closed", "that restaurant is closed right now")
        pool = ledger_call(lambda: book.create(
            body.anchor_id, {"id": body.restaurant_id, "name": m["restaurant"].get("name", "Restaurant")}, d,
            gate=gate, address_index=idx, slot=slot, window=window(), cap=body.cap, live={"stock_checked_at_open": True},
            need=need_for([d["price"]], body.restaurant_id, 0)))
        menus[pool["code"]] = menus.pop(probe["code"])
        return pool_view(pool, request)

    @app.get("/pools/{code}")
    def get_pool(code: str, request: Request):
        return pool_view(ledger_call(book.get, code), request)

    @app.get("/pools/{code}/menu")
    async def pool_menu(code: str, cap: float | None = None, veg: bool = False):
        pool = ledger_call(book.get, code)
        dishes = await menu_for(pool)
        return [d for d in dishes if d["inStock"] and (cap is None or d["price"] <= cap) and (not veg or d["isVeg"])]

    async def do_join(code, sid, dish, cap, request):
        pool = ledger_call(book.get, code)
        prices = [m["price"] for m in pool["members"]] + [dish["price"]]
        need = need_for(prices, pool["restaurant"]["id"], len(prices) - 1)
        return pool_view(ledger_call(book.join, code, sid, dish, cap, need), request)

    @app.post("/pools/{code}/join")
    async def join_pool(code: str, body: JoinIn, request: Request):
        pool = ledger_call(book.get, code)
        dish = next((d for d in await menu_for(pool) if d["menu_item_id"] == body.menu_item_id), None)
        if dish is None or not dish["inStock"]:
            fail(404, "dish_not_found", "pick a dish that's on this restaurant's menu and in stock")
        return await do_join(code, body.student_id, dish, body.cap, request)

    @app.post("/pools/{code}/simulate-join")
    async def simulate_join(code: str, request: Request):
        """DEMO_MODE only: the next Captain invite (or another hostelmate) adds a dish."""
        if not demo_mode:
            fail(404, "not_found", "demo helpers are off (set DEMO_MODE=1)")
        pool = ledger_call(book.get, code)
        inside = {m["student_id"] for m in pool["members"]}
        for inv in pool["invites"]:
            if inv["member_id"] not in inside:
                dish = {"menu_item_id": inv["menu_item_id"], "name": inv["dish"], "price": inv["price"]}
                return await do_join(code, inv["member_id"], dish, inv.get("cap"), request)
        others = sorted((b for b in ledger.balances() if b["id"] not in inside), key=lambda b: -b["balance"])
        if not others:
            fail(409, "no_one_left", "every hostelmate is already in this pool")
        pol = policy()
        cap, (lo, hi) = pol["per_meal_cap_for_free_delivery"], pol["demo"]["join_price_range"]
        menu = await menu_for(pool)
        chosen = {str(m["menu_item_id"]) for m in pool["members"]}
        veg = all(d.get("isVeg") for d in menu if d["menu_item_id"] in chosen)
        # Like the deck's pool (rajma bowl ₹140, paneer roll ₹130, veg thali ₹150): a different dish from the
        # same kitchen, around ₹130–150, veg if the pool so far is veg
        options = sorted((d for d in menu if d["inStock"] and d["price"] <= cap and (d.get("isVeg") or not veg)),
                         key=lambda d: (not lo <= d["price"] <= hi, d["menu_item_id"] in chosen,
                                        abs(d["price"] - (lo + hi) / 2)))
        if not options:
            fail(409, "no_dish", "no dish within the free-delivery cap on this menu")
        return await do_join(code, others[0]["id"], options[0], None, request)

    @app.post("/pools/{code}/leave")
    def leave_pool(code: str, body: ActorIn, request: Request):
        return pool_view(ledger_call(book.leave, code, body.student_id), request)

    @app.post("/pools/{code}/cancel")
    def cancel_pool(code: str, body: ActorIn, request: Request):
        return pool_view(ledger_call(book.cancel, code, body.student_id), request)

    @app.post("/pools/{code}/resolve")
    def resolve_pool(code: str, body: ResolveIn, request: Request):
        pool = ledger_call(book.get, code)
        res = ledger_call(lambda: book.resolve(code, body.student_id, body.choice, window=window(),
                                               next_slot=next_slot(policy(), pool["slot"])))
        return pool_view(res, request)

    @app.post("/pools/{code}/lock")
    async def lock_pool(code: str, body: LockIn, request: Request):
        """LIVE re-verify: build the cart with every member's dish, read the real bill, try live coupons,
        flush. Sold-out dishes: those members are removed (nothing was charged). Changed prices: 409 with
        the diff until the anchor re-confirms (accept_changes). Then shares freeze and the pool locks."""
        pool = ledger_call(book.lockable, code, body.student_id)
        rid, name = pool["restaurant"]["id"], pool["restaurant"]["name"]
        removed = []
        async with cart_lock:
            try:
                async with client_factory() as client:
                    addr = await address_for(client, pool["address_index"])
                    for _ in range(2):  # a sold-out removal changes the cart: price it again once
                        members = pool["members"]
                        picks = [{"menu_item_id": m["menu_item_id"]} for m in members]
                        want = captain.cart_items(picks)
                        live = await price_cart(client, addr["id"], rid, name, want, coupons=True)
                        if not live["bill"]:
                            fail(502, "cart_failed", "Swiggy returned no cart; try again")
                        diff = diff_bill({}, live["bill"], {i["menu_item_id"]: i["quantity"] for i in want}, live["lines"])
                        oos = diff["out_of_stock"]
                        if not oos:
                            break
                        if any(m["anchor"] and m["menu_item_id"] in oos for m in members):
                            fail(409, "anchor_out_of_stock", "The anchor's dish sold out. Cancel, or start a new pool.")
                        removed += ledger_call(book.remove_out_of_stock, code, oos)
                        pool = ledger_call(book.get, code)
                    else:
                        fail(409, "stock_changed", "Dishes keep selling out; try locking again")
            except CartNotEmpty as e:
                fail(409, "cart_not_empty", str(e))
        unit = {l["menu_item_id"]: l["final_price"] / l["quantity"] for l in live["lines"]}
        changes = [{"name": m["name"], "dish": m["dish"], "was": m["price"], "now": unit[m["menu_item_id"]]}
                   for m in pool["members"] if abs(unit[m["menu_item_id"]] - m["price"]) > 0.001]
        refunded = [{"name": m["name"], "dish": m["dish"], "refund": "not charged (removed before checkout)"}
                    for m in removed]
        if changes and not body.accept_changes:
            fail(409, "needs_reconfirm", "Swiggy's prices changed since people joined. Anchor: confirm the new prices.",
                 changes=changes, removed=refunded, bill=live["bill"])
        if changes:
            ledger_call(book.update_prices, code, {m["menu_item_id"]: unit[m["menu_item_id"]] for m in pool["members"]})
            pool = ledger_call(book.get, code)
        members = pool["members"]
        share_p = captain.shares([{"menu_item_id": m["menu_item_id"]} for m in members], live["bill"], live["lines"])
        starter = starter_credit(policy(), len(members) - 1)
        record_sample(live["bill_before"], len(members), rid, samples_path, item_count=len(members))
        stored = {**live, "checked_at": ledger.now().isoformat(timespec="seconds"), "source": "lock"}
        locked = ledger_call(book.lock, code, stored, {m["student_id"]: sp for m, sp in zip(members, share_p)}, starter)
        return {**pool_view(locked, request), "removed": refunded, "price_changes": changes}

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

    @app.get("/insights")
    def insights():
        """Deck KPIs from app data, solo-vs-pool from REAL Swiggy bills, live coupon savings, and the
        unit-economics example (defaults from config reproduce the deck)."""
        pol, samples = policy(), load_samples(samples_path)
        seen = [json.loads(p["bill"]).get("coupon") for p in ledger.rows("plans")]
        seen += [json.loads(p["live"]).get("coupon") for p in book.rows() if p["live"]]
        coupons = [c for c in seen if c]
        return {
            "kpis": {**metrics.pool_kpis(book.rows(), book.member_rows(), ledger.rows("pocket_topups"),
                                         len(ledger.rows("students"))), "late_deliveries": late_deliveries()},
            "real_bills": metrics.real_bill_fees(samples),
            "worked_example": metrics.worked_example(samples),
            "coupons": {"live_carts_checked": len(seen), "applied": len(coupons),
                        "total_discount": round(sum(c["discount"] for c in coupons), 2),
                        "source": "Live from Swiggy (fetch_food_coupons / apply_food_coupon)"},
            "unit_economics": deck_model(pol),
        }

    def deck_model(pol, **override):
        ue = {k: v for k, v in pol["unit_economics"].items() if not k.startswith("_")}
        return metrics.unit_economics(**{**ue, **override}, fitted=pol["unit_economics"].get("_fitted", ()))

    @app.get("/unit-economics")
    def unit_econ(meal_price: float | None = Query(None, gt=0, le=2000),
                  commission_rate: float | None = Query(None, ge=0, le=1),
                  trip_cost: float | None = Query(None, ge=0, le=500), extra_order_cost: float | None = Query(None, ge=0, le=200),
                  platform_fee: float | None = Query(None, ge=0, le=200), gst_rate: float | None = Query(None, ge=0, le=1),
                  standard_delivery: float | None = Query(None, ge=0, le=200),
                  pair_delivery: float | None = Query(None, ge=0, le=200),
                  starter_credit: float | None = Query(None, ge=0, le=200), other_costs: float | None = Query(None, ge=0, le=200)):
        given = {k: v for k, v in locals().items() if k in metrics.UE_FIELDS and v is not None}
        return deck_model(policy(), **given)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/p/{code}", include_in_schema=False)
    def share_page(code: str):
        return FileResponse(STATIC_DIR / "index.html")  # the app opens the pool from the path

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app

