"""Caps as settings (BILL-024). Values are integer micro-USD per mode; every change is audited.

| Limit                   | Meaning                                                    |
|-------------------------|------------------------------------------------------------|
| `vendor_daily_micro`    | What IE may owe one vendor per UTC day, including calls    |
|                         | still in flight at their full hold (formal/paid/VendorCap) |
| `account_balance_micro` | The most paid credit one account may hold                  |
| `absorbed_daily_micro`  | Cost IE takes on without a charge, across the platform     |

The vendor cap is checked and the attempt is recorded in one transaction,
serialized per vendor with an advisory lock (VendorCap.tla Admit).
"""

from __future__ import annotations

import time

from .wallet import Wallet

MICRO = 1_000_000
DEFAULTS = {
    "vendor_daily_micro": 10 * MICRO,
    "account_balance_micro": 20 * MICRO,
    "absorbed_daily_micro": 5 * MICRO,
}


class CapExceeded(Exception):
    def __init__(self, limit: str, message: str):
        super().__init__(message)
        self.limit = limit


def day_start(now: float | None = None) -> float:
    now = time.time() if now is None else now
    return float(int(now // 86400) * 86400)


class Limits:
    def __init__(self, wallet: Wallet):
        self.w = wallet

    def _q(self, sql, params=()):
        return self.w._conn.execute(sql, params)

    def get(self, name: str, mode: str) -> int:
        if name not in DEFAULTS:
            raise ValueError(f"unknown limit {name}")
        with self.w._tx():
            row = self._q("SELECT value_micro FROM limits WHERE name = %s AND mode = %s", (name, mode)).fetchone()
        return row["value_micro"] if row else DEFAULTS[name]

    def all(self, mode: str) -> dict[str, int]:
        return {name: self.get(name, mode) for name in DEFAULTS}

    def set(self, name: str, mode: str, value_micro: int, *, actor: str) -> None:
        if name not in DEFAULTS:
            raise ValueError(f"unknown limit {name}")
        if not isinstance(value_micro, int) or isinstance(value_micro, bool) or value_micro < 0:
            raise ValueError("a limit is a non-negative integer of micro-USD")
        with self.w._tx():
            old = self._q("SELECT value_micro FROM limits WHERE name = %s AND mode = %s FOR UPDATE",
                          (name, mode)).fetchone()
            self._q("INSERT INTO limits (name, mode, value_micro) VALUES (%s, %s, %s) "
                    "ON CONFLICT (name, mode) DO UPDATE SET value_micro = EXCLUDED.value_micro",
                    (name, mode, value_micro))
            self._q("INSERT INTO limit_changes (name, mode, old_micro, new_micro, actor, at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (name, mode, old["value_micro"] if old else DEFAULTS[name], value_micro, actor[:200], time.time()))

    def changes(self) -> list[dict]:
        with self.w._tx():
            return self._q("SELECT name, mode, old_micro, new_micro, actor, at FROM limit_changes ORDER BY id").fetchall()

    # --- vendor daily cap ----------------------------------------------------------

    def vendor_exposure(self, vendor_id: str, mode: str, *, now: float | None = None) -> int:
        """Worst-case cost owed to the vendor today: charges, plus the full hold of
        every attempt that is in flight or has an unresolved possible cost."""
        row = self._q(
            # An open item comes first: a charged interruption may still cost up to its hold.
            """SELECT COALESCE(SUM(CASE
                     WHEN i.status = 'open' THEN a.hold_micro
                     WHEN r.phase = 'charged' THEN r.charge_micro
                     WHEN r.phase = 'held' THEN a.hold_micro
                     ELSE 0 END), 0) AS exposure
               FROM attempts a
               JOIN paid_requests r ON r.request_id = a.request_id
               LEFT JOIN reconciliation_items i ON i.request_id = a.request_id
               WHERE a.supply = 'vendor' AND a.route_id = %s AND r.mode = %s AND a.created_at >= %s
                 AND (a.result IS NULL OR a.result NOT LIKE 'rejected%%')""",
            (vendor_id, mode, day_start(now))).fetchone()
        return int(row["exposure"])

    def admit_vendor_attempt(self, request_id: str, vendor_id: str, hold_micro: int, *, mode: str) -> int:
        """Check the cap and record the attempt in one step. Returns the attempt number."""
        with self.w._tx():
            self._q("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"vendor-cap:{mode}:{vendor_id}",))
            cap = self.get("vendor_daily_micro", mode)
            exposure = self.vendor_exposure(vendor_id, mode)
            if exposure + hold_micro > cap:
                raise CapExceeded("vendor_daily_micro",
                                  "The daily spend cap for this upstream is reached. Try again later.")
            return self.w.begin_attempt(request_id, supply="vendor", route_id=vendor_id, hold_micro=hold_micro)

    # --- account balance cap -----------------------------------------------------------

    def payment_allowed(self, account_id: str, amount_micro: int, *, mode: str) -> bool:
        """Paid credit + every open checkout + this one stays within the cap (BILL-024).

        Call inside the transaction that records the new order: the advisory lock
        serializes two checkouts for one account, so they cannot both pass.
        """
        with self.w._tx():
            self._q("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"balance-cap:{mode}:{account_id}",))
            paid = self._q("SELECT COALESCE(SUM(remaining_micro), 0) AS s FROM funding_lots "
                           "WHERE account_id = %s AND kind = 'paid'", (account_id,)).fetchone()["s"]
            pending = self._q("SELECT COALESCE(SUM(amount_micro), 0) AS s FROM funding_orders "
                              "WHERE account_id = %s AND status IN ('created', 'open')",
                              (account_id,)).fetchone()["s"]
            return int(paid) + int(pending) + amount_micro <= self.get("account_balance_micro", mode)

    # --- absorbed-cost cap (platform-wide) -----------------------------------------------

    def absorbed_today(self, mode: str, *, now: float | None = None) -> int:
        with self.w._tx():
            return int(self._q("SELECT COALESCE(SUM(amount_micro), 0) AS s FROM absorbed_costs "
                               "WHERE mode = %s AND at >= %s", (mode, day_start(now))).fetchone()["s"])

    def absorb(self, amount_micro: int, *, mode: str, request_id: str | None = None,
               reason: str = "absorbed") -> bool:
        """Record cost IE absorbs. False when it would pass the cap; then nothing is recorded."""
        if amount_micro <= 0:
            return True
        with self.w._tx():
            self._q("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"absorbed:{mode}",))
            if self.absorbed_today(mode) + amount_micro > self.get("absorbed_daily_micro", mode):
                return False
            self._q("INSERT INTO absorbed_costs (mode, amount_micro, request_id, reason, at) "
                    "VALUES (%s, %s, %s, %s, %s)", (mode, amount_micro, request_id, reason[:200], time.time()))
            return True

    def absorbed_room(self, mode: str) -> int:
        return max(0, self.get("absorbed_daily_micro", mode) - self.absorbed_today(mode))
