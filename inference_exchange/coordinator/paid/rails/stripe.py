"""Stripe Checkout and Refunds (design §6.3). USD only; 1 cent = 10,000 micro-USD.

- Webhooks: `Stripe-Signature` is checked with HMAC-SHA256 over `"{t}.{body}"`
  and a 5-minute tolerance, as Stripe documents. A bad signature is refused.
- Every create call sends an `Idempotency-Key`. Stripe keeps keys for 24 hours,
  so a refund retry first looks for a refund carrying IE's refund part ID in
  its metadata (formal/paid/Refunds.tla SendRefund).
- Error text from Stripe is never shown to a customer.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import httpx

from .base import Checkout, RailError, RailEvent, RefundResult

MICRO_PER_CENT = 10_000
SIGNATURE_TOLERANCE = 300
DEFAULT_BASE = "https://api.stripe.com"


class StripeRail:
    rail_id = "stripe"

    def __init__(self, *, api_key: str, webhook_secret: str, base_url: str = DEFAULT_BASE,
                 success_url: str = "https://example.invalid/billing?paid=1",
                 cancel_url: str = "https://example.invalid/billing?cancelled=1", timeout: float = 20.0):
        self._key = api_key
        self.webhook_secret = webhook_secret
        self._base = base_url.rstrip("/")
        self._success, self._cancel = success_url, cancel_url
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"StripeRail({self._base!r})"

    # --- units -------------------------------------------------------------------

    def to_micro(self, rail_amount: int, currency: str) -> int:
        if currency.lower() != "usd":
            raise RailError(f"unsupported currency {currency}", definite=True)
        return rail_amount * MICRO_PER_CENT

    def from_micro(self, micro: int) -> int:
        """Round down to whole cents (D3); callers keep the remainder as credit."""
        return micro // MICRO_PER_CENT

    # --- HTTP ----------------------------------------------------------------------

    def _post(self, path: str, form: dict, *, idempotency_key: str) -> dict:
        try:
            r = httpx.post(self._base + path, data=form, timeout=self._timeout, headers={
                "authorization": f"Bearer {self._key}", "idempotency-key": idempotency_key})
        except httpx.ConnectError as exc:
            raise RailError("stripe_unreachable", definite=True) from exc
        except httpx.HTTPError as exc:
            raise RailError("stripe_transport_error", definite=False) from exc
        if r.status_code >= 500 or r.status_code == 429:
            raise RailError(f"stripe_http_{r.status_code}", definite=False)  # it may have acted
        if r.status_code >= 400:
            raise RailError(f"stripe_http_{r.status_code}", definite=True)
        return r.json()

    def _get(self, path: str, params: dict) -> dict:
        try:
            r = httpx.get(self._base + path, params=params, timeout=self._timeout,
                          headers={"authorization": f"Bearer {self._key}"})
        except httpx.HTTPError as exc:
            raise RailError("stripe_transport_error", definite=False) from exc
        if r.status_code >= 400:
            raise RailError(f"stripe_http_{r.status_code}", definite=r.status_code < 500)
        return r.json()

    # --- funding -------------------------------------------------------------------

    def create_checkout(self, *, order_id: str, account_id: str, rail_amount: int, currency: str) -> Checkout:
        s = self._post("/v1/checkout/sessions", {
            "mode": "payment",
            "client_reference_id": order_id,
            "metadata[ie_order_id]": order_id,
            "metadata[ie_account_id]": account_id,
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": currency,
            "line_items[0][price_data][unit_amount]": str(rail_amount),
            "line_items[0][price_data][product_data][name]": "Inference Exchange credit",
            "success_url": self._success,
            "cancel_url": self._cancel,
        }, idempotency_key=f"checkout:{order_id}")
        return Checkout(rail_ref=s["id"], url=s["url"])

    # --- webhooks ------------------------------------------------------------------

    def verify(self, payload: bytes, headers: dict) -> RailEvent:
        header = {k.lower(): v for k, v in headers.items()}.get("stripe-signature", "")
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        try:
            ts = int(parts.get("t", ""))
        except ValueError:
            raise RailError("bad signature", definite=True) from None
        expected = hmac.new(self.webhook_secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
        given = [v for k, v in (p.split("=", 1) for p in header.split(",") if "=" in p) if k == "v1"]
        if not any(hmac.compare_digest(expected, g) for g in given):
            raise RailError("bad signature", definite=True)
        if abs(time.time() - ts) > SIGNATURE_TOLERANCE:
            raise RailError("bad signature: timestamp outside tolerance", definite=True)
        return self.parse(payload)

    def parse(self, payload: bytes) -> RailEvent:
        """Normalise an event body. Call only on a body that `verify` accepted."""
        event = json.loads(payload)
        obj = event["data"]["object"]
        kind, t = "ignored", event["type"]
        if t in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            kind = "funding_confirmed" if obj.get("payment_status") == "paid" else "ignored"
        elif t in ("checkout.session.expired", "checkout.session.async_payment_failed"):
            kind = "funding_expired"
        elif t == "charge.dispute.created":
            kind = "dispute_opened"
        elif t == "charge.dispute.closed":
            kind = "dispute_closed"
        return RailEvent(
            rail_event_id=event["id"], kind=kind, raw_type=t,
            rail_ref=obj.get("id") if obj.get("object") == "checkout.session" else None,
            payment_ref=obj.get("payment_intent"),
            order_id=(obj.get("metadata") or {}).get("ie_order_id") or obj.get("client_reference_id"),
            rail_amount=obj.get("amount_total") if obj.get("object") == "checkout.session" else obj.get("amount"),
            currency=obj.get("currency"),
            dispute_id=obj.get("id") if obj.get("object") == "dispute" else None,
            dispute_won=(obj.get("status") == "won") if t == "charge.dispute.closed" else None,
        )

    # --- refunds ---------------------------------------------------------------------

    def refund(self, *, idempotency_key: str, payment_ref: str, rail_amount: int, ie_refund_id: str) -> RefundResult:
        r = self._post("/v1/refunds", {"payment_intent": payment_ref, "amount": str(rail_amount),
                                       "metadata[ie_refund_id]": ie_refund_id},
                       idempotency_key=idempotency_key)
        return RefundResult(rail_refund_ref=r["id"], status=r["status"])

    def find_refund(self, *, payment_ref: str, ie_refund_id: str) -> RefundResult | None:
        data = self._get("/v1/refunds", {"payment_intent": payment_ref, "limit": "100"})
        for r in data.get("data", []):
            if (r.get("metadata") or {}).get("ie_refund_id") == ie_refund_id:
                return RefundResult(rail_refund_ref=r["id"], status=r["status"])
        return None
