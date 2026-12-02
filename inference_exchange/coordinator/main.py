"""Coordinator entrypoint — FastAPI app with WebSocket provider hub."""

import asyncio
import json
import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from inference_exchange.config import CoordinatorConfig, is_production
from inference_exchange.shared.provider_auth import install_log_redaction, uvicorn_log_config
from inference_exchange.shared.protocol import (
    AttestationResponse,
    HeartbeatMessage,
    MessageType,
    RegisteredMessage,
    RegisterMessage,
)

from .country_activity import cleanup_loop as country_cleanup_loop, trusted_country
from . import composition
from .composition import ServicesMiddleware
from .capability_resolver import ModelCapabilityCache
from .metrics import metrics_middleware
from .metrics import router as metrics_router
from .oauth_github import router as github_router
from .routes_admin import router as admin_router
from .routes_auth import router as auth_router
from .routes_confidential import router as confidential_router
from .routes_exchange import router as exchange_router
from .routes_handshake import router as handshake_router
from .routes_inference import router as inference_router
from .routes_provider import router as provider_owner_router
from .routes_payments import router as payments_router
from .event_bus import public_event
from .model_registry import ModelRegistry
from .provider_hub import ProviderHub
from .provider_registration import (
    MAX_WS_FRAME_BYTES, REGISTER_TIMEOUT_SECONDS, RegistrationGuard,
    RegistrationRejected, parse_provider_registration,
)
from .store import Store

STATIC_DIR = Path(__file__).parent / "static"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)
install_log_redaction()


class StoreAuthAdapter:
    """Adapts Store to the AuthStore interface expected by api.py."""

    def __init__(self, store: Store):
        self._store = store

    @property
    def default_key(self) -> str | None:
        return self._store.default_key

    def create_key(self, name: str = "API Key") -> tuple[str, str]:
        return self._store.create_api_key(name)

    def validate_key(self, raw_key: str):
        return self._store.validate_key(raw_key)

    def resolve_consumer(self, authorization: str | None) -> str:
        return self._store.resolve_consumer(authorization)

    def list_keys(self) -> list[dict]:
        return self._store.list_keys()

    # For admin state access
    @property
    def _keys_by_hash(self):
        """Compatibility: return count for admin endpoint."""
        return self._store.list_keys()


class StoreBillingAdapter:
    """Adapts Store to the BillingLedger interface expected by api.py."""

    def __init__(self, store: Store):
        self._store = store

    PLATFORM_FEE_PERCENT = 10

    def get_or_create_consumer(self, consumer_id: str, name: str = "Consumer"):
        return self._store.get_or_create_account(consumer_id, name)

    def get_or_create_provider(self, provider_id: str, name: str = "Provider"):
        return self._store.get_or_create_account(provider_id, name)

    def charge_request(self, **kwargs):
        return self._store.charge_request(**kwargs)

    @property
    def recent_bills(self) -> list:
        """Return recent transactions as objects with expected attributes."""
        rows = self._store.recent_transactions(50)
        # Convert dicts to objects with attribute access
        class Bill:
            def __init__(self, d):
                for k, v in d.items():
                    setattr(self, k, v)
        return [Bill(r) for r in reversed(rows)]

    @property
    def total_requests(self) -> int:
        return self._store.billing_summary()["total_requests"]

    def summary(self) -> dict:
        return self._store.billing_summary()

    # For admin state access
    @property
    def _accounts(self):
        """Return accounts as a dict-like for admin endpoint."""
        accounts = self._store.list_accounts()
        class Acc:
            def __init__(self, d):
                for k, v in d.items():
                    setattr(self, k, v)
                self.balance_usd = d["balance_micro"] / 1_000_000
                self.total_spent_usd = d["total_spent_micro"] / 1_000_000
                self.total_earned_usd = d["total_earned_micro"] / 1_000_000
        return {a["account_id"]: Acc(a) for a in accounts}


