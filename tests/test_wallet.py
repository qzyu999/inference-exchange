"""Wallet on PostgreSQL: postings, lots and holds (#297 slice 4, decision 0009).

The invariants are the ones formal/paid/Ledger.tla checks: no overspend,
conservation per lot, books balance, charge within hold, holds match
allocations and terminal stability. Here they are checked on the real
database, after concurrent and randomised command sequences.
"""

import threading
from concurrent.futures import ThreadPoolExecutor

import pg
import psycopg
import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from inference_exchange.coordinator.paid.wallet import (
    InsufficientFunds,
    ModeMismatch,
    Wallet,
    WalletError,
)

pytestmark = [
    pytest.mark.skipif(not pg.url(), reason="the wallet needs PostgreSQL: set IE_TEST_DATABASE_URL"),
    pytest.mark.sqlite_only,  # opens its own schema; the Store routing fixture is not needed
]


@pytest.fixture
def wallet(request):
    schemas = pg.Schemas(pg.url(), request.node.nodeid)
    w = Wallet(schemas.for_path("wallet"))
    yield w
    w.close()
    schemas.drop()


def funded(w: Wallet, account="acct-1", *, sponsored=0, paid=0, mode="test"):
    w.open_account(account, mode=mode)
    if sponsored:
        w.grant_sponsored(account, sponsored, key=f"grant-{account}", mode=mode)
    if paid:
        w.credit_payment(account, paid, rail="fake", rail_ref=f"pay-{account}-{paid}", mode=mode)
    return account


# --- Posting rules -----------------------------------------------------------

def test_every_transaction_sums_to_zero_and_postings_are_immutable(wallet):
    acct = funded(wallet, sponsored=30, paid=100)
    wallet.reserve("r1", acct, 100, mode="test")
    wallet.settle("r1", 40)
    assert wallet.unbalanced_transactions() == []
    with pytest.raises(psycopg.Error):
        wallet._sql("UPDATE postings SET amount_micro = 0")
    with pytest.raises(psycopg.Error):
        wallet._sql("DELETE FROM postings")


def test_database_rejects_an_unbalanced_transaction(wallet):
    """The zero-sum rule is a database constraint, not only a Python check."""
    acct = funded(wallet, paid=10)
    lot = wallet.lots(acct)[0]["lot_id"]
    with pytest.raises(psycopg.Error, match="sum to zero"):
        wallet._unbalanced_for_test(acct, lot)


def test_multi_lot_charge_is_one_transaction_with_a_line_per_lot(wallet):
    """The ERD's open question: a charge that draws on two lots (design §6.1 worked example)."""
    acct = funded(wallet, sponsored=30, paid=100)
    wallet.reserve("r1", acct, 100, mode="test")
    wallet.settle("r1", 40)
    lines = wallet.postings_for_request("r1")
    assert sorted((p["kind"], p["amount_micro"]) for p in lines) == [
        ("customer_paid", -10), ("customer_sponsored", -30), ("platform_revenue", 40),
    ]
    assert wallet.balances(acct) == {"sponsored": 0, "paid": 90, "held": 0, "available": 90, "refundable": 90}


# --- Reserve (BILL-015, NoOverspend) ----------------------------------------

def test_reserve_draws_sponsored_first_then_oldest_paid(wallet):
    acct = funded(wallet, sponsored=20)
    wallet.credit_payment(acct, 50, rail="fake", rail_ref="p-old", mode="test")
    wallet.credit_payment(acct, 50, rail="fake", rail_ref="p-new", mode="test")
    wallet.reserve("r1", acct, 60, mode="test")
    alloc = {a["rail_ref"] or "sponsored": a["amount_micro"] for a in wallet.allocations("r1")}
    assert alloc == {"sponsored": 20, "p-old": 40}


def test_reserve_without_funds_raises_and_writes_nothing(wallet):
    acct = funded(wallet, paid=10)
    with pytest.raises(InsufficientFunds):
        wallet.reserve("r1", acct, 11, mode="test")
    assert wallet.allocations("r1") == [] and wallet.request_state("r1") is None


def test_concurrent_reserves_never_overspend(wallet):
    """Twenty requests race for funds that cover exactly five."""
    acct = funded(wallet, paid=500)
    barrier = threading.Barrier(20)

    def attempt(i):
        barrier.wait()
        try:
            wallet.reserve(f"r{i}", acct, 100, mode="test")
            return True
        except InsufficientFunds:
            return False

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(attempt, range(20)))
    assert results.count(True) == 5
    assert wallet.balances(acct)["available"] == 0
    assert wallet.check_invariants() == []


