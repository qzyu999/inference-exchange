"""Pay -> infer -> partial refund through the real coordinator (#297 slice 7).

Real HTTP to IE, real PostgreSQL, a real HTTP mock of Stripe and a real HTTP
mock vendor. No live keys. This is the flow #297 asks for in processor test mode.
"""


import httpx
import pg
import pytest

from inference_exchange.coordinator.supply.vendors.registry import VendorRegistry
from mock_stripe import MockStripe
from mock_vendor import MockVendor
from test_mock_provider_e2e import Coordinator, _free_port

pytestmark = [pytest.mark.skipif(not pg.url(), reason="needs PostgreSQL: set IE_TEST_DATABASE_URL")]

MODEL = "ie/deepseek-v4.1-flash"


@pytest.fixture
def stack(monkeypatch, request):
    stripe, vendor = MockStripe().start(), MockVendor().start()
    schemas = pg.Schemas(pg.url(), request.node.nodeid)
    for k, v in {"IE_ENV": "dev", "IE_DATABASE_URL": schemas.for_path("e2e"),
                 "IE_STRIPE_SECRET_KEY": stripe.api_key, "IE_STRIPE_WEBHOOK_SECRET": stripe.webhook_secret,
                 "IE_STRIPE_API_BASE": stripe.base_url, "IE_VENDOR_MOCK_KEY": vendor.key}.items():
        monkeypatch.setenv(k, v)
    c = Coordinator(_free_port())
    c.start()
    s = c._server.config.app.state.services
    reg = VendorRegistry(s.requests.wallet)
    reg.upsert_vendor("mock", display_name="Mock", base_url=vendor.base_url, secret_env="IE_VENDOR_MOCK_KEY")
    reg.add_route("mock", model=MODEL, vendor_model="v/m", price_input="1", price_output="2")
    reg.approve("mock", approved=True)
    reg.record_contract_pass("mock")
    key = httpx.get(f"{c.base}/health?include_key=1").json()["default_api_key"]
    c.h = {"authorization": f"Bearer {key}"}
    c.stripe, c.vendor, c.services = stripe, vendor, s
    c.hook = f"{c.base}/v1/billing/webhooks/stripe"
    yield c
    c.stop()
    stripe.stop()
    vendor.stop()
    schemas.drop()


def balance(c):
    return httpx.get(f"{c.base}/v1/exchange/balance", headers=c.h).json()


def test_pay_infer_partial_refund_reconciles(stack):
    c = stack
    before = balance(c)
    order = httpx.post(f"{c.base}/v1/billing/checkout", headers=c.h, json={"amount_micro": 5_000_000}).json()
    assert order["checkout_url"].startswith(c.stripe.base_url) and order["mode"] == "test"

    event = c.stripe.complete_checkout(c.stripe.sessions and next(iter(c.stripe.sessions)))
    assert c.stripe.deliver(c.hook, event).json()["status"] == "processed"
    assert c.stripe.deliver(c.hook, event).json()["status"] == "duplicate"
    assert balance(c)["paid_usd"] == 5.0

    r = httpx.post(f"{c.base}/v1/chat/completions", headers=c.h, timeout=30, json={
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 20,
        "ocip_min_confidence": "open", "ocip_allow_external": True})
    assert r.status_code == 200, r.text
    charged = r.json()["ie_receipt"]["charge_micro"]
    assert balance(c)["total_spent_usd"] * 1_000_000 == pytest.approx(charged)

    # Sponsored alpha credit is spent first (D2), so all paid credit is still refundable.
    refundable = int(round(balance(c)["refundable_usd"] * 1_000_000))
    assert refundable == 5_000_000
    refund = httpx.post(f"{c.base}/v1/billing/refunds", headers=c.h, json={"amount_micro": 3_000_000}).json()
    assert refund["phase"] == "pending"
    c.services.payments.run_outbox()
    got = httpx.get(f"{c.base}/v1/billing/refunds/{refund['refund_id']}", headers=c.h).json()
    assert got["phase"] == "succeeded" and c.stripe.refunds_created == 1
    assert [r["amount"] for r in c.stripe.refunds.values()] == [300]  # cents on the rail
    assert balance(c)["paid_usd"] == 2.0
    assert c.services.requests.wallet.check_invariants() == []
    assert before["sponsored_usd"] * 1_000_000 - charged == pytest.approx(balance(c)["sponsored_usd"] * 1_000_000)


def test_webhook_with_a_bad_signature_is_400_and_credits_nothing(stack):
    c = stack
    httpx.post(f"{c.base}/v1/billing/checkout", headers=c.h, json={"amount_micro": 5_000_000})
    event = c.stripe.complete_checkout(next(iter(c.stripe.sessions)))
    assert c.stripe.deliver(c.hook, event, secret="whsec_attacker").status_code == 400
    assert balance(c)["paid_usd"] == 0


def test_refunds_and_orders_are_private_to_the_owner(stack):
    c = stack
    httpx.post(f"{c.base}/v1/billing/checkout", headers=c.h, json={"amount_micro": 5_000_000})
    c.stripe.deliver(c.hook, c.stripe.complete_checkout(next(iter(c.stripe.sessions))))
    rid = httpx.post(f"{c.base}/v1/billing/refunds", headers=c.h, json={"amount_micro": 1_000_000}).json()["refund_id"]
    other = {"authorization": "Bearer " + httpx.post(f"{c.base}/v1/auth/keys", json={"name": "o"}).json()["api_key"]}
    assert httpx.get(f"{c.base}/v1/billing/refunds/{rid}", headers=other).status_code == 404
    assert httpx.get(f"{c.base}/v1/billing/orders", headers=other).json()["orders"] == []


def test_a_refund_above_unused_paid_credit_is_refused(stack):
    c = stack
    httpx.post(f"{c.base}/v1/billing/checkout", headers=c.h, json={"amount_micro": 2_000_000})
    c.stripe.deliver(c.hook, c.stripe.complete_checkout(next(iter(c.stripe.sessions))))
    r = httpx.post(f"{c.base}/v1/billing/refunds", headers=c.h, json={"amount_micro": 2_010_000})
    assert r.status_code == 400 and r.json()["error"]["code"] == "not_refundable"


def test_a_lost_dispute_on_spent_credit_blocks_paid_requests(stack):
    c = stack
    w = c.services.requests.wallet
    c.services.requests.ensure_account("default-consumer")
    # Spend the sponsored alpha credit so the payment funds the next request.
    left = w.balances("default-consumer")["sponsored"]
    w.reserve("burn", "default-consumer", left, mode="test")
    w.settle("burn", left)
    httpx.post(f"{c.base}/v1/billing/checkout", headers=c.h, json={"amount_micro": 1_000_000})
    paid = c.stripe.complete_checkout(next(iter(c.stripe.sessions)))
    c.stripe.deliver(c.hook, paid)
    w.reserve("spend", "default-consumer", 900_000, mode="test")
    w.settle("spend", 900_000)
    dispute = c.stripe.open_dispute(paid["data"]["object"]["payment_intent"], 100)
    c.stripe.deliver(c.hook, dispute)
    r = httpx.post(f"{c.base}/v1/chat/completions", headers=c.h, timeout=30, json={
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 5,
        "ocip_min_confidence": "open", "ocip_allow_external": True})
    assert r.status_code == 402 and r.json()["error"]["code"] == "account_blocked"
    assert c.vendor.calls == []
