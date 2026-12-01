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

    provider = hub.select_provider(
        request.model, preference=request.ocip_preference, min_confidence=request.ocip_min_confidence,
        max_price=request.ocip_max_price, session_id=request.ocip_session_id,
    )
    if provider is None:
        no_match = hub.explain_no_match(request.model, min_confidence=request.ocip_min_confidence,
                                        max_price=request.ocip_max_price)
        code, message = (no_match["code"], no_match["message"]) if no_match else (
            "no_provider_available", "Every matching provider is busy. Try again shortly.")
        return error_response(503, code, message)

    request_id = str(uuid.uuid4())
    body = request.model_dump(exclude={"stream"})
    admitted = svc.admit(request_id=request_id, account_id=consumer_id, messages=messages,
                         max_tokens=request.max_tokens, rates=rates_of(provider),
                         idempotency_key=idempotency_key, body=body)
    if isinstance(admitted, Refused):
        return error_response(admitted.status, admitted.code, admitted.message,
                              admitted.request_id, admitted.receipt)

    # Bind before the send; on a send failure, try one other provider (ROUTE-008).
    tried = set()
    while True:
        tried.add(provider.provider_id)
        queue = hub.start(request_id, provider)
        try:
            await hub.send_to_provider(provider, _inference_request(request_id, request, provider, messages))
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
                outcome = svc.on_failure(admitted, "provider_timeout")
                break
            if isinstance(msg, InferenceResponseChunk):
                tokens.append(msg.token)
            elif isinstance(msg, InferenceDone):
                outcome = svc.on_done(admitted, _usage_dict(msg))
            elif isinstance(msg, InferenceError):
                outcome = svc.on_failure(admitted, msg.error)
    except BaseException:
        # The client left before a result: nothing was delivered, so nothing is owed.
        svc.on_failure(admitted, "client_disconnected")
        raise
    finally:
        await hub.cancel(request_id)

    headers = {"X-IE-Request-Id": request_id}
    if outcome.phase != "charged":
        code = outcome.error or "request_failed"
        status = {"provider_timeout": 504, "upstream_usage_invalid": 502}.get(code, 502)
        _safe(after_commit, outcome, provider, admitted)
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
    }, headers=headers)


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
                    outcome = svc.on_failure(admitted, "provider_timeout")
                    break
                if isinstance(msg, InferenceResponseChunk):
                    if msg.token:
                        yield chunk({"content": msg.token}, msg.finish_reason)
                        delivered += 1  # counted only after it was handed to the client
                elif isinstance(msg, InferenceDone):
                    outcome = svc.on_done(admitted, _usage_dict(msg))
                elif isinstance(msg, InferenceError):
                    outcome = svc.on_failure(admitted, msg.error)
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
                outcome = svc.on_client_gone(admitted, delivered)
            raise
        finally:
            await hub.cancel(request_id)
            if outcome is not None:
                _safe(after_commit, outcome, provider, admitted)

    return StreamingResponse(body(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "Connection": "keep-alive", "X-IE-Request-Id": request_id,
        "X-OCIP-Provider": provider.name, "X-OCIP-Trust-Level": provider.capabilities.trust_level.value,
    })