def test_same_request_id_reserves_once(wallet):
    acct = funded(wallet, paid=500)
    wallet.reserve("r1", acct, 100, mode="test")
    with pytest.raises(WalletError, match="already exists"):
        wallet.reserve("r1", acct, 100, mode="test")
    assert wallet.balances(acct)["held"] == 100


# --- Settle (BILL-016, ChargeWithinHold, TerminalStable) ---------------------

def test_settle_caps_at_the_hold_and_reports_the_excess(wallet):
    acct = funded(wallet, paid=500)
    wallet.reserve("r1", acct, 100, mode="test")
    result = wallet.settle("r1", 1_000_000)
    assert (result.charged, result.excess) == (100, 999_900)
    assert wallet.balances(acct)["paid"] == 400


def test_settle_twice_or_after_release_changes_nothing(wallet):
    acct = funded(wallet, paid=500)
    wallet.reserve("r1", acct, 100, mode="test")
    assert wallet.settle("r1", 40).charged == 40
    assert wallet.settle("r1", 40) is None  # duplicate Done
    assert wallet.release("r1") is False    # late release
    wallet.reserve("r2", acct, 100, mode="test")
    assert wallet.release("r2") is True
    assert wallet.settle("r2", 40) is None  # Done after release
    assert wallet.balances(acct)["paid"] == 460
    assert wallet.charges() == 1


def test_concurrent_settle_and_release_one_wins(wallet):
    """The race in design §8.5: Done against client disconnect, 50 times."""
    acct = funded(wallet, paid=10_000)
    for i in range(50):
        rid = f"race-{i}"
        wallet.reserve(rid, acct, 100, mode="test")
        barrier = threading.Barrier(2)

        def settle():
            barrier.wait()
            return wallet.settle(rid, 60)

        def release():
            barrier.wait()
            return wallet.release(rid)

        with ThreadPoolExecutor(max_workers=2) as pool:
            s, r = pool.submit(settle), pool.submit(release)
            settled, released = s.result() is not None, r.result()
        assert settled != released, i  # exactly one wins
    assert wallet.check_invariants() == []


# --- Release ----------------------------------------------------------------

def test_release_returns_the_whole_hold(wallet):
    acct = funded(wallet, sponsored=30, paid=100)
    wallet.reserve("r1", acct, 100, mode="test")
    assert wallet.balances(acct)["available"] == 30
    wallet.release("r1")
    assert wallet.balances(acct) == {"sponsored": 30, "paid": 100, "held": 0, "available": 130, "refundable": 100}


# --- Funding (BILL-021) and modes (BILL-025) ---------------------------------

def test_a_payment_credits_once(wallet):
    acct = funded(wallet)
    assert wallet.credit_payment(acct, 100, rail="fake", rail_ref="pay-1", mode="test") is True
    assert wallet.credit_payment(acct, 100, rail="fake", rail_ref="pay-1", mode="test") is False
    assert wallet.balances(acct)["paid"] == 100


def test_live_and_test_money_never_mix(wallet):
    funded(wallet, "live-acct", paid=100, mode="live")
    with pytest.raises(ModeMismatch):
        wallet.reserve("r1", "live-acct", 10, mode="test")
    with pytest.raises(ModeMismatch):
        wallet.credit_payment("live-acct", 10, rail="fake", rail_ref="x", mode="test")


def test_sponsored_credit_is_never_refundable(wallet):
    acct = funded(wallet, sponsored=500)
    assert wallet.balances(acct)["refundable"] == 0


def test_balance_cache_matches_postings(wallet):
    acct = funded(wallet, sponsored=30, paid=100)
    wallet.reserve("r1", acct, 100, mode="test")
    wallet.settle("r1", 40)
    assert wallet.cache_drift() == []
    wallet._sql("UPDATE funding_lots SET remaining_micro = remaining_micro + 1")  # corrupt the cache
    assert len(wallet.cache_drift()) == 2


# --- Random command sequences (the Ledger.tla invariants on real SQL) --------

