"""PaymentService: funding, the rail inbox, refunds through the outbox, and disputes.

Each step is one PostgreSQL transaction that holds the account's lot rows, and
one step of formal/paid/Refunds.tla:

| Method            | Refunds.tla           | Guard                                         |
|-------------------|-----------------------|-----------------------------------------------|
| `receive`         | (inbox)               | PRIMARY KEY (rail_id, rail_event_id)          |
| funding confirmed | TopUp                 | order matches amount and currency; one lot per payment |
| `request_refund`  | HoldRefund            | free paid credit; account not blocked         |
| `run_outbox`      | SendRefund, RecordSend| look up by IE refund ID before any retry      |
| refund result     | FinishRefund          | compare-and-set on the part's phase           |
| dispute opened    | DisputeOpen           | hold the free part; a shortfall blocks        |
| dispute closed    | DisputeWon/DisputeLost| compare-and-set on the dispute's status       |

No external call happens inside a transaction. A rail event is stored before it
is processed, so a slow or failed step never causes a lost payment.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass

from .limits import Limits
from .rails.base import RailError
from .wallet import InsufficientFunds, Wallet

OUTBOX_MAX_ATTEMPTS = 10
OUTBOX_BACKOFF = 30.0
# A stored event still 'received' after this long was left by a stopped process.
RECEIVED_STALE_SECONDS = 60.0


class PaymentError(Exception):
    pass


@dataclass(frozen=True)
class FundingOrder:
    order_id: str
    rail_ref: str
    checkout_url: str
    amount_micro: int


@dataclass(frozen=True)
class RefundRequest:
    refund_id: str
    amount_micro: int


class PaymentService:
    def __init__(self, wallet: Wallet, rails: dict, *, mode: str = "test"):
        self.wallet = wallet
        self.rails = rails
        self.mode = mode
        self.limits = Limits(wallet)

    def _q(self, sql, params=()):
        return self.wallet._conn.execute(sql, params)

    # --- funding -----------------------------------------------------------------

    def create_funding(self, account_id: str, amount_micro: int, *, rail: str) -> FundingOrder:
        r = self.rails.get(rail)
        if r is None:
            raise PaymentError(f"unknown rail {rail}")
        if amount_micro <= 0 or amount_micro % 10_000:
            raise PaymentError("amount must be a positive whole number of cents")
        if self.admission_blocked(account_id):
            raise PaymentError("account is blocked by an open payment dispute")
        order_id = "ord_" + secrets.token_hex(12)
        rail_amount = r.from_micro(amount_micro)
        with self.wallet._tx():
            # The check and the new order commit together, so open checkouts reserve cap headroom.
            if not self.limits.payment_allowed(account_id, amount_micro, mode=self.mode):
                raise PaymentError("this payment would pass the account balance cap")
            self._q("INSERT INTO funding_orders (order_id, account_id, mode, rail_id, amount_micro, rail_amount, "
                    "currency, created_at) VALUES (%s, %s, %s, %s, %s, %s, 'usd', %s)",
                    (order_id, account_id, self.mode, rail, amount_micro, rail_amount, time.time()))
        # The rail call is outside the transaction. A retry uses the same idempotency key.
        checkout = r.create_checkout(order_id=order_id, account_id=account_id, rail_amount=rail_amount, currency="usd")
        with self.wallet._tx():
            self._q("UPDATE funding_orders SET rail_ref = %s, status = 'open' WHERE order_id = %s",
                    (checkout.rail_ref, order_id))
        return FundingOrder(order_id, checkout.rail_ref, checkout.url, amount_micro)

    def order(self, order_id: str) -> dict | None:
        with self.wallet._tx():
            return self._q("SELECT * FROM funding_orders WHERE order_id = %s", (order_id,)).fetchone()

    def orders(self, account_id: str) -> list[dict]:
        with self.wallet._tx():
            return self._q("SELECT * FROM funding_orders WHERE account_id = %s ORDER BY created_at",
                           (account_id,)).fetchall()

    # --- the inbox -------------------------------------------------------------------

    def receive(self, rail_id: str, payload: bytes, headers: dict) -> str:
        """Verify, store, then process one rail event. Returns its inbox status.

        A bad signature raises and stores nothing. A duplicate returns "duplicate".
        """
        rail = self.rails.get(rail_id)
        if rail is None:
            raise PaymentError(f"unknown rail {rail_id}")
        try:
            event = rail.verify(payload, headers)
        except RailError as exc:
            raise PaymentError(str(exc)) from exc
        with self.wallet._tx():
            inserted = self._q(
                "INSERT INTO rail_events (rail_id, rail_event_id, type, payload, status, received_at) "
                "VALUES (%s, %s, %s, %s, 'received', %s) ON CONFLICT DO NOTHING RETURNING rail_event_id",
                (rail_id, event.rail_event_id, event.raw_type, payload.decode("utf-8", "replace"), time.time())).fetchone()
        if inserted is None:
            return "duplicate"
        return self._process(rail_id, event)

    def _finish_event(self, rail_id: str, event_id: str, status: str) -> str:
        self._q("UPDATE rail_events SET status = %s, processed_at = %s WHERE rail_id = %s AND rail_event_id = %s",
                (status, time.time(), rail_id, event_id))
        return status

    def _process(self, rail_id: str, event) -> str:
        handler = {
            "funding_confirmed": self._on_funding_confirmed,
            "funding_expired": self._on_funding_expired,
            "dispute_opened": self._on_dispute_opened,
            "dispute_closed": self._on_dispute_closed,
        }.get(event.kind)
        with self.wallet._tx():
            status = handler(rail_id, event) if handler else "ignored"
            return self._finish_event(rail_id, event.rail_event_id, status)

    def replay_pending(self, *, stale_after: float = RECEIVED_STALE_SECONDS, limit: int = 100) -> int:
        """Process stored events that have no result yet. Returns how many reached one.

        - `deferred`: arrived before the event it depends on.
        - `received` and older than `stale_after`: stored, but the process stopped
          before processing it. The rail's retry is answered "duplicate", so only
          this loop can finish it. The handlers are idempotent, so a second run
          of an event that did finish changes nothing.
        """
        with self.wallet._tx():
            rows = self._q("SELECT rail_id, payload FROM rail_events "
                           "WHERE status = 'deferred' OR (status = 'received' AND received_at <= %s) "
                           "ORDER BY received_at LIMIT %s", (time.time() - stale_after, limit)).fetchall()
        done = 0
        for row in rows:
            # Verified when it arrived; the stored body is parsed, not re-verified.
            event = self.rails[row["rail_id"]].parse(row["payload"].encode())
            if self._process(row["rail_id"], event) != "deferred":
                done += 1
        return done

    def replay_deferred(self) -> int:
        return self.replay_pending()

    def _on_funding_confirmed(self, rail_id: str, event) -> str:
        order = self._q("SELECT * FROM funding_orders WHERE order_id = %s AND rail_id = %s FOR UPDATE",
                        (event.order_id, rail_id)).fetchone()
        if order is None or order["rail_ref"] != event.rail_ref:
            return "needs_review"  # a payment IE did not ask for: an operator decides
        if order["status"] == "paid":
            return "processed"     # the same payment, described by another event
        rail = self.rails[rail_id]
        try:
            micro = rail.to_micro(event.rail_amount or 0, event.currency or "")
        except RailError:
            micro = None
        if micro != order["amount_micro"]:
            self._q("UPDATE funding_orders SET status = 'needs_review' WHERE order_id = %s", (order["order_id"],))
            return "needs_review"  # under- or over-payment is held for review, not credited (D19)
        # credit_payment is a no-op for a rail reference it already credited (BILL-021).
        self.wallet.credit_payment(order["account_id"], micro, rail=rail_id, rail_ref=event.rail_ref,
                                   mode=order["mode"], payment_ref=event.payment_ref)
        self._q("UPDATE funding_orders SET status = 'paid' WHERE order_id = %s", (order["order_id"],))
        return "processed"

    def _on_funding_expired(self, rail_id: str, event) -> str:
        self._q("UPDATE funding_orders SET status = 'expired' WHERE order_id = %s AND rail_id = %s "
                "AND status IN ('created', 'open')", (event.order_id, rail_id))
        return "processed"

    # --- refunds (BILL-020, BILL-022) ------------------------------------------------------

    def request_refund(self, account_id: str, amount_micro: int) -> RefundRequest:
        """Hold free paid credit and queue one outbox row per lot, in one transaction."""
        if amount_micro <= 0:
            raise PaymentError("refund amount must be positive")
        if self.admission_blocked(account_id):
            raise PaymentError("account is blocked by an open payment dispute")
        refund_id = "rfd_" + secrets.token_hex(12)
        with self.wallet._tx():
            lots = self._q(
                """SELECT lot_id, rail_id, payment_ref, remaining_micro FROM funding_lots
                   WHERE account_id = %s AND kind = 'paid' AND remaining_micro > 0
                   ORDER BY lot_id DESC FOR UPDATE""", (account_id,)).fetchall()  # newest payment first
            held = self.wallet._held_by_lot(account_id)
            plan, need = [], amount_micro
            for lot in lots:
                rail = self.rails.get(lot["rail_id"])
                if rail is None or not lot["payment_ref"]:
                    continue
                free = lot["remaining_micro"] - held.get(lot["lot_id"], 0)
                take = min(free, need)
                take -= take % 10_000  # whole cents on the rail (D3)
                if take > 0:
                    plan.append((lot, take))
                    need -= take
                if need == 0:
                    break
            if need:
                raise InsufficientFunds(f"{account_id}: only {amount_micro - need} micro-USD is refundable")
            self._q("INSERT INTO refunds (refund_id, account_id, mode, amount_micro, phase, created_at) "
                    "VALUES (%s, %s, %s, %s, 'pending', %s)", (refund_id, account_id, self.mode, amount_micro, time.time()))
            for lot, take in plan:
                rail = self.rails[lot["rail_id"]]
                self._q("INSERT INTO refund_parts (refund_id, lot_id, amount_micro, rail_amount) VALUES (%s, %s, %s, %s)",
                        (refund_id, lot["lot_id"], take, rail.from_micro(take)))
                self._q("INSERT INTO lot_reservations (owner, lot_id, amount_micro) VALUES (%s, %s, %s)",
                        (f"refund:{refund_id}", lot["lot_id"], take))
                self._q("INSERT INTO outbox (kind, key, payload, next_at) VALUES ('refund_part', %s, %s, %s)",
                        (f"{refund_id}:{lot['lot_id']}",
                         json.dumps({"refund_id": refund_id, "lot_id": lot["lot_id"], "rail_id": lot["rail_id"],
                                     "payment_ref": lot["payment_ref"], "rail_amount": rail.from_micro(take)}),
                         time.time()))
        return RefundRequest(refund_id, amount_micro)

    def run_outbox(self, *, now: float | None = None, limit: int = 50) -> int:
        """Send due outbox rows. Safe to run on many replicas (SKIP LOCKED) and after a crash."""
        now = time.time() if now is None else now
        with self.wallet._tx():
            rows = self._q("SELECT id, key, payload, attempts FROM outbox WHERE status = 'queued' AND next_at <= %s "
                           "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED", (now, limit)).fetchall()
            # Claim them: push next_at forward so another worker skips them while this one runs.
            for row in rows:
                self._q("UPDATE outbox SET attempts = attempts + 1, next_at = %s WHERE id = %s",
                        (now + OUTBOX_BACKOFF * (2 ** min(row["attempts"], 6)), row["id"]))
        sent = 0
        for row in rows:
            job = json.loads(row["payload"])
            rail = self.rails[job["rail_id"]]
            ie_id = row["key"]
            try:
                # A retry may follow a lost reply after the key expired: look first (Refunds.tla SendRefund).
                result = rail.find_refund(payment_ref=job["payment_ref"], ie_refund_id=ie_id) if row["attempts"] else None
                if result is None:
                    result = rail.refund(idempotency_key=f"refund:{ie_id}", payment_ref=job["payment_ref"],
                                         rail_amount=job["rail_amount"], ie_refund_id=ie_id)
            except RailError as exc:
                with self.wallet._tx():
                    stuck = row["attempts"] + 1 >= OUTBOX_MAX_ATTEMPTS
                    self._q("UPDATE outbox SET last_error = %s, status = %s WHERE id = %s",
                            (str(exc)[:200], "stuck" if stuck else "queued", row["id"]))
                continue
            if result.status not in ("succeeded", "failed"):
                continue  # pending at the rail: the webhook or the next poll finishes it
            self._finish_part(job["refund_id"], job["lot_id"], result.status, result.rail_refund_ref, outbox_id=row["id"])
            sent += 1
        return sent

    def _finish_part(self, refund_id: str, lot_id: int, status: str, rail_ref: str, *, outbox_id: int) -> None:
        """Refunds.tla FinishRefund for one part. A repeat changes nothing."""
        with self.wallet._tx():
            ref = self._q("SELECT account_id, mode FROM refunds WHERE refund_id = %s FOR UPDATE", (refund_id,)).fetchone()
            self.wallet._lock_lots(ref["account_id"])
            part = self._q("UPDATE refund_parts SET phase = %s, rail_refund_ref = %s "
                           "WHERE refund_id = %s AND lot_id = %s AND phase = 'pending' RETURNING amount_micro",
                           (status, rail_ref, refund_id, lot_id)).fetchone()
            self._q("UPDATE outbox SET status = 'done' WHERE id = %s", (outbox_id,))
            if part is None:
                return
            self._q("DELETE FROM lot_reservations WHERE owner = %s AND lot_id = %s", (f"refund:{refund_id}", lot_id))
            if status == "succeeded":
                amount = part["amount_micro"]
                self._q("UPDATE funding_lots SET remaining_micro = remaining_micro - %s WHERE lot_id = %s", (amount, lot_id))
                lot = self._q("SELECT rail_id FROM funding_lots WHERE lot_id = %s", (lot_id,)).fetchone()
                clearing = f"rail:{lot['rail_id']}:{ref['mode']}"
                self.wallet._post(ref["mode"], "refund", f"refund:{refund_id}:{lot_id}",
                                  [(f"{ref['account_id']}:customer_paid", lot_id, -amount), (clearing, None, amount)])
            left = self._q("SELECT phase FROM refund_parts WHERE refund_id = %s", (refund_id,)).fetchall()
            phases = {p["phase"] for p in left}
            if "pending" not in phases:
                # Any part that moved money makes the refund a success for that amount.
                final = "failed" if phases == {"failed"} else "succeeded"
                self._q("UPDATE refunds SET phase = %s, finished_at = %s WHERE refund_id = %s AND phase = 'pending'",
                        (final, time.time(), refund_id))

    def refund(self, refund_id: str) -> dict | None:
        with self.wallet._tx():
            row = self._q("SELECT * FROM refunds WHERE refund_id = %s", (refund_id,)).fetchone()
            if row is None:
                return None
            parts = self._q("""SELECT p.lot_id, p.amount_micro, p.phase, l.rail_ref FROM refund_parts p
                               JOIN funding_lots l ON l.lot_id = p.lot_id WHERE p.refund_id = %s ORDER BY p.lot_id""",
                            (refund_id,)).fetchall()
        return {**dict(row), "parts": [dict(p) for p in parts]}

    # --- disputes (D19) -------------------------------------------------------------------

    def _lot_for_payment(self, rail_id: str, payment_ref: str) -> dict | None:
        return self._q("SELECT * FROM funding_lots WHERE rail_id = %s AND payment_ref = %s", (rail_id, payment_ref)).fetchone()

    def _on_dispute_opened(self, rail_id: str, event) -> str:
        lot = self._lot_for_payment(rail_id, event.payment_ref)
        if lot is None:
            return "needs_review"
        if self._q("SELECT 1 FROM disputes WHERE dispute_id = %s", (event.dispute_id,)).fetchone():
            return "processed"
        self.wallet._lock_lots(lot["account_id"])
        amount = self.rails[rail_id].to_micro(event.rail_amount, event.currency)
        free = lot["remaining_micro"] - self.wallet._held_by_lot(lot["account_id"]).get(lot["lot_id"], 0)
        held = min(amount, max(free, 0))
        self._q("""INSERT INTO disputes (dispute_id, rail_id, account_id, mode, lot_id, amount_micro, held_micro,
                                         shortfall_micro, status, opened_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open', %s)""",
                (event.dispute_id, rail_id, lot["account_id"], lot["mode"], lot["lot_id"], amount, held,
                 amount - held, time.time()))
        if held:
            self._q("INSERT INTO lot_reservations (owner, lot_id, amount_micro) VALUES (%s, %s, %s)",
                    (f"dispute:{event.dispute_id}", lot["lot_id"], held))
        return "processed"

    def _on_dispute_closed(self, rail_id: str, event) -> str:
        d = self._q("SELECT * FROM disputes WHERE dispute_id = %s FOR UPDATE", (event.dispute_id,)).fetchone()
        if d is None:
            return "deferred"  # the opening event has not arrived yet
        if d["status"] != "open":
            return "processed"  # a duplicate close changes nothing
        self.wallet._lock_lots(d["account_id"])
        self._q("DELETE FROM lot_reservations WHERE owner = %s", (f"dispute:{d['dispute_id']}",))
        if event.dispute_won:
            self._q("UPDATE disputes SET status = 'won', closed_at = %s WHERE dispute_id = %s",
                    (time.time(), d["dispute_id"]))
            return "processed"
        if d["held_micro"]:
            self._q("UPDATE funding_lots SET remaining_micro = remaining_micro - %s WHERE lot_id = %s",
                    (d["held_micro"], d["lot_id"]))
            self.wallet._post(d["mode"], "dispute", f"dispute:{d['dispute_id']}",
                              [(f"{d['account_id']}:customer_paid", d["lot_id"], -d["held_micro"]),
                               (f"rail:{rail_id}:{d['mode']}", None, d["held_micro"])])
        self._q("UPDATE disputes SET status = 'lost', closed_at = %s WHERE dispute_id = %s",
                (time.time(), d["dispute_id"]))
        return "processed"

    def shortfall(self, account_id: str) -> int:
        """Credit a dispute took that was already spent: IE's loss. A won dispute has none."""
        with self.wallet._tx():
            return int(self._q("SELECT COALESCE(SUM(shortfall_micro), 0) AS s FROM disputes "
                               "WHERE account_id = %s AND status IN ('open', 'lost')", (account_id,)).fetchone()["s"])

    def admission_blocked(self, account_id: str) -> bool:
        """Refunds.tla BlockedWhenShort: a dispute on spent credit stops paid admission."""
        return self.shortfall(account_id) > 0