def verify_model_hash(registry: ModelRegistry, reg: RegisterMessage) -> bool:
    """Verify provider's model file hash against HuggingFace's published hashes.

    Returns True if verification passed (or was skipped due to missing data).
    """
    identity = reg.model_identity
    if not identity:
        logger.info("No model_identity in registration — skipping hash verification")
        return False

    file_hash = identity.get("file_hash", "")
    model_name = identity.get("name", "")
    if not file_hash or file_hash.startswith("skipped-"):
        logger.info(f"No usable file hash for {model_name} — skipping verification")
        return False

    # Check each advertised model against known HF hashes
    for model in reg.capabilities.models:
        if model == "default":
            continue
        pm = registry.register_provider_model(
            provider_id="pending",  # Will be updated after registration
            model_name=model,
            file_hash=file_hash,
        )
        if pm.verified:
            logger.info(f"✅ Model hash verified via HuggingFace: {model}")
            return True

    # Try a direct HF lookup for the model's repo if we don't have it cached
    repo_id = identity.get("repo_id", "")
    filename = identity.get("filename", "")
    if repo_id and filename:
        hf_info = registry.register_model_from_hf(repo_id, filename)
        if hf_info and hf_info.sha256 and hf_info.sha256 == file_hash:
            logger.info(f"✅ Model hash verified via HuggingFace lookup: {repo_id}/{filename}")
            return True

    logger.warning(f"⚠️  Could not verify model hash for {model_name}")
    return False


async def attestation_challenge_loop(hub: ProviderHub):
    """Background task: send attestation challenges to all providers every 5 minutes."""
    CHALLENGE_INTERVAL = 300  # 5 minutes
    TIMEOUT_CHECK_INTERVAL = 10  # Check for timeouts every 10 seconds
    CHALLENGE_TIMEOUT = 30  # 30 seconds to respond

    while True:
        try:
            # Send challenges to all connected providers
            for provider in list(hub._providers.values()):
                if provider.pending_challenge_nonce is None:
                    try:
                        await hub.send_attestation_challenge(provider)
                    except Exception as e:
                        logger.warning(f"Failed to send attestation challenge to {provider.name}: {e}")

            # Wait for the interval, checking timeouts periodically
            elapsed = 0.0
            while elapsed < CHALLENGE_INTERVAL:
                await asyncio.sleep(TIMEOUT_CHECK_INTERVAL)
                elapsed += TIMEOUT_CHECK_INTERVAL
                hub.check_attestation_timeouts(timeout_seconds=CHALLENGE_TIMEOUT)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Attestation loop error: {e}")
            await asyncio.sleep(60)


PAID_EXPIRY_INTERVAL = 5.0


async def paid_expiry_loop(requests):
    """Release paid holds past their deadline while the coordinator runs (OPS-013).

    Every replica can run it: rows are claimed with SKIP LOCKED.
    """
    while True:
        try:
            released = await asyncio.to_thread(requests.wallet.expire)
            if released:
                logger.warning(f"Released {len(released)} expired paid hold(s)")
        except Exception as e:
            logger.error(f"Paid hold expiry failed: {e}")
        await asyncio.sleep(PAID_EXPIRY_INTERVAL)


OUTBOX_INTERVAL = 5.0


async def outbox_loop(payments):
    """Send refund outbox rows (BILL-022). Rows are claimed with SKIP LOCKED, so every replica can run it."""
    while True:
        try:
            await asyncio.to_thread(payments.run_outbox)
            await asyncio.to_thread(payments.replay_deferred)
        except Exception as e:
            logger.error(f"Payment outbox run failed: {type(e).__name__}")
        await asyncio.sleep(OUTBOX_INTERVAL)


