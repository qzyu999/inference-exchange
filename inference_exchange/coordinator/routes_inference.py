"""Inference endpoints — POST /v1/chat/completions (OpenAI-compatible)."""

import asyncio
import json
import logging
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, field_validator

from inference_exchange.shared.crypto import encrypt_json
from inference_exchange.shared.errors import (
    InferencePaused,
    NoCompatibleProvider,
    NoProviderAvailable,
    ProviderError,
    ProviderTimeout,
    QueueCleared,
    QueueFull,
    QueueTimeout,
    RateLimitExceeded,
)
from inference_exchange.shared.protocol import (
    InferenceDone,
    InferenceError,
    InferenceRequest,
    InferenceResponseChunk,
)

from .country_activity import consumer_country, current_activity, trusted_country
from .dependencies import (
    _add_trace,
    _complete_trace,
    get_rate_limiter,
    get_billing,
    get_event_bus,
    get_hub,
    get_reputation_tracker,
    get_tps_tracker,
)
from .model_attribution import served_model_for_request
from .operator_controls import get_controls, run_guarded

logger = logging.getLogger(__name__)

router = APIRouter()


# --- Request/Response models (OpenAI-compatible) ---


class ChatMessage(BaseModel):
    role: str
    content: str


OCIP_LEVEL_ALIASES = {
    "l0": "open",
    "l1": "contained",
    "l2": "hardened",
    "l3": "confidential",
}


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage]
    max_tokens: int = 1024
    temperature: float = 0.7
    # OpenAI default: a request without "stream" gets one JSON response (ROUTE-012)
    stream: bool = False
    # OCIP routing preferences
    ocip_preference: str = "balanced"
    ocip_min_confidence: str = "hardened"
    ocip_max_price: float | None = None
    ocip_session_id: str | None = None
    ocip_consumer_public_key: str | None = None
    # ROUTE-009: a hosted vendor serves this request only with explicit consent.
    ocip_allow_external: bool = False

    @field_validator("ocip_min_confidence")
    @classmethod
    def normalize_min_confidence(cls, value: str) -> str:
        normalized = value.strip().lower()
        return OCIP_LEVEL_ALIASES.get(normalized, normalized)

    def validate_model(self) -> str | None:
        """Reject routing aliases before matching or billing."""
        if self.model is None or not self.model.strip():
            return "A concrete model ID is required. List available IDs with GET /v1/models."
        if self.model == "default":
            return "The 'default' model alias is not supported. Choose an ID from GET /v1/models."
        if self.model != self.model.strip():
            return "The model ID must match an ID from GET /v1/models exactly."
        return None

    def validate_inputs(self) -> str | None:
        """Return error message if invalid, None if OK."""
        # ROUTE-001 / P1: unknown trust labels must not silently become "open".
        if self.ocip_min_confidence not in OCIP_LEVEL_ALIASES.values():
            return "ocip_min_confidence must be open (L0), contained (L1), hardened (L2), or confidential (L3)"
        if not self.messages:
            return "Messages cannot be empty"
        if len(self.messages) > 100:
            return "Too many messages (max 100)"
        total_chars = sum(len(m.content) for m in self.messages)
        if total_chars > 200_000:
            return "Total message content too large (max 200k chars)"
        if self.max_tokens < 1 or self.max_tokens > 32768:
            return "max_tokens must be 1-32768"
        if self.temperature < 0 or self.temperature > 2:
            return "temperature must be 0-2"
        return None


class ModelInfo(BaseModel):
    id: str
    object: str = "model"
    owned_by: str = "inference-exchange"


