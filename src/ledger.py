"""Meal Credit ledger: budget envelopes, simulated top-ups, plans and SIMULATED orders.

SQLite at data/meal_credit.db (gitignored). Swiggy holds no money for us: a balance is a
budget envelope, a top-up is simulated, and an order is never placed. Amounts are stored as
integer paise; the API speaks rupees.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .budget_engine import split

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "meal_credit.db"
MAX_TOP_UP = 10_000  # ₹ per top-up; simulated money, the cap just stops typos
PLAN_TTL = timedelta(minutes=15)  # a Swiggy price is only trusted this long

SCHEMA = """
CREATE TABLE IF NOT EXISTS students (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(trim(name)) > 0)
);
CREATE UNIQUE INDEX IF NOT EXISTS students_name_unique ON students (lower(trim(name)));
CREATE TABLE IF NOT EXISTS envelopes (
    student_id    INTEGER PRIMARY KEY REFERENCES students(id),
    balance       INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),        -- paise
    weekly_budget INTEGER NOT NULL DEFAULT 0 CHECK (weekly_budget >= 0)   -- paise
);
CREATE TABLE IF NOT EXISTS top_ups (
    id         INTEGER PRIMARY KEY,
    student_id INTEGER NOT NULL REFERENCES students(id),
    amount     INTEGER NOT NULL CHECK (amount > 0),                      -- paise
    ts         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
    id      INTEGER PRIMARY KEY,
    members TEXT NOT NULL,   -- JSON list of student ids, split order (first gets leftover paise)
    query   TEXT NOT NULL,
    bill    TEXT NOT NULL,   -- JSON: planner result + shares in paise
    ts      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id      INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL UNIQUE REFERENCES plans(id),  -- one order per plan: idempotent confirm
    status  TEXT NOT NULL DEFAULT 'SIMULATED' CHECK (status = 'SIMULATED'),
    ts      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS splits (
    order_id   INTEGER NOT NULL REFERENCES orders(id),
    student_id INTEGER NOT NULL REFERENCES students(id),
    amount     INTEGER NOT NULL CHECK (amount >= 0),                     -- paise
    PRIMARY KEY (order_id, student_id)
);
"""


class LedgerError(ValueError):
    pass


class NotFound(LedgerError):
    pass


class DuplicateName(LedgerError):
    pass


class PlanExpired(LedgerError):
    pass


class InsufficientBalance(LedgerError):
    def __init__(self, check: dict):
        super().__init__(f"short by ₹{check['total_shortfall']:.2f}")
        self.check = check


def to_paise(rupees: float) -> int:
    return round(rupees * 100)


def to_rupees(paise: int) -> float:
    return paise / 100


def week_of(ts: str) -> str:
    y, w, _ = datetime.fromisoformat(ts).isocalendar()
    return f"{y}-W{w:02d}"


class Ledger:
    def __init__(self, path: Path = DB_PATH, now=lambda: datetime.now(timezone.utc)):
        self.path = Path(path)
        self.now = now  # injectable clock for tests
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)  # executescript manages its own transaction
        try:
            db.executescript(SCHEMA)
        finally:
            db.close()

    @contextmanager
    def _tx(self, write_lock: bool = False):
        """One connection per operation: safe from FastAPI's threadpool. write_lock takes
        SQLite's write lock up front so read-check-write sequences can't interleave."""
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            db.execute("BEGIN IMMEDIATE" if write_lock else "BEGIN")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _ts(self) -> str:
        return self.now().isoformat(timespec="seconds")

    # --- students & money -----------------------------------------------------------------

    def add_student(self, name: str, weekly_budget: float = 0) -> dict:
        if not name or not name.strip():
            raise LedgerError("name must not be empty")
        if weekly_budget < 0:
            raise LedgerError("weekly_budget must be >= 0")
        with self._tx(write_lock=True) as db:
            if db.execute("SELECT 1 FROM students WHERE lower(trim(name)) = lower(?)", (name.strip(),)).fetchone():
                raise DuplicateName(f"a student called {name.strip()!r} already exists")
            sid = db.execute("INSERT INTO students (name) VALUES (?)", (name.strip(),)).lastrowid
            db.execute("INSERT INTO envelopes (student_id, weekly_budget) VALUES (?, ?)",
                       (sid, to_paise(weekly_budget)))
        return {"id": sid, "name": name.strip(), "balance": 0.0, "weekly_budget": float(weekly_budget)}

    def top_up(self, student_id: int, amount: float) -> dict:
        """Simulated top-up: no payment is taken anywhere."""
        if not 0 < amount <= MAX_TOP_UP:
            raise LedgerError(f"amount must be > 0 and <= {MAX_TOP_UP}")
        paise = to_paise(amount)
        with self._tx(write_lock=True) as db:
            self._require_students(db, [student_id])
            db.execute("INSERT INTO top_ups (student_id, amount, ts) VALUES (?, ?, ?)",
                       (student_id, paise, self._ts()))
            db.execute("UPDATE envelopes SET balance = balance + ? WHERE student_id = ?", (paise, student_id))
        return self.balance(student_id)

    def student_by_name(self, name: str) -> dict:
        """Case-insensitive exact match (names are unique that way)."""
        found = [b for b in self.balances() if b["name"].lower() == name.strip().lower()]
        if not found:
            raise NotFound(f"no student called {name.strip()!r}")
        return found[0]

    def balance(self, student_id: int) -> dict:
        return next(b for b in self.balances() if b["id"] == student_id)

    def balances(self) -> list:
        with self._tx() as db:
            rows = db.execute("""SELECT s.id, s.name, e.balance, e.weekly_budget
                                 FROM students s JOIN envelopes e ON e.student_id = s.id ORDER BY s.id""")
            return [{"id": r["id"], "name": r["name"], "balance": to_rupees(r["balance"]),
                     "weekly_budget": to_rupees(r["weekly_budget"])} for r in rows]

    @staticmethod
    def _require_students(db, ids):
        if not ids:
            raise LedgerError("members must not be empty")
        if len(set(ids)) != len(ids):
            raise LedgerError("members must be unique")
        marks = ",".join("?" * len(ids))
        found = {r[0] for r in db.execute(f"SELECT id FROM students WHERE id IN ({marks})", ids)}
        missing = [i for i in ids if i not in found]
        if missing:
            raise NotFound(f"unknown student ids: {missing}")

    # --- budget check, plans, confirm -------------------------------------------------------

    def pooled_balance(self, members: list) -> float:
        with self._tx() as db:
            self._require_students(db, members)
            return to_rupees(sum(self._balances_paise(db, members).values()))

    @staticmethod
    def _balances_paise(db, members) -> dict:
        marks = ",".join("?" * len(members))
        return {r[0]: r[1] for r in db.execute(
            f"SELECT student_id, balance FROM envelopes WHERE student_id IN ({marks})", members)}

    @staticmethod
    def _check(members, shares_paise: dict, bal: dict) -> dict:
        short = {m: max(0, shares_paise[m] - bal[m]) for m in members}
        return {
            "fits": not any(short.values()),
            "shares": {m: to_rupees(shares_paise[m]) for m in members},
            "balances": {m: to_rupees(bal[m]) for m in members},
            "shortfall": {m: to_rupees(short[m]) for m in members},
            "total_shortfall": to_rupees(sum(short.values())),
        }

    def check_budget(self, members: list, to_pay: float) -> dict:
        """Equal shares (leftover paise to the first member) against each envelope."""
        if to_pay < 0:
            raise LedgerError("to_pay must be >= 0")
        with self._tx() as db:
            self._require_students(db, members)
            bal = self._balances_paise(db, members)
        shares = {m: to_paise(v) for m, v in split(to_pay, members).items()}
        return self._check(members, shares, bal)

    def save_plan(self, members: list, query: str, result: dict) -> dict:
        """Store a planner result with its split frozen, so confirm debits exactly what was shown."""
        to_pay = result["bill"]["to_pay"]
        shares = {m: to_paise(v) for m, v in split(to_pay, members).items()}
        with self._tx(write_lock=True) as db:
            self._require_students(db, members)
            bill = {**result, "shares_paise": {str(m): p for m, p in shares.items()}}
            pid = db.execute("INSERT INTO plans (members, query, bill, ts) VALUES (?, ?, ?, ?)",
                             (json.dumps(members), query, json.dumps(bill), self._ts())).lastrowid
            check = self._check(members, shares, self._balances_paise(db, members))
        expires = (self.now() + PLAN_TTL).isoformat(timespec="seconds")
        return {"plan_id": pid, "check_budget": check, "expires_at": expires}

    def plan_state(self, plan_id: int) -> dict:
        """The saved plan and whether confirm would debit now (not confirmed, fresh, everyone covered).
        The API re-verifies the price with Swiggy only when `ready`."""
        with self._tx() as db:
            plan = db.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
            if plan is None:
                raise NotFound(f"no plan {plan_id}")
            confirmed = db.execute("SELECT 1 FROM orders WHERE plan_id = ?", (plan_id,)).fetchone() is not None
            members = json.loads(plan["members"])
            bill = json.loads(plan["bill"])
            shares = {int(m): v for m, v in bill["shares_paise"].items()}
            fits = self._check(members, shares, self._balances_paise(db, members))["fits"]
        fresh = self.now() - datetime.fromisoformat(plan["ts"]) <= PLAN_TTL
        return {"result": bill, "ready": not confirmed and fresh and fits}

    def confirm(self, plan_id: int) -> dict:
        """Debit each member's frozen share and record a SIMULATED order. Never calls Swiggy.

        Idempotent: confirming an already-confirmed plan returns the same order, no new debit.
        Raises PlanExpired after PLAN_TTL (the price may have moved: plan again), and
        InsufficientBalance (nothing debited) if any member is short right now.
        """
        with self._tx(write_lock=True) as db:
            plan = db.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
            if plan is None:
                raise NotFound(f"no plan {plan_id}")
            existing = db.execute("SELECT id FROM orders WHERE plan_id = ?", (plan_id,)).fetchone()
            if existing:
                return {**self._order(db, existing["id"]), "already_confirmed": True}
            if self.now() - datetime.fromisoformat(plan["ts"]) > PLAN_TTL:
                raise PlanExpired(f"plan {plan_id} is older than {PLAN_TTL.seconds // 60} minutes; "
                                  "refresh the price")
            members = json.loads(plan["members"])
            shares = {int(m): p for m, p in json.loads(plan["bill"])["shares_paise"].items()}
            check = self._check(members, shares, self._balances_paise(db, members))
            if not check["fits"]:
                raise InsufficientBalance(check)
            oid = db.execute("INSERT INTO orders (plan_id, status, ts) VALUES (?, 'SIMULATED', ?)",
                             (plan_id, self._ts())).lastrowid
            for m in members:
                db.execute("UPDATE envelopes SET balance = balance - ? WHERE student_id = ?", (shares[m], m))
                db.execute("INSERT INTO splits (order_id, student_id, amount) VALUES (?, ?, ?)",
                           (oid, m, shares[m]))
            return {**self._order(db, oid), "already_confirmed": False}

    @staticmethod
    def _order(db, order_id: int) -> dict:
        o = db.execute("""SELECT o.id, o.plan_id, o.status, o.ts, p.members, p.query, p.bill
                          FROM orders o JOIN plans p ON p.id = o.plan_id WHERE o.id = ?""",
                       (order_id,)).fetchone()
        bill = json.loads(o["bill"])
        splits = {r[0]: to_rupees(r[1]) for r in db.execute(
            "SELECT student_id, amount FROM splits WHERE order_id = ? ORDER BY rowid", (order_id,))}
        return {"order_id": o["id"], "plan_id": o["plan_id"], "status": o["status"], "ts": o["ts"],
                "members": json.loads(o["members"]), "query": o["query"],
                "restaurant": bill["restaurant"], "items": bill["items"], "bill": bill["bill"],
                "splits": splits}

    def orders(self) -> list:
        with self._tx() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM orders ORDER BY id")]
            return [self._order(db, i) for i in ids]

    # --- raw rows for metrics ---------------------------------------------------------------

    def rows(self, table: str) -> list:
        if table not in ("students", "envelopes", "top_ups", "plans", "orders", "splits"):
            raise LedgerError(f"unknown table {table}")
        with self._tx() as db:
            return [dict(r) for r in db.execute(f"SELECT * FROM {table}")]
