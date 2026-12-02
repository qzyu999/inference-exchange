"""The wallet: funding lots, holds and charges as double-entry postings (decision 0009).

Each public method is one PostgreSQL transaction and one step of
formal/paid/Ledger.tla:

| Method           | Ledger.tla | Guard                                            |
|------------------|------------|--------------------------------------------------|
| `reserve`        | Reserve    | account lots locked; free funds >= amount        |
| `settle`         | Settle     | compare-and-set phase held -> charged            |
| `release`        | Release    | compare-and-set phase held -> released           |
| `credit_payment` | (funding)  | UNIQUE (rail_id, rail_ref); mode matches         |

Each command takes its own connection from a pool and runs in one
transaction. It locks the account's lot rows (`FOR UPDATE`, in lot order), so
two commands for one account serialize in PostgreSQL, across threads and
across coordinator processes, and two accounts never block each other.
Draw order is sponsored credit first, then paid lots oldest first (D2).
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from ..db import PgConnection
from ..pg_schema import migrate

REVENUE = "platform:revenue"
GRANTS = "platform:sponsor_grants"
CLEARING = "rail:{rail}"


class WalletError(Exception):
    """A command was refused. Nothing was written."""


class InsufficientFunds(WalletError):
    pass


class ModeMismatch(WalletError):
    """A live record cannot refer to a test record, or the reverse (BILL-025)."""


@dataclass(frozen=True)
class Settled:
    charged: int
    excess: int


class Wallet:
    def __init__(self, url: str, *, max_connections: int = 10):
        schema = PgConnection(url)
        try:
            migrate(schema)
        finally:
            schema.close()
        self._pool = ConnectionPool(url, min_size=1, max_size=max_connections, open=True,
                                    kwargs={"row_factory": dict_row})
        self._local = threading.local()

    def close(self) -> None:
        self._pool.close()

    # --- one transaction per command ----------------------------------------

    @property
    def _conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            raise RuntimeError("wallet SQL outside a command transaction")
        return conn

    @contextmanager
    def _tx(self):
        """One command = one connection from the pool = one transaction."""
        if getattr(self._local, "conn", None) is not None:  # nested: reuse the open transaction
            yield
            return
        with self._pool.connection() as conn:
            self._local.conn = conn
            try:
                with conn.transaction():
                    yield
            finally:
                self._local.conn = None

    def _sql(self, sql: str, params=()):
        """Run one statement in its own transaction (tests and maintenance)."""
        with self._tx():
            cur = self._conn.execute(sql, params)
            return cur.fetchall() if cur.description else cur.rowcount

    def _account_mode(self, account_id: str) -> str:
        row = self._conn.execute(
            "SELECT mode FROM wallet_accounts WHERE account_id = %s", (account_id,)).fetchone()
        if row is None:
            raise WalletError(f"unknown account {account_id}")
        return row["mode"]

    def _ledger_account(self, ledger_id: str, mode: str, kind: str, owner: str | None = None) -> None:
        self._conn.execute(
            "INSERT INTO ledger_accounts (ledger_account_id, mode, owner_id, kind) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (ledger_account_id) DO NOTHING", (ledger_id, mode, owner, kind))

    def _post(self, mode: str, kind: str, key: str, lines: list[tuple[str, int | None, int]],
              request_id: str | None = None) -> int:
        """One ledger transaction. `lines` are (ledger account, lot, signed amount)."""
        txn = self._conn.execute(
            "INSERT INTO ledger_transactions (mode, kind, idempotency_key, request_id, at) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING txn_id", (mode, kind, key, request_id, time.time()),
        ).fetchone()["txn_id"]
        for ledger_id, lot, amount in lines:
            if amount:
                self._conn.execute(
                    "INSERT INTO postings (txn_id, mode, ledger_account_id, lot_id, amount_micro) "
                    "VALUES (%s, %s, %s, %s, %s)", (txn, mode, ledger_id, lot, amount))
        return txn

    def _lock_lots(self, account_id: str) -> list[dict]:
        """The account's lots with credit left, locked, in draw order (D2)."""
        return self._conn.execute(
            """SELECT lot_id, kind, remaining_micro, rail_ref FROM funding_lots
               WHERE account_id = %s AND remaining_micro > 0
               ORDER BY CASE kind WHEN 'sponsored' THEN 0 ELSE 1 END, lot_id
               FOR UPDATE""", (account_id,)).fetchall()

    def _held_by_lot(self, account_id: str) -> dict[int, int]:
        rows = self._conn.execute(
            """SELECT a.lot_id, SUM(a.amount_micro) AS held FROM hold_allocations a
               JOIN funding_lots l ON l.lot_id = a.lot_id
               WHERE l.account_id = %s GROUP BY a.lot_id""", (account_id,)).fetchall()
        return {r["lot_id"]: int(r["held"]) for r in rows}

    # --- funding ---------------------------------------------------------------

    def open_account(self, account_id: str, *, mode: str) -> None:
        with self._tx():
            self._conn.execute(
                "INSERT INTO wallet_accounts (account_id, mode, created_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (account_id) DO NOTHING", (account_id, mode, time.time()))
            if self._account_mode(account_id) != mode:
                raise ModeMismatch(f"{account_id} is a {self._account_mode(account_id)} account")
            for kind in ("customer_sponsored", "customer_paid"):
                self._ledger_account(f"{account_id}:{kind}", mode, kind, account_id)
            self._ledger_account(REVENUE + ":" + mode, mode, "platform_revenue")
            self._ledger_account(GRANTS + ":" + mode, mode, "sponsor_grants")

    def _new_lot(self, account_id: str, mode: str, kind: str, amount: int, rail=None, ref=None) -> int:
        return self._conn.execute(
            "INSERT INTO funding_lots (account_id, mode, kind, rail_id, rail_ref, amount_micro, remaining_micro, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING lot_id",
            (account_id, mode, kind, rail, ref, amount, amount, time.time())).fetchone()["lot_id"]

    def grant_sponsored(self, account_id: str, amount: int, *, key: str, mode: str) -> bool:
        with self._tx():
            if self._account_mode(account_id) != mode:
                raise ModeMismatch(account_id)
            if self._conn.execute("SELECT 1 FROM ledger_transactions WHERE mode = %s AND idempotency_key = %s",
                                  (mode, key)).fetchone():
                return False
            lot = self._new_lot(account_id, mode, "sponsored", amount)
            self._post(mode, "grant", key, [(f"{account_id}:customer_sponsored", lot, amount),
                                            (GRANTS + ":" + mode, None, -amount)])
            return True

    def credit_payment(self, account_id: str, amount: int, *, rail: str, rail_ref: str, mode: str) -> bool:
        """A confirmed payment becomes one paid lot. A repeat of the same rail reference is a no-op (BILL-021)."""
        if amount <= 0:
            raise WalletError("payment amount must be positive")
        with self._tx():
            if self._account_mode(account_id) != mode:
                raise ModeMismatch(f"{account_id} is not a {mode} account")
            clearing = CLEARING.format(rail=rail) + ":" + mode
            self._ledger_account(clearing, mode, "rail_clearing")
            lot = self._conn.execute(
                "INSERT INTO funding_lots (account_id, mode, kind, rail_id, rail_ref, amount_micro, remaining_micro, created_at) "
                "VALUES (%s, %s, 'paid', %s, %s, %s, %s, %s) "
                "ON CONFLICT (rail_id, rail_ref) WHERE kind = 'paid' DO NOTHING RETURNING lot_id",
                (account_id, mode, rail, rail_ref, amount, amount, time.time())).fetchone()
            if lot is None:
                return False
            self._post(mode, "funding", f"funding:{rail}:{rail_ref}",
                       [(f"{account_id}:customer_paid", lot["lot_id"], amount), (clearing, None, -amount)])
            return True

    # --- the request lifecycle --------------------------------------------------

    def reserve(self, request_id: str, account_id: str, amount: int, *, mode: str) -> None:
        """Hold `amount` across the account's lots, sponsored first (Ledger.tla Reserve)."""
        if amount <= 0:
            raise WalletError("hold must be positive")
        with self._tx():
            if self._account_mode(account_id) != mode:
                raise ModeMismatch(f"{account_id} is not a {mode} account")
            lots = self._lock_lots(account_id)
            if self._conn.execute("SELECT 1 FROM paid_requests WHERE request_id = %s", (request_id,)).fetchone():
                raise WalletError(f"request {request_id} already exists")
            held = self._held_by_lot(account_id)
            plan, need = [], amount
            for lot in lots:
                free = lot["remaining_micro"] - held.get(lot["lot_id"], 0)
                take = min(free, need)
                if take > 0:
                    plan.append((lot["lot_id"], take))
                    need -= take
                if need == 0:
                    break
            if need:
                raise InsufficientFunds(f"{account_id}: {amount - need} of {amount} micro-USD available")
            self._conn.execute(
                "INSERT INTO paid_requests (request_id, account_id, mode, phase, hold_micro, created_at) "
                "VALUES (%s, %s, %s, 'held', %s, %s)", (request_id, account_id, mode, amount, time.time()))
            for lot_id, take in plan:
                self._conn.execute("INSERT INTO hold_allocations (request_id, lot_id, amount_micro) VALUES (%s, %s, %s)",
                                   (request_id, lot_id, take))

    def settle(self, request_id: str, charge: int) -> Settled | None:
        """Charge at most the hold, drawn from the allocation (Ledger.tla Settle).

        Returns None when the request is not held: a duplicate, late or released
        request changes nothing (TerminalStable).
        """
        with self._tx():
            # Lock order for every command on a request: the request row, then its
            # account's lots. A concurrent release waits here instead of racing.
            req = self._conn.execute(
                "SELECT account_id, mode, hold_micro FROM paid_requests "
                "WHERE request_id = %s AND phase = 'held' FOR UPDATE",
                (request_id,)).fetchone()
            if req is None:
                return None
            self._lock_lots(req["account_id"])
            amount = min(max(charge, 0), req["hold_micro"])
            excess = max(charge, 0) - amount
            allocs = self._conn.execute(
                """SELECT a.lot_id, a.amount_micro, l.kind FROM hold_allocations a
                   JOIN funding_lots l ON l.lot_id = a.lot_id WHERE a.request_id = %s
                   ORDER BY CASE l.kind WHEN 'sponsored' THEN 0 ELSE 1 END, a.lot_id""",
                (request_id,)).fetchall()
            lines, left = [], amount
            for a in allocs:
                take = min(a["amount_micro"], left)
                if take:
                    lines.append((f"{req['account_id']}:customer_{a['kind']}", a["lot_id"], -take))
                    self._conn.execute("UPDATE funding_lots SET remaining_micro = remaining_micro - %s WHERE lot_id = %s",
                                       (take, a["lot_id"]))
                    left -= take
            phase = "charged" if amount > 0 else "released"
            changed = self._conn.execute(
                "UPDATE paid_requests SET phase = %s, charge_micro = %s, excess_micro = %s, finished_at = %s "
                "WHERE request_id = %s AND phase = 'held'",
                (phase, amount, excess, time.time(), request_id)).rowcount
            if changed != 1:
                raise WalletError("request changed during settle")
            self._conn.execute("DELETE FROM hold_allocations WHERE request_id = %s", (request_id,))
            if amount:
                lines.append((REVENUE + ":" + req["mode"], None, amount))
                self._post(req["mode"], "charge", f"charge:{request_id}", lines, request_id=request_id)
            return Settled(charged=amount, excess=excess)

    def release(self, request_id: str) -> bool:
        """End a hold with no charge (Ledger.tla Release). False if it was not held."""
        with self._tx():
            req = self._conn.execute(
                "SELECT account_id FROM paid_requests WHERE request_id = %s AND phase = 'held' FOR UPDATE",
                (request_id,)).fetchone()
            if req is None:
                return False
            self._lock_lots(req["account_id"])  # same lock order as settle
            self._conn.execute(
                "UPDATE paid_requests SET phase = 'released', finished_at = %s WHERE request_id = %s",
                (time.time(), request_id))
            self._conn.execute("DELETE FROM hold_allocations WHERE request_id = %s", (request_id,))
            return True

    # --- reads ------------------------------------------------------------------

    def balances(self, account_id: str) -> dict:
        with self._tx():
            rows = self._conn.execute(
                """SELECT l.kind, SUM(l.remaining_micro) AS remaining,
                          COALESCE(SUM(h.held), 0) AS held
                   FROM funding_lots l
                   LEFT JOIN (SELECT lot_id, SUM(amount_micro) AS held FROM hold_allocations GROUP BY lot_id) h
                     ON h.lot_id = l.lot_id
                   WHERE l.account_id = %s GROUP BY l.kind""", (account_id,)).fetchall()
        by = {r["kind"]: (int(r["remaining"]), int(r["held"])) for r in rows}
        s_rem, s_held = by.get("sponsored", (0, 0))
        p_rem, p_held = by.get("paid", (0, 0))
        return {"sponsored": s_rem, "paid": p_rem, "held": s_held + p_held,
                "available": s_rem + p_rem - s_held - p_held, "refundable": p_rem - p_held}

    def lots(self, account_id: str) -> list[dict]:
        with self._tx():
            return self._conn.execute("SELECT * FROM funding_lots WHERE account_id = %s ORDER BY lot_id",
                                      (account_id,)).fetchall()

    def allocations(self, request_id: str) -> list[dict]:
        with self._tx():
            return self._conn.execute(
                """SELECT a.lot_id, a.amount_micro, l.kind, l.rail_ref FROM hold_allocations a
                   JOIN funding_lots l ON l.lot_id = a.lot_id WHERE a.request_id = %s ORDER BY a.lot_id""",
                (request_id,)).fetchall()

    def request_state(self, request_id: str) -> str | None:
        with self._tx():
            row = self._conn.execute("SELECT phase FROM paid_requests WHERE request_id = %s", (request_id,)).fetchone()
        return row["phase"] if row else None

    def postings_for_request(self, request_id: str) -> list[dict]:
        with self._tx():
            return self._conn.execute(
                """SELECT p.amount_micro, a.kind FROM postings p
                   JOIN ledger_transactions t ON t.txn_id = p.txn_id
                   JOIN ledger_accounts a ON a.ledger_account_id = p.ledger_account_id
                   WHERE t.request_id = %s ORDER BY p.posting_id""", (request_id,)).fetchall()

    def charges(self) -> int:
        with self._tx():
            return self._conn.execute("SELECT COUNT(*) AS n FROM ledger_transactions WHERE kind = 'charge'").fetchone()["n"]

    # --- checks (scheduled in production, asserted in tests) ---------------------

    def unbalanced_transactions(self) -> list[int]:
        with self._tx():
            rows = self._conn.execute(
                "SELECT txn_id FROM postings GROUP BY txn_id HAVING SUM(amount_micro) <> 0").fetchall()
        return [r["txn_id"] for r in rows]

    def cache_drift(self) -> list[int]:
        """Lots whose cached remaining_micro differs from the sum of their postings."""
        with self._tx():
            rows = self._conn.execute(
                """SELECT l.lot_id FROM funding_lots l
                   LEFT JOIN (SELECT lot_id, SUM(amount_micro) AS s FROM postings WHERE lot_id IS NOT NULL GROUP BY lot_id) p
                     ON p.lot_id = l.lot_id
                   WHERE l.remaining_micro <> COALESCE(p.s, 0)""").fetchall()
        return [r["lot_id"] for r in rows]

    def check_invariants(self) -> list[str]:
        """The Ledger.tla invariants, as SQL. Empty means all hold."""
        problems = [f"unbalanced txn {t}" for t in self.unbalanced_transactions()]
        problems += [f"cache drift on lot {lot}" for lot in self.cache_drift()]
        with self._tx():
            q = self._conn.execute
            problems += [f"overspent lot {r['lot_id']}" for r in q(
                """SELECT l.lot_id FROM funding_lots l JOIN hold_allocations a ON a.lot_id = l.lot_id
                   GROUP BY l.lot_id, l.remaining_micro HAVING SUM(a.amount_micro) > l.remaining_micro""")]
            problems += [f"hold mismatch {r['request_id']}" for r in q(
                """SELECT r.request_id FROM paid_requests r
                   LEFT JOIN (SELECT request_id, SUM(amount_micro) AS s FROM hold_allocations GROUP BY request_id) a
                     ON a.request_id = r.request_id
                   WHERE (r.phase = 'held' AND COALESCE(a.s, 0) <> r.hold_micro)
                      OR (r.phase <> 'held' AND a.s IS NOT NULL)""")]
            problems += [f"charge mismatch {r['request_id']}" for r in q(
                """SELECT r.request_id FROM paid_requests r
                   LEFT JOIN ledger_transactions t ON t.request_id = r.request_id AND t.kind = 'charge'
                   LEFT JOIN postings p ON p.txn_id = t.txn_id AND p.amount_micro > 0
                   GROUP BY r.request_id, r.charge_micro
                   HAVING COALESCE(SUM(p.amount_micro), 0) <> r.charge_micro""")]
            revenue = q("""SELECT COALESCE(SUM(p.amount_micro), 0) AS s FROM postings p
                           JOIN ledger_accounts a ON a.ledger_account_id = p.ledger_account_id
                           WHERE a.kind = 'platform_revenue'""").fetchone()["s"]
            charged = q("SELECT COALESCE(SUM(charge_micro), 0) AS s FROM paid_requests").fetchone()["s"]
            if revenue != charged:
                problems.append(f"books: revenue {revenue} != charges {charged}")
        return problems

    def _unbalanced_for_test(self, account_id: str, lot_id: int) -> None:
        """Write a one-sided transaction. The commit-time trigger must refuse it."""
        with self._tx():
            mode = self._account_mode(account_id)
            self._post(mode, "correction", "test-unbalanced", [(f"{account_id}:customer_paid", lot_id, 5)])