def create_app() -> FastAPI:
    if is_production() and not os.environ.get("IE_JWT_SECRET"):
        raise RuntimeError("IE_JWT_SECRET must be set when IE_ENV=prod (sessions would not survive restarts)")

    # One composition root per app: no route reads a module global (paid-path §3.3).
    services = composition.build_services()
    store, hub, auth, billing = services.store, services.hub, services.auth, services.billing
    event_bus, audit_log, price_collector = services.event_bus, services.audit_log, services.price_collector
    model_registry = ModelRegistry()
    capability_cache = ModelCapabilityCache()

    from .ticker_catalog import SnapshotCache
    from pathlib import Path
    ticker_repo = os.environ.get("IE_TICKER_REPOSITORY", "")
    ticker_cache = SnapshotCache(Path(os.environ.get("IE_TICKER_CACHE_PATH", "~/.inference-exchange/ticker-cache.json")).expanduser())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from .dependencies import outcome_cleanup_loop
        app.state.ticker_cache = ticker_cache
        ticker_task = asyncio.create_task(ticker_cache.run(ticker_repo)) if ticker_repo else None
        outcome_task = asyncio.create_task(outcome_cleanup_loop())
        expiry_task = (asyncio.create_task(paid_expiry_loop(services.requests))
                       if services.requests is not None else None)
        outbox_task = (asyncio.create_task(outbox_loop(services.payments))
                       if services.payments is not None else None)
        country_task = asyncio.create_task(country_cleanup_loop())
        # Start attestation challenge background task
        task = asyncio.create_task(attestation_challenge_loop(hub))
        logger.info("Attestation challenge loop started (interval=5m, timeout=30s)")

        # Start reference price collector (IE_PRICE_COLLECTOR=0 disables outbound fetches, e.g. tests/CI)
        price_task = None
        if not ticker_repo and os.environ.get("IE_PRICE_COLLECTOR", "1") != "0":
            price_task = price_collector.start()
            logger.info("Price collector started (interval=30m)")

        yield

        if ticker_task:
            ticker_task.cancel()
            try:
                await ticker_task
            except asyncio.CancelledError:
                pass
        outcome_task.cancel()
        try:
            await outcome_task
        except asyncio.CancelledError:
            pass
        if outbox_task is not None:
            outbox_task.cancel()
            try:
                await outbox_task
            except asyncio.CancelledError:
                pass
        if expiry_task is not None:
            expiry_task.cancel()
            try:
                await expiry_task
            except asyncio.CancelledError:
                pass
            services.requests.wallet.close()
        country_task.cancel()
        try:
            await country_task
        except asyncio.CancelledError:
            pass
        price_collector.stop()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        if price_task is not None:
            try:
                await price_task
            except asyncio.CancelledError:
                pass

    app = FastAPI(
        title="Inference Exchange",
        description="Decentralized private inference marketplace",
        version="0.1.0",
        lifespan=lifespan,
        # OPS-011: no interactive API docs or schema in production (#123)
        **({"docs_url": None, "redoc_url": None, "openapi_url": None} if is_production() else {}),
    )

    # CORS + CSRF origin allowlist. IE_PUBLIC_URL is the deployed origin; IE_ALLOWED_ORIGINS adds extras (comma-separated).
    ALLOWED_ORIGINS = {"http://localhost:3000", "http://localhost:8000"}
    for origin in [os.environ.get("IE_PUBLIC_URL", "")] + os.environ.get("IE_ALLOWED_ORIGINS", "").split(","):
        if origin.strip():
            ALLOWED_ORIGINS.add(origin.strip().rstrip("/"))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(ALLOWED_ORIGINS),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # CSRF protection: on state-changing requests with cookies, verify Origin
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse as StarletteJSONResponse

    class CSRFMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.method in ("POST", "PUT", "DELETE", "PATCH"):
                # Only check if the request uses cookie auth (has ie_session cookie)
                if "ie_session" in request.cookies:
                    origin = request.headers.get("origin", "")
                    referer = request.headers.get("referer", "")
                    # Allow if origin matches, or referer starts with allowed origin, or no origin (same-origin)
                    if origin and origin not in ALLOWED_ORIGINS:
                        if not any(referer.startswith(o) for o in ALLOWED_ORIGINS):
                            return StarletteJSONResponse(
                                {"error": "CSRF check failed"}, status_code=403
                            )
            return await call_next(request)

    app.add_middleware(CSRFMiddleware)

    # AUTH-016: a bad credential is a 401 on every endpoint, never an anonymous fallback
    from .routes_auth import (
        AccountSuspended,
        InvalidCredentials,
        account_suspended_response,
        invalid_credentials_response,
    )

    @app.exception_handler(InvalidCredentials)
    async def _invalid_credentials(_request: Request, _exc: InvalidCredentials):
        return invalid_credentials_response()

    # AUTH-017: a suspended account is a 403 for every session and API key
    @app.exception_handler(AccountSuspended)
    async def _account_suspended(_request: Request, exc: AccountSuspended):
        return account_suspended_response(exc.suspension)

    # ROUTE-011: OCIP errors use the OpenAI error shape, so OpenAI SDKs show the message
    from fastapi.responses import JSONResponse

    from inference_exchange.shared.errors import OCIPError

    @app.exception_handler(OCIPError)
    async def _ocip_error(_request: Request, exc: OCIPError):
        return JSONResponse(
            {"error": {"message": exc.detail["message"], "type": exc.detail["type"], "code": exc.detail["type"]}},
            status_code=exc.status_code,
        )

    app.middleware("http")(metrics_middleware)
    # Added last, so it is outermost and binds this app's services for every scope.
    app.add_middleware(ServicesMiddleware, services=services)
    app.state.services = services
    app.state.ticker_cache = ticker_cache
    app.include_router(metrics_router)

    # Mount consumer API routers
    app.include_router(auth_router)
    app.include_router(github_router)
    app.include_router(exchange_router)
    app.include_router(provider_owner_router)
    app.include_router(admin_router)
    app.include_router(handshake_router)
    app.include_router(confidential_router)
    app.include_router(inference_router)
    app.include_router(payments_router)

    # Provider WebSocket endpoint
    registration_guard = RegistrationGuard()
    WS_MAX_MESSAGE_SIZE = MAX_WS_FRAME_BYTES
    WS_IDLE_TIMEOUT = 300  # 5 min idle = disconnect

    @app.websocket("/ws/provider")
    async def provider_websocket(ws: WebSocket):
        await ws.accept()
        provider_id: str | None = None
        provider_session_id = ""

        # Authenticate provider (PROV-011, #125). Preferred: Authorization: Bearer
        # on the upgrade request. Migration fallback: ?token= for old agents,
        # unless IE_PROVIDER_URL_TOKEN=0. Never log the raw token or URL.
        token = ""
        auth_header = ws.headers.get("authorization", "")
        if auth_header[:7].lower() == "bearer ":
            token = auth_header[7:].strip()
        elif ws.query_params.get("token"):
            if os.environ.get("IE_PROVIDER_URL_TOKEN", "1").strip() == "0":
                await ws.close(code=4003, reason="Provider token in URL is disabled. Send Authorization: Bearer")
                return
            token = ws.query_params.get("token", "")
            logger.warning(
                "Provider used the deprecated ?token= URL credential. "
                "Upgrade the agent to send Authorization: Bearer (#125)."
            )
        token_id = ""
        if token:
            token_info = store.validate_provider_token(token)
            if not token_info:
                await ws.close(code=4003, reason="Invalid provider token")
                return
            if ws.query_params.get("token") and token_info.get("issuance_source") == "self_service":
                await ws.close(code=4003, reason="Self-service provider credentials require Authorization header")
                return
            token_id = token_info["token_id"]
            if token_info.get("node_id"):
                owner_id = store.get_provider_node_owner(
                    token_info["node_id"], token_info["billing_account_id"],
                )
                if not owner_id or store.get_suspension(owner_id):
                    await ws.close(code=4003, reason="Provider owner unavailable")
                    return
            logger.info(f"Provider authenticated: {token_info['name']} ({token_id})")
        else:
            # P6: never grant unauthenticated provider access in production,
            # including a fresh database with no provider tokens provisioned.
            token_count = len(store.list_provider_tokens())
            if is_production() or token_count > 0:
                await ws.close(code=4003, reason="Provider token required. Create one via POST /v1/admin/provider-tokens")
                return
            # Development only: allow bootstrap with an empty token table.

        # A credential cannot exhaust admission with repeated reconnect attempts.
        if token and not registration_guard.allow(token_info["token_hash"]):
            await ws.close(code=4008, reason="Too many registration attempts")
            return
        if not registration_guard.begin():
            await ws.close(code=1013, reason="Too many pending registrations")
            return
        registration_pending = True

        try:
            # Registration is the first message. Reject it before modifying hub state.
            try:
                raw = await asyncio.wait_for(
                    ws.receive_text(), timeout=REGISTER_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                await ws.close(code=4008, reason="Registration timeout")
                return
            try:
                reg = parse_provider_registration(raw)
            except RegistrationRejected:
                await ws.close(code=4002, reason="Invalid provider registration")
                return
            # Close the interval between handshake validation and hub registration.
            # Revoked/suspended credentials cannot become newly routable providers.
            if token and not store.provider_credential_is_active(token_info["token_hash"], token_id):
                await ws.close(code=4003, reason="Provider credential no longer active")
                return
            provider_id = hub.register_provider(ws, reg)
            registration_guard.finish()
            registration_pending = False
            live_provider = hub._providers[provider_id]
            live_provider.network_country = trusted_country(ws.headers)
            provider_session_id = live_provider.session_id
            live_provider.token_id = token_id
            # Bind new earnings to the authenticated credential, never the
            # self-reported name or reusable provider-N WebSocket ID.
            # Credential-free dev bootstrap gets a one-session account only.
            live_provider.billing_account_id = (
                token_info["billing_account_id"] if token else "provider-dev-" + secrets.token_hex(16)
            )

            # Send registration confirmation
            confirmed = RegisteredMessage(
                provider_id=provider_id,
                confidence_level=reg.capabilities.trust_level.value,
            )
            await ws.send_json(confirmed.model_dump())

            # HF hash verification
            model_verified = verify_model_hash(model_registry, reg)
            if provider_id in hub._providers:
                hub._providers[provider_id].model_verified = model_verified
                hub._providers[provider_id].model_identity = reg.model_identity or {}

                # Resolve model capabilities (HF lookup + three-source merge)
                try:
                    caps = capability_cache.resolve(reg.capabilities, reg.model_identity)
                    hub._providers[provider_id].model_capabilities = caps
                except Exception as e:
                    logger.warning(f"Capability resolution failed for {reg.provider_name}: {e}")

            # Create billing account + log connection
            billing.get_or_create_provider(live_provider.billing_account_id, reg.provider_name)
            store.log_provider_connect(
                provider_id, reg.provider_name,
                reg.capabilities.hardware,
                reg.capabilities.trust_level.value,
                reg.capabilities.price_per_mtok_output,
                reg.capabilities.measured_tps,
                provider_account_id=live_provider.billing_account_id,
                session_id=live_provider.session_id,
            )

            # Publish provider_connect event
            event_bus.publish({
                "type": "provider_connect",
                "provider": reg.provider_name,
                "provider_id": provider_id,
                "models": reg.capabilities.models,
                "trust_level": reg.capabilities.trust_level.value,
            })

            # Main message loop
            while True:
                try:
                    raw = await asyncio.wait_for(ws.receive_text(), timeout=WS_IDLE_TIMEOUT)
                except asyncio.TimeoutError:
                    logger.warning(f"Provider {provider_id}: idle timeout ({WS_IDLE_TIMEOUT}s), disconnecting")
                    break
                if len(raw) > WS_MAX_MESSAGE_SIZE:
                    logger.warning(f"Provider {provider_id}: message too large ({len(raw)} bytes)")
                    continue
                data = json.loads(raw)
                msg_type = data.get("type")

                if msg_type == MessageType.HEARTBEAT:
                    hb = HeartbeatMessage(**data)
                    hub.handle_heartbeat(provider_id, hb)

                elif msg_type == MessageType.ATTESTATION_RESPONSE:
                    hub.handle_attestation_response(provider_id, data)
                    # Publish attestation event
                    if provider_id in hub._providers:
                        p = hub._providers[provider_id]
                        event_bus.publish({
                            "type": "attestation",
                            "provider": p.name,
                            "provider_id": provider_id,
                            "status": p.attestation_status,
                        })
                        # Audit log
                        resp = AttestationResponse(**data)
                        audit_log.log_attestation(
                            provider_id=provider_id,
                            provider_name=p.name,
                            status=p.attestation_status,
                            sip_enabled=resp.sip_enabled,
                            hardened_runtime=resp.hardened_runtime,
                            pt_deny_attach=resp.pt_deny_attach,
                            agent_hash=resp.agent_binary_hash,
                            server_hash=resp.server_binary_hash,
                            platform=resp.platform,
                        )

                elif msg_type in (
                    MessageType.INFERENCE_RESPONSE,
                    MessageType.INFERENCE_DONE,
                    MessageType.INFERENCE_ERROR,
                ):
                    hub.handle_provider_message(provider_id, data)

                else:
                    logger.warning(f"Unknown message type from {provider_id}: {msg_type}")

        except WebSocketDisconnect:
            pass
        except Exception as e:
            logger.error(f"Provider WebSocket error: {e}")
        finally:
            if registration_pending:
                registration_guard.finish()
            if provider_id:
                live = hub._providers.get(provider_id)
                name = live.name if live else provider_id
                hub.disconnect_provider(provider_id)
                # Keep the session nonce even if admin force_disconnect already
                # removed this connection from the in-memory hub (#136).
                store.log_provider_disconnect(provider_id, session_id=provider_session_id)
                event_bus.publish({
                    "type": "provider_disconnect",
                    "provider": name,
                    "provider_id": provider_id,
                })

    # Dashboard real-time event feed
    @app.websocket("/ws/events")
    async def events_websocket(ws: WebSocket):
        await ws.accept()
        queue = event_bus.subscribe()
        try:
            while True:
                event = await queue.get()
                await ws.send_json(public_event(event))
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            event_bus.unsubscribe(queue)

    # Health / info endpoints
    @app.get("/health")
    async def health(raw_request: Request):
        result = {
            "status": "ok",
            "providers": hub.provider_count,
            "models": hub.available_models,
        }
        # Shared anonymous key, dev only; in prod users must sign in
        if raw_request.query_params.get("include_key") == "1" and not is_production():
            # Only available on first run. Never rotate or disclose stored hashes
            # to recreate a key after a restart.
            if auth.default_key is not None:
                result["default_api_key"] = auth.default_key
            else:
                result["default_api_key_note"] = (
                    "Existing default key preserved; raw value unavailable. "
                    "Create an additional key explicitly if needed."
                )
        return result

    @app.get("/readiness")
    async def readiness():
        """Readiness probe for orchestrators (Fly.io, k8s)."""
        return {"ready": True, "providers": hub.provider_count}

    # Serve web UI at root
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")

    return app


def main():
    config = CoordinatorConfig()
    logger.info(f"Starting Inference Exchange coordinator on {config.host}:{config.port}")
    app = create_app()
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_config=uvicorn_log_config(),  # redact ?token= in access logs (#125)
        timeout_graceful_shutdown=10,  # 10s drain for in-flight requests
        ws_max_size=MAX_WS_FRAME_BYTES,  # enforce before receiving a full frame (#147)
    )


if __name__ == "__main__":
    main()
