"""The paid chat path (#297 slice 5): admit -> dispatch -> outcome, through RequestService.

One request, one owner. The order is fixed:

1. `RequestService.admit` reserves the bound. Nothing reaches a provider without a hold.
2. `hub.start` binds the queue and slot before the send (MUSE-016). The provider's
   `Done` is read by this route, not by a callback.
3. Exactly one outcome commits: `on_done`, `on_client_gone` or `on_failure`.
   The response reports the usage that was billed (MUSE-063).
4. Telemetry runs after the commit. An exception there is logged and ignored (MUSE-054).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from fastapi.responses import JSONResponse, StreamingResponse

from inference_exchange.shared.crypto import encrypt_json
from inference_exchange.shared.protocol import InferenceDone, InferenceError, InferenceRequest, InferenceResponseChunk

from .requests import Admitted, Outcome, Refused, rates_of

logger = logging.getLogger(__name__)

PROVIDER_FRAME_TIMEOUT = 120.0
SSE_HEADER_WAIT = 2.0  # design §8.5: a failure in this window gets a normal HTTP code


def error_response(status: int, code: str, message: str, request_id: str | None = None, receipt=None):
    body = {"error": {"message": message, "type": code, "code": code}}
    if request_id:
        body["error"]["request_id"] = request_id
    if receipt is not None:
        body["error"]["ie_receipt"] = receipt
    headers = {"X-IE-Request-Id": request_id} if request_id else None
    return JSONResponse(body, status_code=status, headers=headers)


def _usage_dict(done: InferenceDone) -> dict:
    """InferenceDone carries the provider's counts; map them to OpenAI usage names."""
    raw = {"prompt_tokens": done.input_tokens, "completion_tokens": done.tokens_generated}
    if done.cached_tokens:
        raw["cached_tokens"] = done.cached_tokens
    return raw


def _usage_out(outcome: Outcome) -> dict | None:
    if outcome.usage is None:
        return None
    u = outcome.usage
    return {"prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens,
            "total_tokens": u.prompt_tokens + u.completion_tokens}


def _receipt(request_id: str, outcome: Outcome, admitted: Admitted) -> dict:
    return {"request_id": request_id, "charge_micro": outcome.charge, "hold_micro": admitted.hold,
            "phase": outcome.phase}


def _inference_request(request_id: str, request, provider, messages: list[dict]) -> InferenceRequest:
    encrypted = None
    if provider.encryption_public_key:
        payload = {"messages": messages}
        if request.ocip_consumer_public_key:
            payload["consumer_public_key"] = request.ocip_consumer_public_key
        encrypted = encrypt_json(payload, provider.encryption_public_key).to_dict()
    return InferenceRequest(
        request_id=request_id, model=request.model,
        messages=None if encrypted else messages, encrypted_body=encrypted,
        max_tokens=request.max_tokens, temperature=request.temperature, stream=request.stream,
    )