class WalletMachine(RuleBasedStateMachine):
    """Hypothesis drives reserve/settle/release/fund on two accounts and checks after every step."""

    def __init__(self):
        super().__init__()
        self.requests: dict[str, str] = {}
        self.n = 0

    @initialize()
    def setup(self):
        self.schemas = pg.Schemas(pg.url(), f"machine-{id(self)}")
        self.w = Wallet(self.schemas.for_path("m"))
        for acct in ("a", "b"):
            funded(self.w, acct, sponsored=50, paid=100)

    @rule(acct=st.sampled_from(["a", "b"]), amount=st.integers(1, 200))
    def reserve(self, acct, amount):
        self.n += 1
        rid = f"r{self.n}"
        try:
            self.w.reserve(rid, acct, amount, mode="test")
            self.requests[rid] = acct
        except InsufficientFunds:
            pass

    @precondition(lambda self: self.requests)
    @rule(data=st.data(), usage=st.integers(0, 400))
    def settle(self, data, usage):
        self.w.settle(data.draw(st.sampled_from(sorted(self.requests))), usage)

    @precondition(lambda self: self.requests)
    @rule(data=st.data())
    def release(self, data):
        self.w.release(data.draw(st.sampled_from(sorted(self.requests))))

    @rule(acct=st.sampled_from(["a", "b"]), amount=st.integers(1, 100))
    def fund(self, acct, amount):
        self.n += 1
        self.w.credit_payment(acct, amount, rail="fake", rail_ref=f"p{self.n}", mode="test")

    @invariant()
    def invariants_hold(self):
        if hasattr(self, "w"):
            assert self.w.check_invariants() == []

    def teardown(self):
        if hasattr(self, "w"):
            self.w.close()
            self.schemas.drop()


TestWalletMachine = WalletMachine.TestCase
TestWalletMachine.settings = settings(max_examples=25, stateful_step_count=30, deadline=None,
                                      suppress_health_check=[HealthCheck.too_slow])


# --- Resize (Ledger.tla Resize; fallback to a dearer route) -----------------

def test_resize_counts_its_own_hold_as_free(wallet):
    acct = funded(wallet, paid=150)
    wallet.reserve("r1", acct, 100, mode="test")
    wallet.resize("r1", 150)
    assert wallet.balances(acct) == {"sponsored": 0, "paid": 150, "held": 150, "available": 0, "refundable": 0}
    assert wallet.check_invariants() == []


def test_resize_without_funds_keeps_the_old_hold(wallet):
    acct = funded(wallet, paid=150)
    wallet.reserve("r1", acct, 100, mode="test")
    with pytest.raises(InsufficientFunds):
        wallet.resize("r1", 151)
    assert wallet.balances(acct)["held"] == 100
    assert wallet.check_invariants() == []


def test_resize_of_a_finished_request_is_refused(wallet):
    acct = funded(wallet, paid=150)
    wallet.reserve("r1", acct, 100, mode="test")
    wallet.settle("r1", 10)
    with pytest.raises(WalletError, match="not held"):
        wallet.resize("r1", 50)


# --- Request metadata: idempotency and lookup (BILL-026) --------------------

def test_idempotency_key_is_unique_per_account(wallet):
    acct = funded(wallet, paid=500)
    wallet.reserve("r1", acct, 100, mode="test", idempotency_key="k1", body_hash="h1")
    assert wallet.find_by_key(acct, "k1") == {"request_id": "r1", "body_hash": "h1", "phase": "held"}
    with pytest.raises(WalletError, match="idempotency"):
        wallet.reserve("r2", acct, 100, mode="test", idempotency_key="k1", body_hash="h1")
    assert wallet.balances(acct)["held"] == 100


def test_receipt_records_usage_and_charge(wallet):
    acct = funded(wallet, paid=500)
    wallet.reserve("r1", acct, 100, mode="test")
    wallet.settle("r1", 40, receipt={"prompt_tokens": 3, "completion_tokens": 7})
    receipt = wallet.receipt("r1")
    assert receipt["phase"] == "charged" and receipt["charge_micro"] == 40
    assert receipt["usage"] == {"prompt_tokens": 3, "completion_tokens": 7}
    assert receipt["account_id"] == acct


# --- Reconciliation items (BILL-017, BILL-023) -------------------------------

def test_release_with_a_reason_records_a_reconciliation_item(wallet):
    acct = funded(wallet, paid=500)
    wallet.reserve("r1", acct, 100, mode="test")
    assert wallet.release("r1", reason="upstream_usage_invalid:negative") is True
    items = wallet.reconciliation_items()
    assert [(i["request_id"], i["reason"], i["status"]) for i in items] == [
        ("r1", "upstream_usage_invalid:negative", "open")]
    assert wallet.release("r1", reason="again") is False  # no second item
    assert len(wallet.reconciliation_items()) == 1


# --- Expiry (OPS-013) ---------------------------------------------------------

def test_expire_releases_only_holds_past_their_deadline(wallet):
    acct = funded(wallet, paid=500)
    wallet.reserve("old", acct, 100, mode="test", deadline_at=1.0)
    wallet.reserve("new", acct, 100, mode="test", deadline_at=10**12)
    assert wallet.expire(now=2.0) == ["old"]
    assert wallet.request_state("old") == "released" and wallet.request_state("new") == "held"
    assert wallet.expire(now=2.0) == []
    assert [i["reason"] for i in wallet.reconciliation_items()] == ["deadline_exceeded"]
