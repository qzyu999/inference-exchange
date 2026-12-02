"""The rail contract (design §6.3, #321). A rail turns its own API into these types.

Amounts at this boundary are in the rail's minor unit (`rail_amount`) with a
currency. The adapter states its conversion to micro-USD; IE amounts inside
are always integer micro-USD.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class RailError(Exception):
    """The rail call failed. `definite` means the rail did not perform the effect."""

    def __init__(self, message: str, *, definite: bool):
        super().__init__(message)
        self.definite = definite


@dataclass(frozen=True)
class Checkout:
    rail_ref: str       # the rail's ID for this funding attempt
    url: str


@dataclass(frozen=True)
class RefundResult:
    rail_refund_ref: str
    status: str         # succeeded | failed | pending


@dataclass(frozen=True)
class RailEvent:
    """A verified event, normalised. `kind` decides the wallet effect."""
    rail_event_id: str
    kind: str           # funding_confirmed | funding_expired | dispute_opened | dispute_closed | ignored
    rail_ref: str | None = None          # checkout / payment reference
    payment_ref: str | None = None       # the money movement refunds and disputes refer to
    order_id: str | None = None
    rail_amount: int | None = None
    currency: str | None = None
    dispute_id: str | None = None
    dispute_won: bool | None = None
    raw_type: str = ""


class Rail(Protocol):
    rail_id: str

    def to_micro(self, rail_amount: int, currency: str) -> int: ...
    def from_micro(self, micro: int) -> int: ...
    def create_checkout(self, *, order_id: str, account_id: str, rail_amount: int,
                        currency: str) -> Checkout: ...
    def verify(self, payload: bytes, headers: dict) -> RailEvent: ...
    def parse(self, payload: bytes) -> RailEvent: ...  # a body verify() already accepted
    def refund(self, *, idempotency_key: str, payment_ref: str, rail_amount: int,
               ie_refund_id: str) -> RefundResult: ...
    def find_refund(self, *, payment_ref: str, ie_refund_id: str) -> RefundResult | None: ...
