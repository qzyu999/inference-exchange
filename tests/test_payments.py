"""Payments, refunds and disputes against a mock Stripe API (#297 slice 7). Needs PostgreSQL.

The rail adapter, inbox, outbox and wallet run for real. The mock follows
Stripe's request format, idempotency keys and webhook signatures.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pg
import pytest

from inference_exchange.coordinator.paid.limits import Limits
from inference_exchange.coordinator.paid.payments import PaymentError, PaymentService
from inference_exchange.coordinator.paid.rails.stripe import StripeRail
from inference_exchange.coordinator.paid.wallet import InsufficientFunds, Wallet
from mock_stripe import MockStripe, sign

pytestmark = [
    pytest.mark.skipif(not pg.url(), reason="needs PostgreSQL: set IE_TEST_DATABASE_URL"),
    pytest.mark.sqlite_only,  # opens its own schema
]

MICRO_PER_CENT = 10_000


@pytest.fixture
def stripe():
    s = MockStripe().start()
    yield s
    s.stop()


@pytest.fixture
def pay(request, stripe):
    schemas = pg.Schemas(pg.url(), request.node.nodeid)
    w = Wallet(schemas.for_path("pay"))
    rail = StripeRail(api_key=stripe.api_key, webhook_secret=stripe.webhook_secret, base_url=stripe.base_url)
    svc = PaymentService(w, {"stripe": rail}, mode="test")
    w.open_account("alice", mode="test")
    w.open_account("bob", mode="test")
    yield svc
    w.close()
    schemas.drop()


def webhook(svc, event, *, secret=None, ts=None):
    payload = json.dumps(event).encode()
    return svc.receive("stripe", payload, {"stripe-signature": sign(payload, secret or svc.rails["stripe"].webhook_secret, ts)})


def funded(svc, stripe, account="alice", cents=1000):
    order = svc.create_funding(account, cents * MICRO_PER_CENT, rail="stripe")
    event = stripe.complete_checkout(order.rail_ref)
    assert webhook(svc, event) == "processed"
    return order, event


# --- Funding (BILL-021) -------------------------------------------------------

def test_checkout_credits_once_after_a_verified_webhook(pay, stripe):
    order = pay.create_funding("alice", 10_000_000, rail="stripe")
    assert order.checkout_url.startswith(stripe.base_url) and pay.wallet.balances("alice")["paid"] == 0
    event = stripe.complete_checkout(order.rail_ref)
    assert webhook(pay, event) == "processed"
    assert webhook(pay, event) == "duplicate"  # redelivery
    assert pay.wallet.balances("alice")["paid"] == 10_000_000
    assert pay.order(order.order_id)["status"] == "paid"


def test_concurrent_deliveries_of_one_event_credit_once(pay, stripe):
    order = pay.create_funding("alice", 5_000_000, rail="stripe")
    event = stripe.complete_checkout(order.rail_ref)
    gate = threading.Barrier(8)

    def go(_):
        gate.wait()
        return webhook(pay, event)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(go, range(8)))
    assert results.count("processed") == 1 and pay.wallet.balances("alice")["paid"] == 5_000_000


def test_a_second_event_for_the_same_payment_credits_once(pay, stripe):
    """Distinct event IDs describing one payment (Stripe can send both)."""
    order = pay.create_funding("alice", 5_000_000, rail="stripe")
    first = stripe.complete_checkout(order.rail_ref)
    webhook(pay, first)
    second = stripe.event("checkout.session.async_payment_succeeded", first["data"]["object"])
    webhook(pay, second)
    assert pay.wallet.balances("alice")["paid"] == 5_000_000


def test_bad_signature_old_timestamp_and_unknown_order_never_credit(pay, stripe):
    order = pay.create_funding("alice", 5_000_000, rail="stripe")
    event = stripe.complete_checkout(order.rail_ref)
    with pytest.raises(PaymentError, match="signature"):
        webhook(pay, event, secret="whsec_wrong")
    with pytest.raises(PaymentError, match="signature"):
        webhook(pay, event, ts=int(time.time()) - 3600)
    stranger = stripe.event("checkout.session.completed",
                            {**event["data"]["object"], "id": "cs_test_unknown", "client_reference_id": "nope"})
    assert webhook(pay, stranger) == "needs_review"
    assert pay.wallet.balances("alice")["paid"] == 0


def test_an_amount_or_currency_that_does_not_match_the_order_needs_review(pay, stripe):
    order = pay.create_funding("alice", 5_000_000, rail="stripe")
    assert webhook(pay, stripe.complete_checkout(order.rail_ref, amount_total=499)) == "needs_review"
    other = pay.create_funding("alice", 5_000_000, rail="stripe")
    assert webhook(pay, stripe.complete_checkout(other.rail_ref, currency="eur")) == "needs_review"
    assert pay.wallet.balances("alice")["paid"] == 0
    assert {o["status"] for o in pay.orders("alice")} == {"needs_review"}


def test_an_expired_checkout_credits_nothing(pay, stripe):
    order = pay.create_funding("alice", 5_000_000, rail="stripe")
    assert webhook(pay, stripe.expire_checkout(order.rail_ref)) == "processed"
    assert pay.order(order.order_id)["status"] == "expired" and pay.wallet.balances("alice")["paid"] == 0


def test_funding_respects_the_account_balance_cap(pay, stripe):
    Limits(pay.wallet).set("account_balance_micro", "test", 15_000_000, actor="t")
    funded(pay, stripe, cents=1000)
    with pytest.raises(PaymentError, match="balance cap"):
        pay.create_funding("alice", 6_000_000, rail="stripe")
    pay.create_funding("alice", 5_000_000, rail="stripe")


def test_amounts_are_whole_cents(pay):
    with pytest.raises(PaymentError, match="cents"):
        pay.create_funding("alice", 1_234_567, rail="stripe")
    with pytest.raises(PaymentError):
        pay.create_funding("alice", 0, rail="stripe")


# --- Refunds (BILL-020, BILL-022) ------------------------------------------------

def test_refund_unused_paid_credit_once(pay, stripe):
    funded(pay, stripe, cents=1000)
    pay.wallet.reserve("r1", "alice", 2_000_000, mode="test")
    pay.wallet.settle("r1", 2_000_000)
    refund = pay.request_refund("alice", 8_000_000)
    assert pay.wallet.balances("alice")["available"] == 0  # held while pending
    pay.run_outbox()
    assert stripe.refunds_created == 1 and refund.refund_id
    assert pay.refund(refund.refund_id)["phase"] == "succeeded"
    assert pay.wallet.balances("alice") == {"sponsored": 0, "paid": 0, "held": 0, "available": 0, "refundable": 0}
    assert pay.wallet.check_invariants() == []


def test_refund_never_pays_out_sponsored_or_held_credit(pay, stripe):
    pay.wallet.grant_sponsored("alice", 50_000_000, key="g", mode="test")
    funded(pay, stripe, cents=1000)
    pay.wallet.reserve("r1", "alice", 50_000_000 + 4_000_000, mode="test")  # sponsored first, then 4 of paid
    assert pay.wallet.balances("alice")["refundable"] == 6_000_000
    with pytest.raises(InsufficientFunds):
        pay.request_refund("alice", 6_010_000)  # one whole cent more than the unheld paid credit
    pay.request_refund("alice", 6_000_000)


def test_a_pending_refund_holds_its_credit_against_new_spend(pay, stripe):
    """Refunds.tla Free: a request cannot spend credit a refund has reserved."""
    funded(pay, stripe, cents=1000)
    pay.request_refund("alice", 7_000_000)
    with pytest.raises(InsufficientFunds):
        pay.wallet.reserve("r1", "alice", 3_010_000, mode="test")
    pay.wallet.reserve("r1", "alice", 3_000_000, mode="test")
    assert pay.wallet.check_invariants() == []


def test_an_open_dispute_holds_its_credit_against_new_spend(pay, stripe):
    order, event = funded(pay, stripe, cents=1000)
    webhook(pay, stripe.open_dispute(event["data"]["object"]["payment_intent"], 400))
    with pytest.raises(InsufficientFunds):
        pay.wallet.reserve("r1", "alice", 6_010_000, mode="test")


def test_refund_racing_spend_never_overdraws(pay, stripe):
    funded(pay, stripe, cents=1000)
    gate = threading.Barrier(2)

    def refund():
        gate.wait()
        try:
            pay.request_refund("alice", 10_000_000)
            return "refund"
        except InsufficientFunds:
            return "refused"

    def spend():
        gate.wait()
        try:
            pay.wallet.reserve("r1", "alice", 10_000_000, mode="test")
            return "spend"
        except InsufficientFunds:
            return "refused"

    with ThreadPoolExecutor(2) as ex:
        results = sorted(f.result(timeout=30) for f in [ex.submit(refund), ex.submit(spend)])
    assert results in (["refund", "refused"], ["refused", "spend"])
    assert pay.wallet.check_invariants() == []


def test_lost_refund_reply_and_expired_key_still_refund_once(pay, stripe):
    """Refunds.tla SendRefund: the retry finds the refund by IE's ID, not by the expired key."""
    funded(pay, stripe, cents=1000)
    refund = pay.request_refund("alice", 3_000_000)
    stripe.fail_next_refund_response = True
    pay.run_outbox()  # Stripe made the refund; IE did not see the reply
    assert pay.refund(refund.refund_id)["phase"] == "pending"
    stripe.expire_idempotency_keys()
    pay.run_outbox(now=time.time() + 3600)  # the retry after backoff
    assert stripe.refunds_created == 1 and stripe.refund_calls == 1
    assert pay.refund(refund.refund_id)["phase"] == "succeeded"