async def paid_chat(request, consumer_id: str, services, *, idempotency_key: str | None,
                    after_commit) -> object:
    """Serve one paid chat request. `after_commit(outcome, provider, admitted)` runs telemetry."""
    hub, svc = services.hub, services.requests
    messages = [m.model_dump() for m in request.messages]
    # The whole body, `stream` included, identifies a retry (BILL-026).
    body = request.model_dump()
    # A used key returns its first outcome before any routing, so it works with no provider online.
    svc.ensure_account(consumer_id)
    replayed = svc.replay(consumer_id, idempotency_key, body)
    if replayed is not None:
        return error_response(replayed.status, replayed.code, replayed.message,
                              replayed.request_id, replayed.receipt)


    # D19: a dispute on spent credit stops paid admission for that account only.
    if services.payments is not None and services.payments.admission_blocked(consumer_id):
        return error_response(402, "account_blocked",
                              "Paid requests are paused for this account while a payment dispute is resolved.")

    provider = hub.select_provider(
        request.model, preference=request.ocip_preference, min_confidence=request.ocip_min_confidence,
        max_price=request.ocip_max_price, session_id=request.ocip_session_id,
    )
    reserved = False
    if provider is None:
        # D11 node_preferred: IE providers first; a vendor only with consent (ROUTE-009).
        lease = services.vendors.choose(request) if services.vendors is not None else None
        if lease is not None:
            return await _vendor_chat(request, consumer_id, services, lease,
                                      idempotency_key=idempotency_key, after_commit=after_commit)
        no_match = hub.explain_no_match(request.model, min_confidence=request.ocip_min_confidence,
                                        max_price=request.ocip_max_price)
        if no_match:  # ROUTE-010: no provider could ever serve it, so fail now
            code, message = no_match["code"], no_match["message"]
            hint = services.vendors.consent_hint(request) if services.vendors is not None else None
            if hint:
                code, message = "no_provider_available", hint
            return error_response(503, code, message)
        provider = await _wait_in_queue(hub, request, messages)  # compatible providers are busy
        if isinstance(provider, JSONResponse):
            return provider
        reserved = True

    request_id = str(uuid.uuid4())
    admitted = svc.admit(request_id=request_id, account_id=consumer_id, messages=messages,
                         max_tokens=request.max_tokens, rates=rates_of(provider),
                         idempotency_key=idempotency_key, body=body)
    if isinstance(admitted, Refused):
        if reserved:
            hub.release_reserved(provider)
        return error_response(admitted.status, admitted.code, admitted.message,
                              admitted.request_id, admitted.receipt)
    svc.wallet.describe(request_id, route_name=provider.name, model=request.model)

    # Bind before the send; on a send failure, try one other provider (ROUTE-008).
    tried = set()
    while True:
        tried.add(provider.provider_id)
        try:
            frame = _inference_request(request_id, request, provider, messages)  # before the bind: holds no slot
        except Exception:
            if reserved:
                hub.release_reserved(provider)
            svc.on_failure(admitted, "request_preparation_failed")
            raise
        queue = hub.start(request_id, provider, reserved=reserved)
        reserved = False
        try:
            await hub.send_to_provider(provider, frame)
            break
        except Exception as exc:
            hub.finish(request_id)
            logger.warning(f"[{request_id[:8]}] send to {provider.name} failed: {exc}")
            nxt = hub.select_provider(request.model, preference=request.ocip_preference,
                                      min_confidence=request.ocip_min_confidence, max_price=request.ocip_max_price,
                                      session_id=request.ocip_session_id, exclude=frozenset(tried))
            if nxt is None:
                svc.on_failure(admitted, "provider_unreachable")
                return error_response(502, "provider_unreachable", "No provider accepted the request.", request_id)
            resized = svc.reroute(admitted, rates_of(nxt))
            if isinstance(resized, Refused):
                return error_response(resized.status, resized.code, resized.message, request_id)
            admitted, provider = resized, nxt

    if request.stream:
        return await _stream(request, request_id, admitted, provider, queue, hub, svc, after_commit)
    return await _collect(request, request_id, admitted, provider, queue, hub, svc, after_commit)


