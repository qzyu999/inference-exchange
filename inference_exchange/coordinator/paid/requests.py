"""RequestService: the one owner of a paid request's lifecycle (design §4, §8).

It knows nothing about HTTP or providers. The route calls it at fixed points:

    admit     -> reserve the bound before any dispatch (BILL-015), or a refusal
    reroute   -> resize the hold for a retry on another route
    on_done   -> validate usage (BILL-017) and settle within the hold (BILL-016)
    on_client_gone -> charge the delivered lower bound (BILL-019)
    on_failure     -> release; record possible upstream cost (BILL-023)

Every outcome is one wallet transaction. Telemetry runs after it and cannot
change it (MUSE-054). A request that is already finished changes nothing, so a
late `Done`, a duplicate, a disconnect and the expiry worker can race safely.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass

from . import pricing
from .model import Rates, Usage
from .wallet import InsufficientFunds, Wallet, WalletError

SPONSORED_GRANT_KEY = "legacy-simulated-balance"
DEFAULT_DEADLINE_SECONDS = 300.0


@dataclass(frozen=True)
class Admitted:
    request_id: str
    hold: int
    input_bound: int
    max_tokens: int
    rates: Rates


@dataclass(frozen=True)
class Refused:
    """No hold exists. `status` and `code` are what the client gets."""
    status: int
    code: str
    message: str
    request_id: str | None = None
    receipt: dict | None = None


@dataclass(frozen=True)
class Outcome:
    """How a request ended. `usage` is the object the response reports (one usage source)."""
    phase: str  # charged | released | already_finished
    charge: int = 0
    excess: int = 0
    usage: Usage | None = None
    error: str | None = None


def body_hash(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def rates_of(provider) -> Rates:
    caps = provider.capabilities
    return Rates(input=str(caps.price_per_mtok_input), output=str(caps.price_per_mtok_output),
                 cache=str(caps.price_per_mtok_cache))


class RequestService:
    def __init__(self, wallet: Wallet, *, mode: str = "test",
                 deadline_seconds: float = DEFAULT_DEADLINE_SECONDS, legacy_balance=None):
        self.wallet = wallet
        self.mode = mode
        self.deadline_seconds = deadline_seconds
        # Returns an account's simulated alpha balance in micro-USD, or None.
        self._legacy_balance = legacy_balance

    # --- admission ---------------------------------------------------------------

    def ensure_account(self, account_id: str) -> None:
        """Open the wallet account. An alpha account's simulated balance becomes one
        sponsored grant, once (decision 0010: simulated credit is test mode)."""
        self.wallet.open_account(account_id, mode=self.mode)
        if self._legacy_balance is None:
            return
        balance = self._legacy_balance(account_id)
        if balance and balance > 0:
            self.wallet.grant_sponsored(account_id, balance, key=f"{SPONSORED_GRANT_KEY}:{account_id}",
                                        mode=self.mode)

    def replay(self, account_id: str, idempotency_key: str | None, body: dict | None) -> Refused | None:
        """The first outcome for a used key, or None. The route asks before it routes (BILL-026)."""
        if not idempotency_key:
            return None
        prior = self.wallet.find_by_key(account_id, idempotency_key)
        if prior is None:
            return None
        return self._replay(prior, body_hash(body) if body is not None else None)

    def admit(self, *, request_id: str, account_id: str, messages: list[dict], max_tokens: int,
              rates: Rates, idempotency_key: str | None = None, body: dict | None = None) -> Admitted | Refused:
        self.ensure_account(account_id)
        digest = body_hash(body) if body is not None else None
        replayed = self.replay(account_id, idempotency_key, body)
        if replayed is not None:
            return replayed
        input_bound = pricing.input_bound(messages)
        hold = pricing.bound(input_tokens=input_bound, max_tokens=max_tokens, rates=rates)
        try:
            self.wallet.reserve(request_id, account_id, hold, mode=self.mode,
                                idempotency_key=idempotency_key, body_hash=digest,
                                deadline_at=time.time() + self.deadline_seconds)
        except InsufficientFunds:
            return Refused(402, "insufficient_balance",
                           f"This request can cost up to ${hold / 1_000_000:.6f}. Add credits or lower max_tokens.")
        except WalletError as exc:
            if "idempotency" in str(exc) and idempotency_key:  # a concurrent retry won the key
                prior = self.wallet.find_by_key(account_id, idempotency_key)
                if prior is not None:
                    return self._replay(prior, digest)
            raise
        return Admitted(request_id, hold, input_bound, max_tokens, rates)

    def _replay(self, prior: dict, digest: str | None) -> Refused:
        """A retry with a used key returns the first outcome, never the completion (D14)."""
        rid = prior["request_id"]
        if digest is not None and prior["body_hash"] != digest:
            return Refused(422, "idempotency_key_reused",
                           "This Idempotency-Key was used with a different request body.", rid)
        code = {"held": "request_in_progress", "charged": "request_completed",
                "released": "request_released"}[prior["phase"]]
        message = {
            "request_in_progress": "The first request with this Idempotency-Key is still running.",
            "request_completed": "The first request with this Idempotency-Key completed. "
                                 "See the receipt or GET /v1/requests/{id}.",
            "request_released": "The first request with this Idempotency-Key ended without a charge. "
                                "Send a new key to try again.",
        }[code]
        return Refused(409, code, message.replace("{id}", rid), rid, self.wallet.receipt(rid))

    def reroute(self, admitted: Admitted, rates: Rates) -> Admitted | Refused:
        """A retry on a route with other rates. The hold changes in one step, or not at all."""
        hold = pricing.bound(input_tokens=admitted.input_bound, max_tokens=admitted.max_tokens, rates=rates)
        try:
            self.wallet.resize(admitted.request_id, hold)
        except InsufficientFunds:
            self.wallet.release(admitted.request_id)
            return Refused(402, "insufficient_balance", "Funds do not cover the fallback route.",
                           admitted.request_id)
        return Admitted(admitted.request_id, hold, admitted.input_bound, admitted.max_tokens, rates)

    # --- outcomes -----------------------------------------------------------------

    def on_done(self, admitted: Admitted, raw_usage: dict, *, provider: str | None = None) -> Outcome:
        """`provider` is the stable billing principal that served it (BILL-010); None for a vendor."""
        usage = pricing.parse_usage(raw_usage, max_tokens=admitted.max_tokens, input_bound=admitted.input_bound)
        if isinstance(usage, pricing.InvalidUsage):
            reason = f"upstream_usage_invalid:{usage.reason}"
            if self.wallet.release(admitted.request_id, reason=reason):
                return Outcome("released", error="upstream_usage_invalid")
            return Outcome("already_finished")
        bill = pricing.charge(usage, admitted.rates, admitted.hold)
        settled = self.wallet.settle(admitted.request_id, bill.amount, provider=provider, receipt={
            "prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens,
            "cached_tokens": usage.cached_tokens,
            "minimum_applied": pricing.raw_cost(usage, admitted.rates) < pricing.MIN_CHARGE_MICRO,
        })
        if settled is None:
            return Outcome("already_finished")
        return Outcome("charged", charge=settled.charged, excess=settled.excess + bill.excess, usage=usage)

    def on_client_gone(self, admitted: Admitted, delivered_deltas: int, *, provider: str | None = None) -> Outcome:
        """The client ended the stream: it pays the delivered lower bound (BILL-019)."""
        if delivered_deltas <= 0:
            return self.on_failure(admitted, "client_disconnected_before_output")
        amount = pricing.interrupted_charge(delivered_deltas=delivered_deltas, rates=admitted.rates,
                                            hold=admitted.hold)
        settled = self.wallet.settle(admitted.request_id, amount, provider=provider, receipt={
            "prompt_tokens": None, "completion_tokens": delivered_deltas, "interrupted": True,
        })
        if settled is None:
            return Outcome("already_finished")
        return Outcome("charged", charge=settled.charged)

    def on_failure(self, admitted: Admitted, reason: str, *, possible_upstream_cost: bool = False) -> Outcome:
        """A vendor, provider or IE fault: release the hold (BILL-019). A possible
        upstream cost becomes a reconciliation item (BILL-023)."""
        released = self.wallet.release(admitted.request_id,
                                       reason=reason if possible_upstream_cost else None)
        return Outcome("released" if released else "already_finished", error=reason)

    # --- reads ---------------------------------------------------------------------

    def lookup(self, request_id: str, account_id: str) -> dict | None:
        """Owner-scoped receipt (BILL-026). Another account sees nothing."""
        receipt = self.wallet.receipt(request_id)
        if receipt is None or receipt["account_id"] != account_id:
            return None
        return {
            "id": receipt["request_id"], "object": "ie.request", "phase": receipt["phase"],
            "mode": receipt["mode"], "hold_micro": receipt["hold_micro"],
            "charge_micro": receipt["charge_micro"], "usage": receipt["usage"],
            "error": receipt["error"], "created_at": receipt["created_at"],
            "finished_at": receipt["finished_at"],
        }