def test_a_requeued_refund_that_already_succeeded_debits_once(pay, stripe):
    """An operator requeues a finished outbox row: the lookup finds the refund, the part is final."""
    funded(pay, stripe, cents=1000)
    refund = pay.request_refund("alice", 2_000_000)
    pay.run_outbox()
    pay.wallet._sql("UPDATE outbox SET status = 'queued', next_at = 0")
    pay.run_outbox(now=time.time() + 3600)
    assert stripe.refunds_created == 1
    assert pay.wallet.balances("alice")["paid"] == 8_000_000
    assert pay.refund(refund.refund_id)["phase"] == "succeeded" and pay.wallet.check_invariants() == []


def test_a_crash_after_the_refund_commit_sends_on_the_next_run(pay, stripe):
    funded(pay, stripe, cents=1000)
    refund = pay.request_refund("alice", 1_000_000)
    assert stripe.refund_calls == 0  # no external call inside the transaction
    fresh = PaymentService(pay.wallet, pay.rails, mode="test")  # a restarted worker
    fresh.run_outbox()
    assert pay.refund(refund.refund_id)["phase"] == "succeeded"


def test_a_failed_refund_returns_the_credit(pay, stripe):
    funded(pay, stripe, cents=1000)
    stripe.refund_outcome = "failed"
    refund = pay.request_refund("alice", 4_000_000)
    pay.run_outbox()
    assert pay.refund(refund.refund_id)["phase"] == "failed"
    assert pay.wallet.balances("alice")["available"] == 10_000_000