def _estimate_input_tokens(messages: list) -> int:
    """Estimate token count from messages (approximate: ~4 chars per token for English).

    This is a fast approximation. For exact counting, use the model's tokenizer.
    Good enough for billing at the micro-USD level.
    """
    total_chars = sum(len(str(m.get("content", "") if isinstance(m, dict) else getattr(m, "content", ""))) for m in messages)
    # Add ~4 tokens per message for role/formatting overhead
    overhead = len(messages) * 4
    return max(1, total_chars // 4 + overhead)


def _make_billing_callback(
    request_id: str,
    model: str,
    provider,
    consumer_id: str,
    input_token_estimate: int,
    start_time: float,
    preference: str = "",
    queued: bool = False,
    queue_wait_ms: int = 0,
):
    """Create a billing callback invoked when InferenceDone arrives from the provider.

    This decouples billing from the streaming generator lifecycle. The WebSocket
    handler calls this as soon as InferenceDone arrives, regardless of whether
    the consumer HTTP response is still open.
    """

    caller_country = consumer_country.get()
    provider_country = getattr(provider, "network_country", None)

    def callback(done_msg: InferenceDone):
        actual_input = done_msg.input_tokens if done_msg.input_tokens > 0 else input_token_estimate
        actual_cached = done_msg.cached_tokens
        output_tokens = done_msg.tokens_generated
        served_model = served_model_for_request(model, provider, done_msg)

        elapsed = time.time() - start_time
        latency_ms = int(elapsed * 1000)
        tps = output_tokens / elapsed if elapsed > 0 and output_tokens > 0 else 0

        billing = get_billing()
        billed = billing.charge_request(
            request_id=request_id,
            consumer_id=consumer_id,
            provider_id=provider.billing_account_id or provider.provider_id,
            connection_id=provider.session_id,
            model=model,
            requested_model=model,
            served_model=served_model,
            input_tokens=actual_input,
            output_tokens=output_tokens,
            price_per_mtok_input=provider.capabilities.price_per_mtok_input,
            price_per_mtok_output=provider.capabilities.price_per_mtok_output,
            cached_tokens=actual_cached,
            price_per_mtok_cache=provider.capabilities.price_per_mtok_cache,
            provider_name=provider.name,
            trust_level=provider.capabilities.trust_level.value,
            encrypted=bool(provider.encryption_public_key),
            preference=preference,
            latency_ms=latency_ms,
            tps=round(tps, 2),
            queued=queued,
            queue_wait_ms=queue_wait_ms,
        )

        # Country aggregation must never affect settlement or request delivery.
        try:
            current_activity().record(provider_country, caller_country, consumer_id, request_id)
        except Exception:
            logger.warning("Country activity skipped")
        try:
            _complete_trace(request_id, consumer_id, served_model, latency_ms, provider_country, caller_country)
        except Exception:
            logger.warning("Request outcome completion could not be saved")

        logger.info(
            f"[{request_id[:8]}] Billed via callback: "
            f"in={actual_input} cached={actual_cached} out={output_tokens} "
            f"latency={latency_ms}ms tps={tps:.1f}"
        )

        bus = get_event_bus()
        if bus is not None:
            bus.publish({
                "type": "billing",
                "request_id": request_id,
                "consumer_id": consumer_id,
                "provider_id": provider.provider_id,
                "provider_name": provider.name,
                "model": model,
                "requested_model": model,
                "served_model": served_model,
                "cost_usd": (
                    billed["cost_micro"] / 1_000_000 if isinstance(billed, dict)
                    else getattr(billed, "cost_micro", None) / 1_000_000
                    if getattr(billed, "cost_micro", None) is not None else None
                ),
                "tokens": output_tokens,
                "input_tokens": actual_input,
                "cached_tokens": actual_cached,
                "latency_ms": latency_ms,
                "tps": round(tps, 2),
                "trust_level": provider.capabilities.trust_level.value,
                "encrypted": bool(provider.encryption_public_key),
            })

        if served_model and output_tokens > 0 and elapsed > 0:
            tps_tracker = get_tps_tracker()
            tps_tracker.record_request(
                provider_id=provider.provider_id,
                model=served_model,
                tokens=output_tokens,
                seconds=elapsed,
                hardware=provider.capabilities.hardware,
            )

    return callback


@router.post("/v1/chat/completions")
async def chat_completions(request: ChatCompletionRequest, raw_request: Request):
    """OpenAI-compatible chat completions endpoint."""
    # Preserve existing input validation order (e.g. invalid trust -> HTTP 400).
    from fastapi.responses import JSONResponse
    validation_error = request.validate_inputs()
    if validation_error:
        return JSONResponse(
            {"error": {"message": validation_error, "type": "invalid_request", "code": "invalid_request"}},
            status_code=400,
        )

    # Resolve caller before applying the new model requirement. Invalid or suspended
    # callers must retain the established authentication and authorization responses.
    from .routes_auth import anonymous_inference_blocked, resolve_caller, sign_in_required_response
    consumer_id = resolve_caller(raw_request)

    if anonymous_inference_blocked(consumer_id):
        return sign_in_required_response()

    # ROUTE-013: deny missing or wildcard model names before matching or billing.
    model_error = request.validate_model()
    if model_error:
        return JSONResponse(
            {"error": {"message": model_error, "type": "invalid_request_error", "code": "invalid_model"}},
            status_code=400,
        )

    if get_controls().inference_paused:
        raise InferencePaused()

    # Rate limit check
    if not get_rate_limiter().allow(consumer_id):
        raise RateLimitExceeded()

    country_token = consumer_country.set(trusted_country(raw_request.headers))
    try:
        from .context import current
        services = current()
        if services.requests is not None:  # the paid path (#297 slice 5)
            from .paid.route import paid_chat
            key = raw_request.headers.get("idempotency-key", "").strip() or None
            if key is not None and len(key) > 255:
                return JSONResponse({"error": {"message": "Idempotency-Key is at most 255 characters.",
                                               "type": "invalid_request", "code": "invalid_request"}},
                                    status_code=400)
            caller_country = consumer_country.get()
            return await run_guarded(consumer_id, lambda: paid_chat(
                request, consumer_id, services, idempotency_key=key,
                after_commit=_telemetry(request, consumer_id, caller_country)))
        return await run_guarded(consumer_id, lambda: _route_and_dispatch(request, consumer_id))
    finally:
        consumer_country.reset(country_token)


def _build_inference_request(request: ChatCompletionRequest, request_id: str, provider,
                             messages_plain: list[dict]) -> InferenceRequest:
    """The frame for one provider. With an E2E key, messages are encrypted to that key."""
    encrypted_body = None
    if provider.encryption_public_key:
        # Include the consumer's public key so the provider can encrypt responses back.
        payload = {"messages": messages_plain}
        if request.ocip_consumer_public_key:
            payload["consumer_public_key"] = request.ocip_consumer_public_key
        encrypted_body = encrypt_json(payload, provider.encryption_public_key).to_dict()
        logger.info(f"[{request_id[:8]}] 🔐 Request encrypted to provider")
    return InferenceRequest(
        request_id=request_id, model=request.model,
        messages=None if encrypted_body else messages_plain,
        encrypted_body=encrypted_body, max_tokens=request.max_tokens,
        temperature=request.temperature, stream=request.stream,
    )


def _telemetry(request: ChatCompletionRequest, consumer_id: str, caller_country):
    """Runs after the paid outcome commits. Nothing here can change a charge (MUSE-054)."""
    started = time.time()

    def after_commit(outcome, provider, admitted):
        elapsed = time.time() - started
        reputation = get_reputation_tracker()
        if outcome.phase == "charged":
            tokens = outcome.usage.completion_tokens if outcome.usage else 0
            reputation.record_success(provider.provider_id, tokens=tokens, latency_ms=int(elapsed * 1000))
            if outcome.usage and tokens > 0 and elapsed > 0:
                get_tps_tracker().record_request(provider_id=provider.provider_id, model=request.model,
                                                 tokens=tokens, seconds=elapsed, hardware=provider.capabilities.hardware)
            current_activity().record(getattr(provider, "network_country", None), caller_country,
                                      consumer_id, admitted.request_id)
        elif outcome.error == "provider_timeout":
            reputation.record_timeout(provider.provider_id)
        elif outcome.error == "provider_disconnected":
            reputation.record_disconnect(provider.provider_id)
        elif outcome.phase == "released":
            reputation.record_error(provider.provider_id)
        bus = get_event_bus()
        if bus is not None:
            bus.publish({"type": "billing" if outcome.phase == "charged" else "request_released",
                         "request_id": admitted.request_id, "consumer_id": consumer_id,
                         "provider_id": provider.provider_id, "provider_name": provider.name,
                         "model": request.model, "cost_usd": outcome.charge / 1_000_000,
                         "trust_level": provider.capabilities.trust_level.value})

    return after_commit


@router.get("/v1/requests/{request_id}")
async def get_paid_request(request_id: str, raw_request: Request):
    """Owner-scoped outcome and receipt of a paid request (BILL-026). Never the completion."""
    from fastapi.responses import JSONResponse

    from .context import current
    from .routes_auth import resolve_private_caller
    consumer_id = resolve_private_caller(raw_request)
    svc = current().requests
    found = svc.lookup(request_id, consumer_id) if svc is not None and len(request_id) <= 64 else None
    if found is None:
        return JSONResponse({"error": {"message": "No such request.", "type": "not_found", "code": "not_found"}},
                            status_code=404)
    return found


async def _route_and_dispatch(request: ChatCompletionRequest, consumer_id: str):
    """Match a provider (or queue) and relay the request. Runs inside a concurrency slot."""
    hub = get_hub()

    # Balance check: reject if consumer has no credits
    from .dependencies import get_store
    store = get_store()
    account = store.get_account(consumer_id)
    if account and account["balance_micro"] <= 0:
        from fastapi.responses import JSONResponse
        return JSONResponse(
            {"error": {"message": "Insufficient balance. Add credits to continue.", "type": "insufficient_balance"}},
            status_code=402,
        )

    # Pre-compute input token estimate for billing (used by both paths)
    messages_plain = [m.model_dump() for m in request.messages]
    input_token_estimate = _estimate_input_tokens(messages_plain)

    # Select a provider
    provider = hub.select_provider(
        request.model,
        preference=request.ocip_preference,
        min_confidence=request.ocip_min_confidence,
        max_price=request.ocip_max_price,
        session_id=request.ocip_session_id,
        reputation_fn=get_reputation_tracker().get_score,
    )
    if provider is None:
        # ROUTE-010: if no provider could ever match, fail now instead of waiting in the queue
        no_match = hub.explain_no_match(
            request.model, min_confidence=request.ocip_min_confidence, max_price=request.ocip_max_price,
        )
        if no_match:
            _add_trace({
                "request_id": str(uuid.uuid4()),
                "timestamp": time.time(),
                "model": request.model,
                "requested_model": request.model,
                "served_model": served_model_for_request(request.model, provider) if provider is not None else None,
                "min_confidence": request.ocip_min_confidence,
                "max_price": request.ocip_max_price,
                "status": no_match["code"],
                "reason": no_match["message"],
                "providers_evaluated": hub.provider_count,
            }, consumer_id)
            raise NoCompatibleProvider(no_match["code"], no_match["message"])

        # Compatible providers exist but are busy — queue
        request_id = str(uuid.uuid4())

        # Build the inference request early so it's ready when dispatched
        inference_req = InferenceRequest(
            request_id=request_id,
            model=request.model,
            messages=messages_plain,
            max_tokens=request.max_tokens,
            temperature=request.temperature,
            stream=request.stream,
        )

        try:
            pending = hub.enqueue_request(
                inference_req,
                model=request.model,
                preference=request.ocip_preference,
                min_confidence=request.ocip_min_confidence,
                max_price=request.ocip_max_price,
                session_id=request.ocip_session_id,
            )
        except asyncio.QueueFull:
            _add_trace({
                "request_id": request_id,
                "timestamp": time.time(),
                "model": request.model,
                "requested_model": request.model,
                "served_model": served_model_for_request(request.model, provider) if provider is not None else None,
                "status": "queue_full",
                "reason": f"Queue full ({hub.QUEUE_MAX_DEPTH} pending)",
                "providers_evaluated": hub.provider_count,
            }, consumer_id)
            raise QueueFull(hub.QUEUE_MAX_DEPTH)

        # Wait for a provider to be assigned (up to timeout)
        try:
            await asyncio.wait_for(
                pending.event.wait(),
                timeout=hub.QUEUE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            hub.abandon(pending)
            _add_trace({
                "request_id": request_id,
                "timestamp": time.time(),
                "model": request.model,
                "requested_model": request.model,
                "served_model": served_model_for_request(request.model, provider) if provider is not None else None,
                "status": "queue_timeout",
                "reason": f"No provider available after {hub.QUEUE_TIMEOUT_SECONDS}s wait",
                "providers_evaluated": hub.provider_count,
            }, consumer_id)
            raise QueueTimeout(hub.QUEUE_TIMEOUT_SECONDS)

        except BaseException:
            hub.abandon(pending)  # client gone while waiting: return any reserved slot
            raise

        if pending.cleared:
            raise QueueCleared()

        # Provider was assigned by the dispatch loop
        provider = pending.provider
        if provider is None:
            raise NoProviderAvailable("Provider assignment failed.")

        logger.info(
            f"[{request_id[:8]}] Dequeued → {provider.name} "
            f"(waited {time.time() - pending.queued_at:.1f}s)"
        )

        # The scheduler already reserved the slot: a failed encryption must return it.
        try:
            inference_req = _build_inference_request(request, request_id, provider, messages_plain)
        except Exception:
            hub.abandon(pending)
            raise

        # Bind queue, billing and the reserved slot before the send (MUSE-016/019)
        start_time = time.time()
        queue_wait = int((time.time() - pending.queued_at) * 1000)
        queue = hub.start(request_id, provider, reserved=True, on_done=_make_billing_callback(
            request_id, request.model, provider, consumer_id, input_token_estimate, start_time,
            preference=request.ocip_preference, queued=True, queue_wait_ms=queue_wait,
        ))
        try:
            await hub.send_to_provider(provider, inference_req)
        except Exception as e:
            hub.finish(request_id)
            raise ProviderError(f"Failed to reach provider: {e}")

        # Build scoring trace
        scoring_details = []
        for p in hub._providers.values():
            score = p.score_for_request(request.model, request.ocip_preference)
            scoring_details.append({
                "provider_id": p.provider_id,
                "name": p.name,
                "price": p.capabilities.price_per_mtok_output,
                "trust": p.capabilities.trust_level.value,
                "load": round(p.load_factor, 2),
                "tps": p.capabilities.measured_tps,
                "score": round(score, 4),
                "selected": p.provider_id == provider.provider_id,
                "encrypted": bool(p.encryption_public_key),
            })
        scoring_details.sort(key=lambda x: x["score"], reverse=True)

        _add_trace({
            "request_id": request_id,
            "timestamp": time.time(),
            "model": request.model,
            "requested_model": request.model,
            "served_model": served_model_for_request(request.model, provider) if provider is not None else None,
            "preference": request.ocip_preference,
            "min_confidence": request.ocip_min_confidence,
            "max_price": request.ocip_max_price,
            "status": "matched_from_queue",
            "wait_seconds": round(time.time() - pending.queued_at, 2),
            "selected_provider": provider.name,
            "selected_price": provider.capabilities.price_per_mtok_output,
            "selected_price_input": provider.capabilities.price_per_mtok_input,
            "selected_price_cache": provider.capabilities.price_per_mtok_cache,
            "selected_trust": provider.capabilities.trust_level.value,
            "encrypted": bool(provider.encryption_public_key),
            "scoring": scoring_details,
            "providers_evaluated": len(scoring_details),
        }, consumer_id)

        # Publish match event
        bus = get_event_bus()
        if bus is not None:
            bus.publish({
                "type": "match",
                "request_id": request_id,
                "provider": provider.name,
                "model": request.model,
                "requested_model": request.model,
                "served_model": served_model_for_request(request.model, provider) if provider is not None else None,
                "source": "queue",
            })

        if request.stream:
            return StreamingResponse(
                _stream_response(request_id, request.model, queue, hub, provider, consumer_id, start_time),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-OCIP-Provider": provider.name,
                    "X-OCIP-Trust-Level": provider.capabilities.trust_level.value,
                    "X-OCIP-Price-Output": str(provider.capabilities.price_per_mtok_output),
                    "X-OCIP-Queued": "true",
                },
            )
        else:
            return await _collect_response(request_id, request.model, queue, hub, provider, consumer_id, start_time)

    # Build scoring trace for this decision
    scoring_details = []
    for p in hub._providers.values():
        score = p.score_for_request(request.model, request.ocip_preference)
        scoring_details.append({
            "provider_id": p.provider_id,
            "name": p.name,
            "price": p.capabilities.price_per_mtok_output,
            "trust": p.capabilities.trust_level.value,
            "load": round(p.load_factor, 2),
            "tps": p.capabilities.measured_tps,
            "score": round(score, 4),
            "selected": p.provider_id == provider.provider_id,
            "encrypted": bool(p.encryption_public_key),
        })
    scoring_details.sort(key=lambda x: x["score"], reverse=True)

    request_id = str(uuid.uuid4())

    def bind(target):
        """Queue, billing callback and slot exist before the send (MUSE-016)."""
        return hub.start(request_id, target, on_done=_make_billing_callback(
            request_id, request.model, target, consumer_id, input_token_estimate, start_time,
            preference=request.ocip_preference,
        ))

    start_time = time.time()
    # Build (and encrypt) before the bind, so a failure here holds no slot.
    inference_req = _build_inference_request(request, request_id, provider, messages_plain)
    queue = bind(provider)

    try:
        await hub.send_to_provider(provider, inference_req)
    except Exception as e:
        hub.finish(request_id)
        # RETRY: try another provider
        logger.warning(f"[{request_id[:8]}] Provider {provider.name} unreachable, retrying...")
        retry_provider = hub.select_provider(
            request.model,
            preference=request.ocip_preference,
            min_confidence=request.ocip_min_confidence,
            max_price=request.ocip_max_price,
            session_id=request.ocip_session_id,
            exclude={provider.provider_id},
        )
        if retry_provider is not None:
            # Ciphertext must be rebound to the final provider's public key.
            inference_req = _build_inference_request(request, request_id, retry_provider, messages_plain)
            queue = bind(retry_provider)
            provider = retry_provider  # Use the retry provider for billing/traces
            try:
                await hub.send_to_provider(retry_provider, inference_req)
                logger.info(f"[{request_id[:8]}] Retried on {retry_provider.name}")
            except Exception as e2:
                hub.finish(request_id)
                raise ProviderError(f"All providers failed: {e2}")
        else:
            raise ProviderError(f"Failed to reach provider: {e}")

    # Log the full decision trace
    _add_trace({
        "request_id": request_id,
        "timestamp": time.time(),
        "model": request.model,
        "requested_model": request.model,
        "served_model": served_model_for_request(request.model, provider) if provider is not None else None,
        "preference": request.ocip_preference,
        "min_confidence": request.ocip_min_confidence,
        "max_price": request.ocip_max_price,
        "status": "matched",
        "selected_provider": provider.name,
        "selected_price": provider.capabilities.price_per_mtok_output,
        "selected_price_input": provider.capabilities.price_per_mtok_input,
        "selected_price_cache": provider.capabilities.price_per_mtok_cache,
        "selected_trust": provider.capabilities.trust_level.value,
        "encrypted": bool(provider.encryption_public_key),
        "scoring": scoring_details,
        "providers_evaluated": len(scoring_details),
    }, consumer_id)

    # Publish match event
    bus = get_event_bus()
    if bus is not None:
        bus.publish({
            "type": "match",
            "request_id": request_id,
            "provider": provider.name,
            "model": request.model,
            "requested_model": request.model,
            "served_model": served_model_for_request(request.model, provider) if provider is not None else None,
            "score": max((s["score"] for s in scoring_details if s["selected"]), default=0),
        })

    if request.stream:
        return StreamingResponse(
            _stream_response(request_id, request.model, queue, hub, provider, consumer_id, start_time),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-OCIP-Provider": provider.name,
                "X-OCIP-Trust-Level": provider.capabilities.trust_level.value,
                "X-OCIP-Price-Output": str(provider.capabilities.price_per_mtok_output),
            },
        )
    else:
        # Non-streaming: collect all tokens and return as one response
        return await _collect_response(request_id, request.model, queue, hub, provider, consumer_id, start_time)


