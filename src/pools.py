"""Anchor Hostel Pools: a 15-minute room where hostelmates add their own dish to one restaurant's cart.

Lifecycle: OPEN -> (joins) -> LOCKED -> CHECKED_OUT (simulated)
           OPEN -> timer ends with < 3 members -> EXPIRED_UNDERFILLED -> RESOLVED (pay split fee / roll) | CANCELLED
           OPEN -> anchor cancels -> CANCELLED
No Swiggy calls here: the API prices carts live and hands the results in. Pockets are debited only at
checkout (H4); joining checks the Pocket balance. Amounts in paise.
"""
import json
import secrets
import sqlite3
from datetime import datetime, timedelta

from .ledger import LedgerError, NotFound, to_paise, to_rupees

STATUSES = ("OPEN", "LOCKED", "CHECKED_OUT", "EXPIRED_UNDERFILLED", "RESOLVED", "CANCELLED", "KITCHEN_CANCELLED")
MIN_FULL = 3  # a pool with fewer members when the timer ends is underfilled
CODE_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I/L

POOL_SCHEMA = """
CREATE TABLE IF NOT EXISTS pools (
    id            INTEGER PRIMARY KEY,
    code          TEXT NOT NULL UNIQUE,
    status        TEXT NOT NULL CHECK (status IN ('OPEN','LOCKED','CHECKED_OUT','EXPIRED_UNDERFILLED',
                                                  'RESOLVED','CANCELLED','KITCHEN_CANCELLED')),
    anchor_id     INTEGER NOT NULL REFERENCES students(id),
    restaurant_id TEXT NOT NULL,
    restaurant    TEXT NOT NULL,
    gate          TEXT,
    address_index INTEGER NOT NULL,
    slot          TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    closes_at     TEXT NOT NULL,
    resolution    TEXT,             -- pay_split_fee | roll | cancel (underfilled) | anchor_cancel
    rolled_to     TEXT,             -- code of the pool this one rolled into
    invites       TEXT NOT NULL DEFAULT '[]',  -- Captain's other picks, JSON
    live          TEXT,             -- last live Swiggy bill seen for this pool, JSON
    starter_paise INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pool_members (
    pool_id      INTEGER NOT NULL REFERENCES pools(id),
    student_id   INTEGER NOT NULL REFERENCES students(id),
    menu_item_id TEXT NOT NULL,
    dish         TEXT NOT NULL,
    price        INTEGER NOT NULL CHECK (price > 0),   -- paise, menu price when they joined
    cap          INTEGER,                               -- paise
    share        INTEGER,                               -- paise, frozen at lock
    status       TEXT NOT NULL DEFAULT 'IN' CHECK (status IN ('IN','LEFT','REMOVED_OOS')),
    seq          INTEGER NOT NULL,                      -- join order; anchor is 0
    PRIMARY KEY (pool_id, student_id)
);
CREATE TABLE IF NOT EXISTS bag_collections (
    pool_id    INTEGER NOT NULL REFERENCES pools(id),
    student_id INTEGER NOT NULL REFERENCES students(id),
    ts         TEXT NOT NULL,
    PRIMARY KEY (pool_id, student_id)                      -- a bag is collected once
);
CREATE TABLE IF NOT EXISTS pool_orders (
    pool_id   INTEGER PRIMARY KEY REFERENCES pools(id),   -- one order per pool: idempotent checkout
    order_ref TEXT NOT NULL,
    method    TEXT NOT NULL CHECK (method IN ('pocket', 'upi', 'cod')),
    status    TEXT NOT NULL CHECK (status IN ('SIMULATED', 'KITCHEN_CANCELLED')),
    pins      TEXT NOT NULL,                               -- JSON {student_id: "4821"}
    ts        TEXT NOT NULL
);
"""


class PoolError(LedgerError):
    pass


class PoolClosed(PoolError):
    """The pool doesn't accept this action in its current status."""


class PocketShort(PoolError):
    def __init__(self, need: float, have: float):
        super().__init__(f"Pocket has ₹{have:g}, this meal needs about ₹{need:g}")
        self.need, self.have = need, have


class OverCap(PoolError):
    pass


class PocketsShort(PoolError):
    """Checkout: someone's Pocket can't cover their share. Nothing was debited."""

    def __init__(self, short: dict):
        super().__init__("short: " + ", ".join(f"{n} ₹{v:g}" for n, v in short.items()))
        self.short = short