async def _wait_in_queue(hub, request, messages):
    """Wait for a busy compatible provider (ROUTE-010). Returns it with its slot reserved, or a 503.

    No hold exists yet, so a request that waits and then gives up costs nothing.
    """
    pending = hub.enqueue_request(
        InferenceRequest(request_id=str(uuid.uuid4()), model=request.model, messages=messages),
        model=request.model, preference=request.ocip_preference, min_confidence=request.ocip_min_confidence,
        max_price=request.ocip_max_price, session_id=request.ocip_session_id,
    ) if hub.pending_queue_size < hub.QUEUE_MAX_DEPTH else None
    if pending is None:
        return error_response(503, "queue_full", f"The request queue is full ({hub.QUEUE_MAX_DEPTH} pending).")
    hub._schedule_dispatch()
    try:
        await asyncio.wait_for(pending.event.wait(), timeout=hub.QUEUE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        hub.abandon(pending)
        return error_response(503, "queue_timeout",
                              f"No provider was free after {hub.QUEUE_TIMEOUT_SECONDS:g}s. Try again shortly.")
    except BaseException:
        hub.abandon(pending)  # the client left while waiting
        raise
    if pending.cleared or pending.provider is None:
        return error_response(503, "queue_cleared", "The request queue was cleared by an operator.")
    return pending.provider


def _principal(provider) -> str | None:
    """The stable billing principal an IE provider's earning goes to (BILL-010). A vendor has none."""
    if isinstance(provider, _VendorRoute):
        return None
    return provider.billing_account_id or provider.provider_id


async def _vendor_chat(request, consumer_id, services, lease, *, idempotency_key, after_commit):
    """One request on a hosted vendor. The attempt commits before the call (BILL-023).

    `lease` holds one of the vendor's slots. It is released when the request
    ends; before a dispatch, the breaker's probe is given back too.
    """
    from ..supply.vendors import dispatch
    from .limits import CapExceeded

    svc, vendors, offer = services.requests, services.vendors, lease.offer
    messages = [m.model_dump() for m in request.messages]
    request_id = str(uuid.uuid4())
    dispatched = False
    try:
        admitted = svc.admit(request_id=request_id, account_id=consumer_id, messages=messages,
                             max_tokens=request.max_tokens, rates=offer.rates,
                             idempotency_key=idempotency_key, body=request.model_dump())
        if isinstance(admitted, Refused):
            return error_response(admitted.status, admitted.code, admitted.message,
                                  admitted.request_id, admitted.receipt)
        svc.wallet.describe(request_id, route_name=offer.display_name, model=request.model)
        try:
            attempt_no = vendors.limits.admit_vendor_attempt(request_id, offer.vendor_id, admitted.hold,
                                                             mode=svc.mode)
        except CapExceeded as exc:
            svc.on_failure(admitted, "vendor_cap_reached")
            return error_response(503, "vendor_cap_reached", str(exc), request_id)

        queue, run = dispatch.start(request_id=request_id, offer=offer, attempt_no=attempt_no, messages=messages,
                                    max_tokens=request.max_tokens, temperature=request.temperature,
                                    stream=request.stream, wallet=svc.wallet, breaker=vendors.breaker,
                                    on_end=lease.release)  # the slot is taken until the call has ended
        dispatched = True
        route = _VendorRoute(offer, run, vendors)
        if request.stream:
            # Design §8.5: hold the SSE headers until the vendor's first event, up to
            # SSE_HEADER_WAIT, so a rejection before any output is a normal HTTP error.
            first = await _first_event(queue, SSE_HEADER_WAIT)
            if isinstance(first, InferenceError) and first.error == "vendor_rejected":
                outcome = _failed(svc, admitted, first.error, route)
                _safe(after_commit, outcome, route, admitted)
                return error_response(503, "vendor_rejected",
                                      "The hosted vendor refused the request. You were not charged.", request_id)
            if first is not None:
                queue = _Prefixed(first, queue)
            return await _stream(request, request_id, admitted, route, queue, route, svc, after_commit)
        return await _collect(request, request_id, admitted, route, queue, route, svc, after_commit)
    finally:
        if not dispatched:
            lease.cancel_probe()
            lease.release()


async def _first_event(queue, wait: float):
    """The first frame within `wait` seconds, or None (then the stream starts without it)."""
    try:
        return await asyncio.wait_for(queue.get(), timeout=wait)
    except asyncio.TimeoutError:
        return None


class _Prefixed:
    """A queue whose first `get` returns a frame that was already read."""

    def __init__(self, first, queue):
        self._first, self._queue = first, queue

    async def get(self):
        if self._first is not None:
            first, self._first = self._first, None
            return first
        return await self._queue.get()


class _VendorRoute:
    """Gives a vendor attempt the provider and hub interface the route reads.

    The route ends a request through RequestService; this object decides what a
    vendor failure means for cost: a definite rejection is free, anything else
    is a possible upstream cost (BILL-023).
    """

    def __init__(self, offer, run, vendors):
        from types import SimpleNamespace
        self.offer, self.run, self.vendors = offer, run, vendors
        self.provider_id = f"vendor:{offer.vendor_id}"
        self.name = offer.display_name
        self.network_country = None
        self.capabilities = SimpleNamespace(trust_level=SimpleNamespace(value="external"), hardware="hosted")

    async def cancel(self, request_id):
        self.run.cancel()

    def possible_cost(self) -> bool:
        return self.run.rejected_status is None

    def record_possible_cost(self, svc, request_id: str) -> None:
        """The client left a vendor stream: the vendor may bill for work past what was
        charged, so the attempt gets a reconciliation item (BILL-023)."""
        if self.possible_cost():
            svc.wallet.add_reconciliation_item(request_id, reason="client_disconnected_vendor_stream",
                                               attempt_no=self.run.attempt_no)


def _safe(after_commit, *args):
    try:
        after_commit(*args)
    except Exception as exc:  # MUSE-054: telemetry never changes a paid result
        logger.warning(f"telemetry after settlement failed: {exc}")


async def _collect(request, request_id, admitted, provider, queue, hub, svc, after_commit):
    tokens: list[str] = []
    outcome: Outcome | None = None
    try:
        while outcome is None:
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=PROVIDER_FRAME_TIMEOUT)
            except asyncio.TimeoutError:
                outcome = _failed(svc, admitted, "provider_timeout", provider)
                break
            if isinstance(msg, InferenceResponseChunk):
                tokens.append(msg.token)
            elif isinstance(msg, InferenceDone):
                outcome = svc.on_done(admitted, _usage_dict(msg), provider=_principal(provider))
            elif isinstance(msg, InferenceError):
                outcome = _failed(svc, admitted, msg.error, provider)
    except BaseException:
        # The client left before a result: nothing was delivered, so nothing is owed.
        _failed(svc, admitted, "client_disconnected", provider)
        raise
    finally:
        await hub.cancel(request_id)

    headers = {"X-IE-Request-Id": request_id}
    if outcome.phase != "charged":
        code = outcome.error or "request_failed"
        status = {"provider_timeout": 504, "vendor_timeout": 504, "upstream_usage_invalid": 502,
                  "vendor_rejected": 503}.get(code, 502)
        _safe(after_commit, outcome, provider, admitted)
        if code == "upstream_usage_missing":
            code = "upstream_usage_invalid"
        return error_response(status, code, "The provider did not complete the request. You were not charged."
                              if code != "upstream_usage_invalid" else
                              "The provider reported invalid usage. You were not charged.", request_id)
    _safe(after_commit, outcome, provider, admitted)
    return JSONResponse({
        "id": f"chatcmpl-{request_id[:8]}", "object": "chat.completion", "created": int(time.time()),
        "model": request.model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(tokens)},
                     "finish_reason": "stop"}],
        "usage": _usage_out(outcome),
        "ie_receipt": _receipt(request_id, outcome, admitted),
    }, headers={**headers, **_route_headers(provider)})