def test_a_refund_draws_from_the_lot_it_returns_to(pay, stripe):
    """One Stripe payment per lot; a refund larger than one lot is split per lot."""
    funded(pay, stripe, cents=500)
    funded(pay, stripe, cents=500)
    refund = pay.request_refund("alice", 8_000_000)
    pay.run_outbox()
    parts = pay.refund(refund.refund_id)["parts"]
    assert sorted(p["amount_micro"] for p in parts) == [3_000_000, 5_000_000]
    assert len({p["rail_ref"] for p in parts}) == 2 and stripe.refunds_created == 2


def test_rail_outage_leaves_the_refund_queued_then_sends(pay, stripe):
    funded(pay, stripe, cents=1000)
    refund = pay.request_refund("alice", 1_000_000)
    stripe.down = True
    pay.run_outbox()
    assert pay.refund(refund.refund_id)["phase"] == "pending"
    stripe.down = False
    pay.run_outbox(now=time.time() + 3600)
    assert pay.refund(refund.refund_id)["phase"] == "succeeded"


# --- Disputes (D19) -------------------------------------------------------------------

def test_dispute_on_unspent_credit_holds_it_and_won_releases_it(pay, stripe):
    order, event = funded(pay, stripe, cents=1000)
    dispute = stripe.open_dispute(event["data"]["object"]["payment_intent"], 400)
    webhook(pay, dispute)
    assert pay.wallet.balances("alice")["available"] == 6_000_000
    assert not pay.admission_blocked("alice")
    webhook(pay, stripe.close_dispute(dispute, won=True))
    assert pay.wallet.balances("alice")["available"] == 10_000_000