class PoolBook:
    def __init__(self, ledger):
        self.ledger = ledger
        db = sqlite3.connect(ledger.path)  # executescript manages its own transaction
        try:
            db.executescript(POOL_SCHEMA)
        finally:
            db.close()

    # --- reads ------------------------------------------------------------------------------

    def _row(self, db, code: str):
        p = db.execute("SELECT * FROM pools WHERE code = ?", (code.upper(),)).fetchone()
        if p is None:
            raise NotFound(f"no pool {code!r}")
        return p

    def _members(self, db, pool_id: int, all_: bool = False) -> list:
        rows = db.execute("""SELECT m.*, s.name FROM pool_members m JOIN students s ON s.id = m.student_id
                             WHERE m.pool_id = ? ORDER BY m.seq""", (pool_id,))
        return [{"student_id": r["student_id"], "name": r["name"], "menu_item_id": r["menu_item_id"],
                 "dish": r["dish"], "price": to_rupees(r["price"]), "cap": to_rupees(r["cap"]) if r["cap"] else None,
                 "share": to_rupees(r["share"]) if r["share"] is not None else None, "status": r["status"],
                 "anchor": r["seq"] == 0}
                for r in rows if all_ or r["status"] == "IN"]

    def _view(self, db, p) -> dict:
        return {"id": p["id"], "code": p["code"], "status": p["status"], "anchor_id": p["anchor_id"],
                "restaurant": {"id": p["restaurant_id"], "name": p["restaurant"]}, "gate": p["gate"],
                "address_index": p["address_index"], "slot": p["slot"], "created_at": p["created_at"],
                "closes_at": p["closes_at"], "resolution": p["resolution"], "rolled_to": p["rolled_to"],
                "invites": json.loads(p["invites"]), "live": json.loads(p["live"]) if p["live"] else None,
                "starter_credit": to_rupees(p["starter_paise"]), "order": self._order(db, p),
                "members": self._members(db, p["id"]), "removed": [
                    m for m in self._members(db, p["id"], all_=True) if m["status"] == "REMOVED_OOS"]}

    def _order(self, db, p):
        o = db.execute("SELECT * FROM pool_orders WHERE pool_id = ?", (p["id"],)).fetchone()
        if o is None:
            return None
        pins = json.loads(o["pins"])
        members = self._members(db, p["id"])
        got = dict(db.execute("SELECT student_id, ts FROM bag_collections WHERE pool_id = ?", (p["id"],)).fetchall())
        n = len(members)
        return {"order_ref": o["order_ref"], "method": o["method"], "status": o["status"], "ts": o["ts"],
                "simulated": True,
                "bags": [{"student_id": m["student_id"], "name": m["name"], "pin": pins[str(m["student_id"])],
                          "number": i, "of": n, "text": f"Bag {i} of {n}, labelled",
                          "label": f"Bag {i}/{n} · {m['name']} · PIN {pins[str(m['student_id'])]}",
                          "collected_at": got.get(m["student_id"])}
                         for i, m in enumerate(members, 1)]}

    def get(self, code: str) -> dict:
        """The pool, after applying a timer expiry that is due."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._expire_if_due(db, self._row(db, code))
            return self._view(db, p)

    def open_by_restaurant(self) -> dict:
        """{restaurant_id: {code, members, closes_at}} for OPEN pools still taking joins."""
        now = self.ledger._ts()
        with self.ledger._tx() as db:
            rows = db.execute("SELECT * FROM pools WHERE status = 'OPEN' AND closes_at > ? ORDER BY id", (now,))
            return {r["restaurant_id"]: {"code": r["code"], "closes_at": r["closes_at"], "restaurant": r["restaurant"],
                                         "members": len(self._members(db, r["id"]))} for r in rows}

    def rows(self) -> list:
        with self.ledger._tx() as db:
            return [dict(r) for r in db.execute("SELECT * FROM pools ORDER BY id")]

    def member_rows(self) -> list:
        with self.ledger._tx() as db:
            return [dict(r) for r in db.execute("SELECT * FROM pool_members ORDER BY pool_id, seq")]

    # --- lifecycle --------------------------------------------------------------------------

    def _expire_if_due(self, db, p):
        if p["status"] == "OPEN" and self.ledger._ts() >= p["closes_at"]:
            if len(self._members(db, p["id"])) < MIN_FULL:
                db.execute("UPDATE pools SET status = 'EXPIRED_UNDERFILLED' WHERE id = ?", (p["id"],))
                p = self._row(db, p["code"])
        return p

    def _new_code(self, db) -> str:
        while True:
            code = "".join(secrets.choice(CODE_CHARS) for _ in range(4))
            if not db.execute("SELECT 1 FROM pools WHERE code = ?", (code,)).fetchone():
                return code

    def create(self, anchor_id: int, restaurant: dict, dish: dict, *, gate, address_index: int, slot: str,
               window: timedelta, cap: float | None = None, invites: list = (), live: dict | None = None,
               need: float = 0) -> dict:
        """Open a pool with the anchor's dish. dish: {menu_item_id, name, price}. need: the anchor's
        estimated share (Pocket must cover it)."""
        with self.ledger._tx(write_lock=True) as db:
            self.ledger._require_students(db, [anchor_id])
            self._check_dish(dish, cap)
            self._check_pocket(db, anchor_id, need)
            now = self.ledger.now()
            pid = db.execute(
                """INSERT INTO pools (code, status, anchor_id, restaurant_id, restaurant, gate, address_index, slot,
                                      created_at, closes_at, invites, live)
                   VALUES (?, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (self._new_code(db), anchor_id, str(restaurant["id"]), restaurant["name"], gate, address_index, slot,
                 now.isoformat(timespec="seconds"), (now + window).isoformat(timespec="seconds"),
                 json.dumps(list(invites)), json.dumps(live) if live else None)).lastrowid
            self._add_member(db, pid, anchor_id, dish, cap, seq=0)
            return self._view(db, db.execute("SELECT * FROM pools WHERE id = ?", (pid,)).fetchone())

    @staticmethod
    def _check_dish(dish, cap):
        if dish["price"] <= 0:
            raise PoolError("dish price must be > 0")
        if cap is not None and dish["price"] > cap:
            raise OverCap(f"{dish['name']} is ₹{dish['price']:g}, over the ₹{cap:g} cap")

    def _check_pocket(self, db, student_id, need: float):
        have = self.ledger._balances_paise(db, [student_id])[student_id]
        if to_paise(need) > have:
            raise PocketShort(round(need, 2), to_rupees(have))

    def _add_member(self, db, pool_id, sid, dish, cap, seq):
        db.execute("""INSERT INTO pool_members (pool_id, student_id, menu_item_id, dish, price, cap, seq)
                      VALUES (?, ?, ?, ?, ?, ?, ?)
                      ON CONFLICT (pool_id, student_id) DO UPDATE SET menu_item_id = excluded.menu_item_id,
                      dish = excluded.dish, price = excluded.price, cap = excluded.cap, status = 'IN',
                      seq = excluded.seq, share = NULL""",
                   (pool_id, sid, str(dish["menu_item_id"]), dish["name"], to_paise(dish["price"]),
                    to_paise(cap) if cap is not None else None, seq))

    def join(self, code: str, student_id: int, dish: dict, cap: float | None = None, need: float = 0) -> dict:
        """Add a hostelmate's dish. need: their estimated share with them in (Pocket must cover it)."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._expire_if_due(db, self._row(db, code))
            if p["status"] != "OPEN" or self.ledger._ts() >= p["closes_at"]:
                raise PoolClosed(f"pool {p['code']} is not taking joins ({p['status']})")
            self.ledger._require_students(db, [student_id])
            if any(m["student_id"] == student_id for m in self._members(db, p["id"])):
                raise PoolError("already in this pool")
            self._check_dish(dish, cap)
            self._check_pocket(db, student_id, need)
            seq = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM pool_members WHERE pool_id = ?",
                             (p["id"],)).fetchone()[0]
            self._add_member(db, p["id"], student_id, dish, cap, seq)
            return self._view(db, self._row(db, code))

    def leave(self, code: str, student_id: int) -> dict:
        with self.ledger._tx(write_lock=True) as db:
            p = self._expire_if_due(db, self._row(db, code))
            if p["status"] != "OPEN":
                raise PoolClosed(f"pool {p['code']} is {p['status']}")
            if student_id == p["anchor_id"]:
                raise PoolError("the anchor can't leave; cancel the pool instead")
            if not db.execute("UPDATE pool_members SET status = 'LEFT' WHERE pool_id = ? AND student_id = ? "
                              "AND status = 'IN'", (p["id"], student_id)).rowcount:
                raise NotFound("not in this pool")
            return self._view(db, self._row(db, code))

    def cancel(self, code: str, by: int) -> dict:
        """Anchor cancels at ₹0: nothing has been charged before checkout."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._row(db, code)
            if by != p["anchor_id"]:
                raise PoolError("only the anchor can cancel")
            if p["status"] not in ("OPEN", "EXPIRED_UNDERFILLED", "LOCKED"):
                raise PoolClosed(f"pool {p['code']} is {p['status']}")
            # 'cancel' = the underfilled-timer choice (a KPI guardrail); 'anchor_cancel' = cancelled any other time
            why = "cancel" if p["status"] == "EXPIRED_UNDERFILLED" else "anchor_cancel"
            db.execute("UPDATE pools SET status = 'CANCELLED', resolution = ? WHERE id = ?", (why, p["id"]))
            return self._view(db, self._row(db, code))

    def resolve(self, code: str, by: int, choice: str, *, window: timedelta, next_slot: str) -> dict:
        """Timer ended underfilled: pay_split_fee (go ahead, anchor then locks), roll (same members into a
        new pool at the next slot) or cancel (₹0)."""
        if choice == "cancel":
            return self.cancel(code, by)
        if choice not in ("pay_split_fee", "roll"):
            raise PoolError("choice must be pay_split_fee, roll or cancel")
        with self.ledger._tx(write_lock=True) as db:
            p = self._expire_if_due(db, self._row(db, code))
            if by != p["anchor_id"]:
                raise PoolError("only the anchor can decide")
            if p["status"] != "EXPIRED_UNDERFILLED":
                raise PoolClosed(f"pool {p['code']} is {p['status']}, not underfilled")
            rolled = None
            if choice == "roll":
                now = self.ledger.now()
                rolled = self._new_code(db)
                nid = db.execute(
                    """INSERT INTO pools (code, status, anchor_id, restaurant_id, restaurant, gate, address_index, slot,
                                          created_at, closes_at, invites, live)
                       SELECT ?, 'OPEN', anchor_id, restaurant_id, restaurant, gate, address_index, ?, ?, ?, invites, live
                       FROM pools WHERE id = ?""",
                    (rolled, next_slot, now.isoformat(timespec="seconds"),
                     (now + window).isoformat(timespec="seconds"), p["id"])).lastrowid
                db.execute("""INSERT INTO pool_members (pool_id, student_id, menu_item_id, dish, price, cap, seq)
                              SELECT ?, student_id, menu_item_id, dish, price, cap, seq FROM pool_members
                              WHERE pool_id = ? AND status = 'IN'""", (nid, p["id"]))
            db.execute("UPDATE pools SET status = 'RESOLVED', resolution = ?, rolled_to = ? WHERE id = ?",
                       (choice, rolled, p["id"]))
            return self._view(db, self._row(db, code))

    def lockable(self, code: str, by: int) -> dict:
        """The pool, if the anchor may lock it now (OPEN, or underfilled and resolved to pay the split fee)."""
        pool = self.get(code)
        if by != pool["anchor_id"]:
            raise PoolError("only the anchor can lock")
        if not (pool["status"] == "OPEN" or (pool["status"] == "RESOLVED" and pool["resolution"] == "pay_split_fee")):
            raise PoolClosed(f"pool {pool['code']} is {pool['status']}")
        return pool

    def remove_out_of_stock(self, code: str, menu_item_ids: list) -> list:
        """Members whose dish sold out are removed. Nothing was charged yet, so their Pocket is untouched
        (the 'refund' is not charging them). Returns the removed members. The anchor can't be removed."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._row(db, code)
            gone = [m for m in self._members(db, p["id"]) if m["menu_item_id"] in set(menu_item_ids) and not m["anchor"]]
            for m in gone:
                db.execute("UPDATE pool_members SET status = 'REMOVED_OOS' WHERE pool_id = ? AND student_id = ?",
                           (p["id"], m["student_id"]))
            return gone

    def update_prices(self, code: str, unit_prices: dict) -> None:
        """Anchor accepted Swiggy's new prices: members' dish prices follow the live cart."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._row(db, code)
            for mid, price in unit_prices.items():
                db.execute("UPDATE pool_members SET price = ? WHERE pool_id = ? AND menu_item_id = ? AND status = 'IN'",
                           (to_paise(price), p["id"], mid))

    def lock(self, code: str, live: dict, shares_paise: dict, starter: float) -> dict:
        """Freeze the live bill and each member's share; credit the anchor's starter credit (Proposed) once."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._row(db, code)
            if p["status"] not in ("OPEN", "RESOLVED"):
                raise PoolClosed(f"pool {p['code']} is {p['status']}")
            ids = sorted(m["student_id"] for m in self._members(db, p["id"]))
            if sorted(shares_paise) != ids or sum(shares_paise.values()) != to_paise(live["bill"]["to_pay"]):
                raise PoolError("shares must cover every member and sum to to_pay")
            for sid, sp in shares_paise.items():
                db.execute("UPDATE pool_members SET share = ? WHERE pool_id = ? AND student_id = ?", (sp, p["id"], sid))
            starter_p = to_paise(starter) if not p["starter_paise"] else 0
            if starter_p:
                self.ledger._credit(db, p["anchor_id"], starter_p, "starter", p["id"])
            db.execute("UPDATE pools SET status = 'LOCKED', live = ?, starter_paise = starter_paise + ? WHERE id = ?",
                       (json.dumps(live), starter_p, p["id"]))
            return self._view(db, self._row(db, code))


    def checkout(self, code: str, by: int, method: str, order_ref: str) -> dict:
        """SIMULATED checkout. Pocket: debit every frozen share, all or nothing. UPI/COD: simulated external
        payment, Pockets untouched. Each member gets a unique 4-digit gate PIN. Idempotent per pool."""
        if method not in ("pocket", "upi", "cod"):
            raise PoolError("method must be pocket, upi or cod")
        with self.ledger._tx(write_lock=True) as db:
            p = self._row(db, code)
            if db.execute("SELECT 1 FROM pool_orders WHERE pool_id = ?", (p["id"],)).fetchone():
                return {**self._view(db, p), "already_checked_out": True}
            if by != p["anchor_id"]:
                raise PoolError("only the anchor can check out")
            if p["status"] != "LOCKED":
                raise PoolClosed(f"pool {p['code']} is {p['status']}, lock it first")
            members = self._members(db, p["id"])
            shares = {m["student_id"]: to_paise(m["share"]) for m in members}
            if method == "pocket":
                bal = self.ledger._balances_paise(db, list(shares))
                short = {m["name"]: to_rupees(shares[m["student_id"]] - bal[m["student_id"]])
                         for m in members if shares[m["student_id"]] > bal[m["student_id"]]}
                if short:
                    raise PocketsShort(short)
                for sid, sp in shares.items():
                    self.ledger._debit(db, sid, sp, pool_id=p["id"])
            pins, used = {}, set()
            for sid in shares:
                pin = f"{secrets.randbelow(9000) + 1000}"
                while pin in used:
                    pin = f"{secrets.randbelow(9000) + 1000}"
                used.add(pin)
                pins[str(sid)] = pin
            db.execute("INSERT INTO pool_orders (pool_id, order_ref, method, status, pins, ts) VALUES (?, ?, ?, ?, ?, ?)",
                       (p["id"], order_ref, method, "SIMULATED", json.dumps(pins), self.ledger._ts()))
            db.execute("UPDATE pools SET status = 'CHECKED_OUT' WHERE id = ?", (p["id"],))
            return {**self._view(db, self._row(db, code)), "already_checked_out": False}

    def collect(self, code: str, sid: int) -> dict:
        """The student picked up their labelled bag at the gate (after showing the PIN). Idempotent."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._row(db, code)
            if p["status"] != "CHECKED_OUT":
                raise PoolClosed(f"pool {p['code']} is {p['status']}")
            if not any(m["student_id"] == sid for m in self._members(db, p["id"])):
                raise PoolError("no bag for that student in this pool")
            db.execute("INSERT OR IGNORE INTO bag_collections (pool_id, student_id, ts) VALUES (?, ?, ?)",
                       (p["id"], sid, self.ledger._ts()))
            return self._view(db, p)

    def kitchen_cancel(self, code: str) -> dict:
        """The kitchen cancelled (demo): every Pocket debit for this pool is refunded at once."""
        with self.ledger._tx(write_lock=True) as db:
            p = self._row(db, code)
            if p["status"] != "CHECKED_OUT":
                raise PoolClosed(f"pool {p['code']} is {p['status']}")
            refunds = db.execute("SELECT student_id, SUM(amount) FROM pocket_debits WHERE pool_id = ? "
                                 "GROUP BY student_id", (p["id"],)).fetchall()
            for sid, amount in refunds:
                if amount:
                    self.ledger._credit(db, sid, amount, "refund", p["id"])
            db.execute("UPDATE pools SET status = 'KITCHEN_CANCELLED' WHERE id = ?", (p["id"],))
            db.execute("UPDATE pool_orders SET status = 'KITCHEN_CANCELLED' WHERE pool_id = ?", (p["id"],))
            return {**self._view(db, self._row(db, code)),
                    "refunds": {sid: to_rupees(a) for sid, a in refunds if a}}


def seconds_left(pool: dict, now: datetime) -> int:
    return max(0, int((datetime.fromisoformat(pool["closes_at"]) - now).total_seconds()))
