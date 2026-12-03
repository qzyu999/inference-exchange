"""Composition root: every stateful coordinator object, built once per app.

`create_app()` calls `build_services()` and stores the result on
`app.state.services`. `ServicesMiddleware` binds it to the current context for
every HTTP, WebSocket and lifespan scope, so code that runs for that app,
including tasks it starts, reads that app's objects through `current()`.
Two apps in one process share no mutable state (paid-path design §3.3).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .audit_log import AuditLog
from .context import bind, current, unbind  # noqa: F401 (current is re-exported)
from .country_activity import CountryActivity
from .event_bus import EventBus
from .metrics import Metrics
from .operator_controls import OperatorControls
from .provider_hub import ProviderHub
from .rate_limiter import RateLimiter
from .reputation import ReputationTracker
from .store import Store
from .tps_tracker import TPSTracker
from .traces import TraceLog


@dataclass
class Services:
    store: Store
    hub: ProviderHub
    auth: Any
    billing: Any
    tps: TPSTracker
    reputation: ReputationTracker
    event_bus: EventBus
    audit_log: AuditLog
    traces: TraceLog
    rate_limiter: RateLimiter
    controls: OperatorControls
    country_activity: CountryActivity
    metrics: Metrics
    price_collector: Any = None
    auth_attempts: dict[str, list[float]] = field(default_factory=dict)
    # The paid path (#297 slice 5). None on SQLite: requests use the legacy
    # post-pay path until the database moves to PostgreSQL (decision 0008).
    requests: Any = None
    vendors: Any = None  # hosted vendors (decision 0011); needs PostgreSQL
    payments: Any = None  # payment rails (slice 7); needs PostgreSQL and a configured rail


def build_services(store: Store | None = None) -> Services:
    from .main import StoreAuthAdapter, StoreBillingAdapter
    from .price_collector import PriceCollector

    store = Store() if store is None else store
    services = Services(
        store=store,
        hub=ProviderHub(),
        auth=StoreAuthAdapter(store),
        billing=StoreBillingAdapter(store),
        tps=TPSTracker(),
        reputation=ReputationTracker(),
        event_bus=EventBus(),
        audit_log=AuditLog(),
        traces=TraceLog(store),
        rate_limiter=RateLimiter(),
        controls=OperatorControls(),
        country_activity=CountryActivity(),
        metrics=Metrics(),
    )
    services.price_collector = PriceCollector(store=store)
    services.hub.reputation_fn = services.reputation.get_score
    if store.backend == "postgres":
        from .paid.requests import RequestService
        from .paid.wallet import Wallet

        def legacy_balance(account_id: str) -> int | None:
            account = store.get_account(account_id)
            return account["balance_micro"] if account else None

        # Simulated alpha credit is test mode (decision 0010). Live mode starts with a payment rail.
        from .supply.vendors.service import VendorService
        wallet = Wallet(store.database_url)
        services.requests = RequestService(wallet, mode="test", legacy_balance=legacy_balance)
        services.vendors = VendorService(wallet)
        services.payments = build_payments(wallet, mode=services.requests.mode)
    return services


def build_payments(wallet, *, mode: str):
    """Rails come from the environment: IE_STRIPE_SECRET_KEY and IE_STRIPE_WEBHOOK_SECRET.

    Test mode accepts only `sk_test_` keys, so test traffic can never move real
    money (decision 0010). IE_STRIPE_API_BASE points the adapter at a mock.
    """
    import os

    from .paid.payments import PaymentService
    from .paid.rails.stripe import DEFAULT_BASE, StripeRail

    key, secret = os.environ.get("IE_STRIPE_SECRET_KEY", ""), os.environ.get("IE_STRIPE_WEBHOOK_SECRET", "")
    if not key or not secret:
        return None
    if mode == "test" and not key.startswith("sk_test_"):
        raise RuntimeError("Test mode needs a Stripe test key (sk_test_...)")
    public = os.environ.get("IE_PUBLIC_URL", "https://example.invalid").rstrip("/")
    rail = StripeRail(api_key=key, webhook_secret=secret,
                      base_url=os.environ.get("IE_STRIPE_API_BASE", DEFAULT_BASE),
                      success_url=f"{public}/billing?paid=1", cancel_url=f"{public}/billing?cancelled=1")
    return PaymentService(wallet, {"stripe": rail}, mode=mode)


class ServicesMiddleware:
    """Pure ASGI middleware, so it covers websocket and lifespan scopes too."""

    def __init__(self, app, services: Services):
        self.app = app
        self.services = services

    async def __call__(self, scope, receive, send):
        token = bind(self.services)
        try:
            await self.app(scope, receive, send)
        finally:
            unbind(token)