def _route_headers(provider) -> dict:
    if isinstance(provider, _VendorRoute):
        return {"X-OCIP-Route": provider.provider_id, "X-OCIP-Trust-Level": "external"}
    return {"X-OCIP-Route": f"provider:{provider.provider_id}",
            "X-OCIP-Trust-Level": provider.capabilities.trust_level.value}


def _failed(svc, admitted, error, provider) -> Outcome:
    if error == "upstream_usage_missing":
        # The vendor finished but sent no usage: release and record it, like invalid usage.
        released = svc.wallet.release(admitted.request_id, reason="upstream_usage_invalid:missing")
        return Outcome("released" if released else "already_finished", error="upstream_usage_invalid")
    if isinstance(provider, _VendorRoute):
        return svc.on_failure(admitted, error, possible_upstream_cost=provider.possible_cost())
    return svc.on_failure(admitted, error)


async def _stream(request, request_id, admitted, provider, queue, hub, svc, after_commit):
    def sse(obj) -> str:
        return f"data: {json.dumps(obj)}\n\n"

    def chunk(delta: dict, finish=None) -> str:
        return sse({"id": f"chatcmpl-{request_id[:8]}", "object": "chat.completion.chunk",
                    "created": int(time.time()), "model": request.model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]})

    async def body():
        delivered = 0
        outcome: Outcome | None = None
        try:
            while outcome is None:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=PROVIDER_FRAME_TIMEOUT)
                except asyncio.TimeoutError:
                    outcome = _failed(svc, admitted, "provider_timeout", provider)
                    break
                if isinstance(msg, InferenceResponseChunk):
                    if msg.token:
                        yield chunk({"content": msg.token}, msg.finish_reason)
                        delivered += 1  # counted only after it was handed to the client
                elif isinstance(msg, InferenceDone):
                    outcome = svc.on_done(admitted, _usage_dict(msg), provider=_principal(provider))
                elif isinstance(msg, InferenceError):
                    outcome = _failed(svc, admitted, msg.error, provider)
            if outcome.phase == "charged":
                # The settlement committed first; then the receipt, then [DONE] (design §8.5).
                yield chunk({}, "stop")
                yield sse({"id": f"chatcmpl-{request_id[:8]}", "object": "chat.completion.chunk",
                           "created": int(time.time()), "model": request.model, "choices": [],
                           "usage": _usage_out(outcome), "ie_receipt": _receipt(request_id, outcome, admitted)})
                yield "data: [DONE]\n\n"
            else:
                # A stream that ends without [DONE] is not a success. The client looks up the request.
                yield sse({"error": {"message": "The request did not complete. You were not charged.",
                                     "type": outcome.error or "request_failed",
                                     "code": outcome.error or "request_failed", "request_id": request_id}})
        except BaseException:
            if outcome is None:  # the client left mid-stream (BILL-019)
                outcome = svc.on_client_gone(admitted, delivered, provider=_principal(provider))
                if isinstance(provider, _VendorRoute):
                    provider.record_possible_cost(svc, request_id)
            raise
        finally:
            await hub.cancel(request_id)
            if outcome is not None:
                _safe(after_commit, outcome, provider, admitted)

    return StreamingResponse(body(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "Connection": "keep-alive", "X-IE-Request-Id": request_id,
        "X-OCIP-Provider": provider.name, **_route_headers(provider),
    })
