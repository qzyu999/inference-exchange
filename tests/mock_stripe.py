"""A mock of the Stripe API subset IE uses, as a real HTTP server (decision 0010: test mode).

It follows Stripe's documented contract closely enough to test IE's side:
- form-encoded POST bodies and `Authorization: Bearer sk_test_...`;
- `Idempotency-Key`: the same key returns the first response, for a window
  that tests can end early (`expire_idempotency_keys`);
- `Stripe-Signature: t=<ts>,v1=<hex hmac-sha256 of "ts.payload">` on webhooks;
- objects: checkout.sessions, refunds (with `metadata[ie_refund_id]` search).

It does not move money. A test drives it: `complete_checkout`, `fail_refund`,
`open_dispute`, and `deliver` sends a signed event to IE's webhook URL.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from urllib.parse import parse_qsl

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from mock_vendor import free_port


def sign(payload: bytes, secret: str, ts: int | None = None) -> str:
    ts = int(time.time()) if ts is None else ts
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


class MockStripe:
    def __init__(self, *, api_key="sk_test_mock", webhook_secret="whsec_mock"):
        self.api_key = api_key
        self.webhook_secret = webhook_secret
        self.sessions: dict[str, dict] = {}
        self.payment_intents: dict[str, dict] = {}
        self.refunds: dict[str, dict] = {}
        self.idempotency: dict[str, dict] = {}
        self.refund_calls = 0          # POST /v1/refunds requests received
        self.refunds_created = 0       # refunds that actually moved money
        self.fail_next_refund_response = False  # make the refund but lose the HTTP reply
        self.refund_outcome = "succeeded"
        self.down = False
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._server = uvicorn.Server(uvicorn.Config(self._app(), host="127.0.0.1", port=self.port,
                                                     log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    # --- lifecycle --------------------------------------------------------------

    def start(self) -> "MockStripe":
        self._thread.start()
        deadline = time.time() + 10
        while not self._server.started and time.time() < deadline:
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)

    def expire_idempotency_keys(self) -> None:
        """Stripe keeps keys for 24 hours. Tests end the window at once."""
        self.idempotency.clear()

    # --- test controls ------------------------------------------------------------

    def event(self, type_: str, obj: dict, *, event_id: str | None = None) -> dict:
        return {"id": event_id or "evt_" + secrets.token_hex(8), "object": "event", "type": type_,
                "created": int(time.time()), "livemode": False, "data": {"object": obj}}

    def complete_checkout(self, session_id: str, *, amount_total: int | None = None,
                          currency: str | None = None) -> dict:
        s = self.sessions[session_id]
        pi = "pi_" + secrets.token_hex(8)
        self.payment_intents[pi] = {"id": pi, "amount": amount_total or s["amount_total"], "currency": s["currency"]}
        s.update(status="complete", payment_status="paid", payment_intent=pi)
        if amount_total is not None:
            s["amount_total"] = amount_total
        if currency is not None:
            s["currency"] = currency
        return self.event("checkout.session.completed", dict(s))

    def expire_checkout(self, session_id: str) -> dict:
        s = self.sessions[session_id]
        s.update(status="expired", payment_status="unpaid")
        return self.event("checkout.session.expired", dict(s))

    def open_dispute(self, payment_intent: str, amount: int) -> dict:
        return self.event("charge.dispute.created", {"id": "dp_" + secrets.token_hex(8), "object": "dispute",
                                                     "payment_intent": payment_intent, "amount": amount,
                                                     "currency": "usd", "status": "needs_response"})

    def close_dispute(self, dispute: dict, *, won: bool) -> dict:
        obj = dict(dispute["data"]["object"], status="won" if won else "lost")
        return self.event("charge.dispute.closed", obj)

    def deliver(self, url: str, event: dict, *, secret: str | None = None, ts: int | None = None) -> httpx.Response:
        payload = json.dumps(event).encode()
        return httpx.post(url, content=payload, timeout=10, headers={
            "content-type": "application/json",
            "stripe-signature": sign(payload, secret or self.webhook_secret, ts)})

    # --- the API ------------------------------------------------------------------

    def _app(self) -> FastAPI:
        app = FastAPI()

        async def guard(request: Request):
            if self.down:
                return JSONResponse({"error": {"message": "service unavailable"}}, status_code=503)
            if request.headers.get("authorization") != f"Bearer {self.api_key}":
                return JSONResponse({"error": {"type": "invalid_request_error", "message": "bad key"}}, status_code=401)
            return None

        def idem(request: Request, compute):
            key = request.headers.get("idempotency-key")
            if key and key in self.idempotency:
                return self.idempotency[key]
            result = compute()
            if key:
                self.idempotency[key] = result
            return result

        @app.post("/v1/checkout/sessions")
        async def create_session(request: Request):
            if (bad := await guard(request)) is not None:
                return bad
            form = dict(parse_qsl((await request.body()).decode()))

            def make():
                sid = "cs_test_" + secrets.token_hex(8)
                s = {"id": sid, "object": "checkout.session", "status": "open", "payment_status": "unpaid",
                     "amount_total": int(form["line_items[0][price_data][unit_amount]"]),
                     "currency": form["line_items[0][price_data][currency]"],
                     "client_reference_id": form.get("client_reference_id"),
                     "metadata": {k[9:-1]: v for k, v in form.items() if k.startswith("metadata[")},
                     "url": f"{self.base_url}/pay/{sid}", "payment_intent": None}
                self.sessions[sid] = s
                return s

            return idem(request, make)

        @app.post("/v1/refunds")
        async def create_refund(request: Request):
            if (bad := await guard(request)) is not None:
                return bad
            form = dict(parse_qsl((await request.body()).decode()))
            self.refund_calls += 1

            def make():
                rid = "re_" + secrets.token_hex(8)
                r = {"id": rid, "object": "refund", "amount": int(form["amount"]),
                     "payment_intent": form["payment_intent"], "status": self.refund_outcome,
                     "metadata": {k[9:-1]: v for k, v in form.items() if k.startswith("metadata[")}}
                self.refunds[rid] = r
                if r["status"] == "succeeded":
                    self.refunds_created += 1
                return r

            result = idem(request, make)
            if self.fail_next_refund_response:  # the refund exists; the reply is lost
                self.fail_next_refund_response = False
                return JSONResponse({"error": {"message": "gateway timeout"}}, status_code=504)
            return result

        @app.get("/v1/refunds")
        async def list_refunds(request: Request):
            if (bad := await guard(request)) is not None:
                return bad
            pi = request.query_params.get("payment_intent")
            data = [r for r in self.refunds.values() if pi is None or r["payment_intent"] == pi]
            return {"object": "list", "data": data, "has_more": False}

        return app