async def _stream_response(
    request_id: str, model: str, queue: asyncio.Queue, hub, provider, consumer_id: str,
    start_time: float,
):
    """Generate SSE stream from provider response chunks.

    Billing is handled by the billing callback registered in the hub,
    which fires when InferenceDone arrives via WebSocket — not here.
    This avoids the race where FastAPI cancels this generator before
    InferenceDone is read from the queue.
    """
    token_count = 0
    outcome = "success"
    try:
        while True:
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=120.0)
            except asyncio.TimeoutError:
                outcome = "timeout"
                error_data = {
                    "error": {"message": "Provider timeout", "type": "timeout"}
                }
                yield f"data: {json.dumps(error_data)}\n\n"
                break

            if isinstance(msg, InferenceResponseChunk):
                token_count += 1
                chunk = {
                    "id": f"chatcmpl-{request_id[:8]}",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "ocip_requested_model": model,
                    "ocip_served_model": served_model_for_request(model, provider, msg),
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": msg.token} if msg.token else {},
                            "finish_reason": msg.finish_reason,
                        }
                    ],
                }
                if msg.encrypted_token:
                    chunk["ocip_encrypted_token"] = msg.encrypted_token
                yield f"data: {json.dumps(chunk)}\n\n"

                # Don't break on finish_reason — wait for InferenceDone

            elif isinstance(msg, InferenceDone):
                chunk = {
                    "id": f"chatcmpl-{request_id[:8]}",
                    "object": "chat.completion.chunk",
                    "created": int(time.time()),
                    "model": model,
                    "ocip_requested_model": model,
                    "ocip_served_model": served_model_for_request(model, provider, msg),
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(chunk)}\n\n"
                break

            elif isinstance(msg, InferenceError):
                outcome = "disconnect" if msg.error == "provider_disconnected" else "error"
                error_data = {"error": {"message": msg.error, "type": "provider_error"}}
                yield f"data: {json.dumps(error_data)}\n\n"
                break

        yield "data: [DONE]\n\n"

        # Record reputation outcome
        reputation = get_reputation_tracker()
        elapsed_ms = int((time.time() - start_time) * 1000)
        if outcome == "success":
            reputation.record_success(provider.provider_id, tokens=token_count, latency_ms=elapsed_ms)
        elif outcome == "timeout":
            reputation.record_timeout(provider.provider_id)
        elif outcome == "disconnect":
            reputation.record_disconnect(provider.provider_id)
        elif outcome == "error":
            reputation.record_error(provider.provider_id)
    finally:
        # Normal end: finish. Client disconnect or timeout: tell the provider (MUSE-017).
        await hub.cancel(request_id)


