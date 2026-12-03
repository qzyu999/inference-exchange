"""Payment routes (#297 slice 7): checkout, the rail webhook, refunds and orders.

All amounts are integer micro-USD and must be whole cents. A webhook route
returns 2xx once the event is stored, so a slow step never causes a
redelivery storm (design §8.3). Rail error text is never shown to a customer.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .context import current

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_REQUEST_MICRO = 1_000_000_000  # $1,000; the account balance cap applies too
MAX_WEBHOOK_BYTES = 1 << 20


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": code, "code": code}}, status_code=status)


def _payments():
    return current().payments


class FundingBody(BaseModel):
    amount_micro: int = Field(gt=0, le=MAX_REQUEST_MICRO)
    rail: str = "stripe"


class RefundBody(BaseModel):
    amount_micro: int = Field(gt=0, le=MAX_REQUEST_MICRO)


@router.post("/v1/billing/checkout")
async def create_checkout(body: FundingBody, request: Request):
    from .routes_auth import resolve_private_caller
    from .paid.payments import PaymentError
    from .paid.rails.base import RailError
    account_id = resolve_private_caller(request)
    pay = _payments()
    if pay is None:
        return _err(409, "payments_unavailable", "Payments need the PostgreSQL paid path and a configured rail.")
    pay.wallet.open_account(account_id, mode=pay.mode)
    try:
        order = pay.create_funding(account_id, body.amount_micro, rail=body.rail)
    except PaymentError as exc:
        return _err(400, "payment_refused", str(exc))
    except RailError:
        return _err(503, "rail_unavailable", "The payment provider is not available. Try again shortly.")
    return {"order_id": order.order_id, "checkout_url": order.checkout_url, "amount_micro": order.amount_micro,
            "mode": pay.mode}


@router.post("/v1/billing/webhooks/{rail_id}")
async def rail_webhook(rail_id: str, request: Request):
    """Public: authenticated by the rail's signature, not by an IE credential."""
    from .paid.payments import PaymentError
    pay = _payments()
    if pay is None or rail_id not in pay.rails:
        return _err(404, "not_found", "Unknown rail.")
    payload = await request.body()
    if len(payload) > MAX_WEBHOOK_BYTES:
        return _err(413, "payload_too_large", "Webhook body too large.")
    try:
        status = pay.receive(rail_id, payload, dict(request.headers))
    except PaymentError:
        logger.warning(f"Rejected {rail_id} webhook: signature check failed")
        return _err(400, "bad_signature", "Signature check failed.")
    return {"received": True, "status": status}


@router.get("/v1/billing/orders")
async def list_orders(request: Request):
    from .routes_auth import resolve_private_caller
    account_id = resolve_private_caller(request)
    pay = _payments()
    if pay is None:
        return {"orders": []}
    keep = ("order_id", "amount_micro", "status", "created_at", "rail_id")
    return {"orders": [{k: o[k] for k in keep} for o in pay.orders(account_id)]}


@router.post("/v1/billing/refunds")
async def request_refund(body: RefundBody, request: Request):
    """Refund unused paid credit to the payments that funded it (BILL-020)."""
    from .routes_auth import resolve_private_caller
    from .paid.payments import PaymentError
    from .paid.wallet import InsufficientFunds
    account_id = resolve_private_caller(request)
    pay = _payments()
    if pay is None:
        return _err(409, "payments_unavailable", "Payments need the PostgreSQL paid path and a configured rail.")
    try:
        refund = pay.request_refund(account_id, body.amount_micro)
    except InsufficientFunds:
        refundable = pay.wallet.balances(account_id)["refundable"]
        return _err(400, "not_refundable", f"At most {refundable} micro-USD of unused paid credit is refundable.")
    except PaymentError as exc:
        return _err(400, "refund_refused", str(exc))
    return {"refund_id": refund.refund_id, "amount_micro": refund.amount_micro, "phase": "pending"}


@router.get("/v1/billing/refunds/{refund_id}")
async def get_refund(refund_id: str, request: Request):
    from .routes_auth import resolve_private_caller
    account_id = resolve_private_caller(request)
    pay = _payments()
    found = pay.refund(refund_id) if pay is not None and len(refund_id) <= 64 else None
    if found is None or found["account_id"] != account_id:
        return _err(404, "not_found", "No such refund.")
    return {"refund_id": found["refund_id"], "amount_micro": found["amount_micro"], "phase": found["phase"],
            "parts": [{"amount_micro": p["amount_micro"], "phase": p["phase"]} for p in found["parts"]]}
