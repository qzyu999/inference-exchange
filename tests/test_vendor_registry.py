"""Vendor registry, attempts and limits on PostgreSQL (#297 slice 6)."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pg
import psycopg
import pytest

from inference_exchange.coordinator.paid.limits import CapExceeded, Limits
from inference_exchange.coordinator.paid.wallet import Wallet
from inference_exchange.coordinator.supply.vendors.registry import VendorRegistry

pytestmark = [
    pytest.mark.skipif(not pg.url(), reason="needs PostgreSQL: set IE_TEST_DATABASE_URL"),
    pytest.mark.sqlite_only,  # opens its own schema
]


@pytest.fixture
def db(request):
    schemas = pg.Schemas(pg.url(), request.node.nodeid)
    w = Wallet(schemas.for_path("db"))
    yield w
    w.close()
    schemas.drop()


MODEL_ID = "ie/deepseek-v4.1-flash"


def add_vendor(reg, vendor_id="deepinfra", *, approved=True, contract=True):
    reg.upsert_vendor(vendor_id, display_name="DeepInfra", base_url="https://example.invalid/v1",
                      secret_env=f"IE_VENDOR_{vendor_id.upper()}_KEY")
    reg.add_route(vendor_id, model="ie/deepseek-v4.1-flash", vendor_model="deepseek-ai/DeepSeek-V4.1-Flash",
                  precision="fp8", price_input="0.2", price_output="0.6", price_cache="0.006")
    if approved:
        reg.approve(vendor_id, approved=True)
    if contract:
        reg.record_contract_pass(vendor_id)


# --- Registry (decision 0011) -------------------------------------------------

def test_a_vendor_row_names_an_env_var_and_never_holds_a_key(db):
    reg = VendorRegistry(db)
    with pytest.raises(psycopg.Error):
        reg.upsert_vendor("x", display_name="X", base_url="https://x/v1", secret_env="sk-live-12345")
    add_vendor(reg)
    row = db._sql("SELECT * FROM vendors")[0]
    assert row["secret_env"] == "IE_VENDOR_DEEPINFRA_KEY" and "sk-" not in str(row)


def test_only_approved_vendors_with_a_contract_pass_and_a_key_are_offered(db, monkeypatch):
    reg = VendorRegistry(db)
    add_vendor(reg, "deepinfra")
    add_vendor(reg, "unapproved", approved=False)
    add_vendor(reg, "untested", contract=False)
    add_vendor(reg, "nokey")
    for v in ("DEEPINFRA", "UNAPPROVED", "UNTESTED"):
        monkeypatch.setenv(f"IE_VENDOR_{v}_KEY", "sk-test")
    monkeypatch.delenv("IE_VENDOR_NOKEY_KEY", raising=False)
    offers = reg.offers()
    assert [o.vendor_id for o in offers] == ["deepinfra"]
    o = offers[0]
    assert (o.model, o.vendor_model, o.rates.input, o.rates.output) == (
        "ie/deepseek-v4.1-flash", "deepseek-ai/DeepSeek-V4.1-Flash", "0.2", "0.6")


def test_disabling_a_route_removes_the_offer(db, monkeypatch):
    reg = VendorRegistry(db)
    add_vendor(reg)
    monkeypatch.setenv("IE_VENDOR_DEEPINFRA_KEY", "sk-test")
    reg.set_route_enabled("deepinfra", "ie/deepseek-v4.1-flash", False)
    assert reg.offers() == []


# --- Attempts (BILL-023) ----------------------------------------------------------

def test_attempt_is_recorded_before_the_call_and_unresolved_ones_are_reconciled(db):
    db.open_account("acct", mode="test")
    db.grant_sponsored("acct", 10_000, key="g", mode="test")
    db.reserve("r1", "acct", 500, mode="test")
    n = db.begin_attempt("r1", supply="vendor", route_id="deepinfra")
    assert n == 1
    assert db._sql("SELECT dispatch FROM attempts WHERE request_id = 'r1'")[0]["dispatch"] == "intent"
    db.mark_attempt("r1", n, dispatch="accepted")
    # The request fails while the vendor may have billed.
    db.release("r1", reason="vendor_timeout", attempt_no=n)
    items = db.reconciliation_items()
    assert [(i["request_id"], i["reason"]) for i in items] == [("r1", "vendor_timeout")]


def test_a_fallback_is_a_new_attempt_never_a_replay(db):
    db.open_account("acct", mode="test")
    db.grant_sponsored("acct", 10_000, key="g", mode="test")
    db.reserve("r1", "acct", 500, mode="test")
    assert db.begin_attempt("r1", supply="vendor", route_id="a") == 1
    db.mark_attempt("r1", 1, dispatch="final", result="rejected_429")
    assert db.begin_attempt("r1", supply="vendor", route_id="b") == 2


# --- Limits (BILL-024) ----------------------------------------------------------------

def test_limits_have_alpha_defaults_and_every_change_is_audited(db):
    limits = Limits(db)
    assert limits.get("vendor_daily_micro", "test") == 10_000_000
    assert limits.get("account_balance_micro", "test") == 20_000_000
    assert limits.get("absorbed_daily_micro", "test") == 5_000_000
    limits.set("vendor_daily_micro", "test", 25_000_000, actor="admin@example.com")
    assert limits.get("vendor_daily_micro", "test") == 25_000_000
    assert [(c["old_micro"], c["new_micro"], c["actor"]) for c in limits.changes()] == [
        (10_000_000, 25_000_000, "admin@example.com")]
    with pytest.raises(ValueError):
        limits.set("vendor_daily_micro", "test", -1, actor="x")
    with pytest.raises(ValueError):
        limits.set("not_a_limit", "test", 1, actor="x")


def test_vendor_cap_counts_pending_exposure(db):
    """VendorCap.tla: owed + in-flight holds + this hold <= cap, checked with the attempt."""
    limits = Limits(db)
    limits.set("vendor_daily_micro", "test", 1000, actor="t")
    db.open_account("acct", mode="test")
    db.grant_sponsored("acct", 100_000, key="g", mode="test")
    for i in range(2):
        db.reserve(f"r{i}", "acct", 400, mode="test")
        limits.admit_vendor_attempt(f"r{i}", "deepinfra", 400, mode="test")
    db.reserve("r2", "acct", 400, mode="test")
    with pytest.raises(CapExceeded):
        limits.admit_vendor_attempt("r2", "deepinfra", 400, mode="test")  # 800 + 400 > 1000
    db.settle("r0", 100)  # r0 cost 100: exposure falls from 400 to 100
    limits.admit_vendor_attempt("r2", "deepinfra", 400, mode="test")  # 100 + 400 + 400 = 900


def test_vendor_cap_holds_under_concurrency(db):
    limits = Limits(db)
    limits.set("vendor_daily_micro", "test", 2000, actor="t")
    db.open_account("acct", mode="test")
    db.grant_sponsored("acct", 1_000_000, key="g", mode="test")
    for i in range(12):
        db.reserve(f"r{i}", "acct", 500, mode="test")
    gate = threading.Barrier(12)

    def go(i):
        gate.wait()
        try:
            limits.admit_vendor_attempt(f"r{i}", "deepinfra", 500, mode="test")
            return True
        except CapExceeded:
            return False

    with ThreadPoolExecutor(12) as pool:
        assert list(pool.map(go, range(12))).count(True) == 4  # 4 * 500 = 2000


def test_account_balance_cap_refuses_a_payment_that_would_exceed_it(db):
    limits = Limits(db)
    db.open_account("acct", mode="test")
    db.credit_payment("acct", 15_000_000, rail="fake", rail_ref="p1", mode="test")
    assert limits.payment_allowed("acct", 5_000_000, mode="test")
    assert not limits.payment_allowed("acct", 5_000_001, mode="test")


def test_absorbed_cost_cap_is_platform_wide(db):
    limits = Limits(db)
    limits.set("absorbed_daily_micro", "test", 1000, actor="t")
    assert limits.absorb(600, mode="test") and limits.absorb(400, mode="test")
    assert not limits.absorb(1, mode="test")
    assert limits.absorbed_today("test") == 1000


# --- #343 review --------------------------------------------------------------------

def test_343_a_route_change_withdraws_approval_until_a_new_contract_pass(db, monkeypatch):
    reg = VendorRegistry(db)
    add_vendor(reg)
    monkeypatch.setenv("IE_VENDOR_DEEPINFRA_KEY", "k")
    assert [o.model for o in reg.offers()] == [MODEL_ID]
    reg.add_route("deepinfra", model="m2", vendor_model="v/m2", price_input="1", price_output="2")
    assert reg.offers() == []  # nothing is offered until the vendor passes again
    reg.approve("deepinfra", approved=True)
    reg.record_contract_pass("deepinfra")
    assert sorted(o.model for o in reg.offers()) == sorted([MODEL_ID, "m2"])
    reg.add_route("deepinfra", model=MODEL_ID, vendor_model="other/checkpoint", precision="fp8",
                  price_input="0.2", price_output="0.6", price_cache="0.006")
    assert reg.offers() == []  # a changed vendor model is a new route too


def test_343_an_unchanged_route_keeps_approval(db, monkeypatch):
    reg = VendorRegistry(db)
    add_vendor(reg)
    monkeypatch.setenv("IE_VENDOR_DEEPINFRA_KEY", "k")
    reg.add_route("deepinfra", model=MODEL_ID, vendor_model="deepseek-ai/DeepSeek-V4.1-Flash",
                  precision="fp8", price_input="0.2", price_output="0.6", price_cache="0.006")
    assert [o.model for o in reg.offers()] == [MODEL_ID]  # re-adding the same route is not a change


# --- Slice 8: the absorbed-cost cap on vendor attempts (BILL-024, VendorCap.tla) ---------

def _vendor_request(db, limits, rid, hold=1000):
    db.reserve(rid, "acct", hold, mode="test")
    return limits.admit_vendor_attempt(rid, "deepinfra", hold, mode="test")


def test_absorbed_cap_counts_calls_in_flight_at_admission(db):
    """AbsorbedWithinCap: absorbed + what in-flight calls may still cost IE + this hold <= cap."""
    from inference_exchange.coordinator.paid.limits import CapExceeded
    limits = Limits(db)
    db.open_account("acct", mode="test")
    db.grant_sponsored("acct", 100_000, key="g", mode="test")
    limits.set("absorbed_daily_micro", "test", 2500, actor="t")
    _vendor_request(db, limits, "r1")
    _vendor_request(db, limits, "r2")
    with pytest.raises(CapExceeded) as exc:
        _vendor_request(db, limits, "r3")  # 2000 in flight + 1000 > 2500
    assert exc.value.limit == "absorbed_daily_micro"


def test_an_interruption_keeps_hold_minus_charge_as_absorbed_exposure(db):
    limits = Limits(db)
    db.open_account("acct", mode="test")
    db.grant_sponsored("acct", 100_000, key="g", mode="test")
    _vendor_request(db, limits, "r1")
    db.settle("r1", 300)  # the client left: it paid the delivered lower bound
    db.add_reconciliation_item("r1", reason="client_disconnected_vendor_stream", attempt_no=1)
    with db._tx():
        assert limits.absorbed_pending("test") == 700


def test_reconciling_an_item_records_the_real_absorbed_cost_once(db):
    from inference_exchange.coordinator.paid.reconcile import Reconciler
    limits = Limits(db)
    db.open_account("acct", mode="test")
    db.grant_sponsored("acct", 100_000, key="g", mode="test")
    _vendor_request(db, limits, "r1")
    db.settle("r1", 300)
    db.add_reconciliation_item("r1", reason="client_disconnected_vendor_stream", attempt_no=1)
    rec = Reconciler(db)
    assert rec.resolve_vendor_cost("r1", vendor_cost_micro=800, actor="ops") is True
    assert rec.resolve_vendor_cost("r1", vendor_cost_micro=800, actor="ops") is False  # once
    assert limits.absorbed_today("test") == 500  # 800 billed - 300 charged
    with db._tx():
        assert limits.absorbed_pending("test") == 0
        assert limits.vendor_exposure("deepinfra", "test") == 800  # the real cost replaces the hold