def test_dispute_on_spent_credit_blocks_paid_admission_and_never_touches_others(pay, stripe):
    order, event = funded(pay, stripe, cents=1000)
    funded(pay, stripe, account="bob", cents=1000)
    pay.wallet.reserve("r1", "alice", 9_000_000, mode="test")
    pay.wallet.settle("r1", 9_000_000)
    dispute = stripe.open_dispute(event["data"]["object"]["payment_intent"], 1000)
    webhook(pay, dispute)
    assert pay.admission_blocked("alice")
    with pytest.raises(PaymentError, match="blocked"):
        pay.request_refund("alice", 1)
    lost = stripe.close_dispute(dispute, won=False)
    webhook(pay, lost)
    webhook(pay, lost)  # the same event again: the inbox drops it
    webhook(pay, stripe.close_dispute(dispute, won=False))  # a new event ID for the same close
    assert pay.wallet.balances("alice")["paid"] == 0
    assert pay.shortfall("alice") == 9_000_000 and pay.admission_blocked("alice")
    assert pay.wallet.balances("bob")["paid"] == 10_000_000
    assert pay.wallet.check_invariants() == []


def test_dispute_close_before_open_is_applied_once_in_order(pay, stripe):
    order, event = funded(pay, stripe, cents=1000)
    dispute = stripe.open_dispute(event["data"]["object"]["payment_intent"], 400)
    closed = stripe.close_dispute(dispute, won=False)
    assert webhook(pay, closed) == "deferred"  # out of order: wait for the opening
    webhook(pay, dispute)
    pay.replay_deferred()
    assert pay.wallet.balances("alice")["paid"] == 6_000_000


# --- #344 review --------------------------------------------------------------------

def test_344_open_checkouts_count_against_the_balance_cap(pay, stripe):
    """BILL-024: two open $15 checkouts cannot both pass a $20 cap."""
    Limits(pay.wallet).set("account_balance_micro", "test", 20_000_000, actor="t")
    first = pay.create_funding("alice", 15_000_000, rail="stripe")
    with pytest.raises(PaymentError, match="balance cap"):
        pay.create_funding("alice", 15_000_000, rail="stripe")
    assert webhook(pay, stripe.complete_checkout(first.rail_ref)) == "processed"
    pay.create_funding("alice", 5_000_000, rail="stripe")  # paid 15 + open 5 = 20: allowed


def test_344_an_expired_checkout_frees_its_cap_headroom(pay, stripe):
    Limits(pay.wallet).set("account_balance_micro", "test", 20_000_000, actor="t")
    first = pay.create_funding("alice", 15_000_000, rail="stripe")
    assert webhook(pay, stripe.expire_checkout(first.rail_ref)) == "processed"
    pay.create_funding("alice", 15_000_000, rail="stripe")


def test_344_concurrent_checkouts_cannot_pass_the_cap_together(pay):
    Limits(pay.wallet).set("account_balance_micro", "test", 20_000_000, actor="t")

    def try_one(_):
        try:
            pay.create_funding("alice", 15_000_000, rail="stripe")
            return "ok"
        except PaymentError:
            return "refused"

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(try_one, range(4)))
    assert results.count("ok") == 1


def test_344_an_event_stored_but_not_processed_is_recovered(pay, stripe):
    """A crash after the inbox insert must not lose the payment (BILL-021)."""
    order = pay.create_funding("alice", 10_000_000, rail="stripe")
    event = stripe.complete_checkout(order.rail_ref)
    real = pay._process
    pay._process = lambda *a, **k: (_ for _ in ()).throw(SystemExit("crash after the insert"))
    with pytest.raises(SystemExit):
        webhook(pay, event)
    pay._process = real
    assert webhook(pay, event) == "duplicate"  # Stripe's retry
    assert pay.wallet.balances("alice")["paid"] == 0
    assert pay.replay_pending(stale_after=0) == 1  # the background loop picks it up
    assert pay.wallet.balances("alice")["paid"] == 10_000_000
    assert pay.replay_pending(stale_after=0) == 0  # processed once