async def _collect_response(
    request_id: str, model: str, queue: asyncio.Queue, hub, provider, consumer_id: str,
    start_time: float,
) -> dict:
    """Collect all tokens into a single non-streaming response.

    Billing is handled by the billing callback registered in the hub.
    """
    tokens: list[str] = []
    done_msg_ns: InferenceDone | None = None
    outcome = "success"
    try:
        while True:
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=120.0)
            except asyncio.TimeoutError:
                outcome = "timeout"
                reputation = get_reputation_tracker()
                reputation.record_timeout(provider.provider_id)
                raise ProviderTimeout()

            if isinstance(msg, InferenceResponseChunk):
                tokens.append(msg.token)
                # Don't break on finish_reason — wait for InferenceDone
            elif isinstance(msg, InferenceDone):
                done_msg_ns = msg
                break
            elif isinstance(msg, InferenceError):
                outcome = "error"
                reputation = get_reputation_tracker()
                reputation.record_error(provider.provider_id)
                raise ProviderError(msg.error)
    finally:
        await hub.cancel(request_id)

    # Record reputation — success
    reputation = get_reputation_tracker()
    elapsed_ms = int((time.time() - start_time) * 1000)
    reputation.record_success(provider.provider_id, tokens=len(tokens), latency_ms=elapsed_ms)

    content = "".join(tokens)
    return {
        "id": f"chatcmpl-{request_id[:8]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "ocip_requested_model": model,
        "ocip_served_model": served_model_for_request(model, provider, done_msg_ns),
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": done_msg_ns.input_tokens if done_msg_ns and done_msg_ns.input_tokens > 0 else len(content) // 4,
            "completion_tokens": len(tokens),
            "total_tokens": (done_msg_ns.input_tokens if done_msg_ns and done_msg_ns.input_tokens > 0 else len(content) // 4) + len(tokens),
        },
    }
