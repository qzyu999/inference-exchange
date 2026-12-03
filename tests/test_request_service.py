"""RequestService on PostgreSQL (#297 slice 5). The lifecycle rules, without HTTP."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pg
import pytest

from inference_exchange.coordinator.paid.model import Rates
from inference_exchange.coordinator.paid.requests import Admitted, Refused, RequestService
from inference_exchange.coordinator.paid.wallet import Wallet

pytestmark = [
    pytest.mark.skipif(not pg.url(), reason="needs PostgreSQL: set IE_TEST_DATABASE_URL"),
    pytest.mark.sqlite_only,  # opens its own schema
]

RATES = Rates(input="1", output="2")  # $1 / $2 per Mtok: 1 and 2 micro-USD per token
MSG = [{"role": "user", "content": "hi"}]  # input bound = 4 + 2 bytes + 16 = 22 tokens


@pytest.fixture
def svc(request):
    schemas = pg.Schemas(pg.url(), request.node.nodeid)
    w = Wallet(schemas.for_path("w"))
    balances = {"alice": 10_000, "bob": 0}
    s = RequestService(w, legacy_balance=balances.get)
    yield s
    w.close()
    schemas.drop()


def admit(svc, rid="r1", acct="alice", max_tokens=100, **kw):
    return svc.admit(request_id=rid, account_id=acct, messages=MSG, max_tokens=max_tokens, rates=RATES, **kw)


def test_hold_is_the_bound_before_dispatch(svc):
    a = admit(svc)
    assert isinstance(a, Admitted)
    assert a.hold == 22 * 1 + 100 * 2  # input bound at input rate + max_tokens at output rate
    assert svc.wallet.balances("alice")["held"] == a.hold


def test_legacy_balance_becomes_one_sponsored_grant(svc):
    admit(svc, "r1")
    admit(svc, "r2")
    assert svc.wallet.balances("alice")["sponsored"] == 10_000  # granted once, not twice


def test_no_funds_is_402_and_no_hold(svc):
    r = admit(svc, acct="bob")
    assert isinstance(r, Refused) and r.status == 402 and r.code == "insufficient_balance"
    assert svc.wallet.request_state("r1") is None


def test_done_charges_validated_usage_within_the_hold(svc):
    a = admit(svc)
    out = svc.on_done(a, {"prompt_tokens": 10, "completion_tokens": 50})
    assert (out.phase, out.charge) == ("charged", 10 + 100)
    assert svc.wallet.balances("alice") == {"sponsored": 10_000 - 110, "paid": 0, "held": 0,
                                            "available": 10_000 - 110, "refundable": 0}


def test_usage_above_max_tokens_is_not_charged(svc):
    """MUSE-033: max_tokens=8 with a report of 1,000,000 tokens."""
    a = admit(svc, max_tokens=8)
    out = svc.on_done(a, {"prompt_tokens": 2, "completion_tokens": 1_000_000})
    assert out.phase == "released" and out.error == "upstream_usage_invalid"
    assert svc.wallet.charges() == 0
    assert [i["reason"] for i in svc.wallet.reconciliation_items()] == [
        "upstream_usage_invalid:completion_above_max_tokens"]


@pytest.mark.parametrize("raw", [
    {"prompt_tokens": -1, "completion_tokens": 1},
    {"prompt_tokens": 1.5, "completion_tokens": 1},
    {"prompt_tokens": "1", "completion_tokens": 1},
    {"prompt_tokens": True, "completion_tokens": 1},
    {"completion_tokens": 1},
    {"prompt_tokens": 2, "completion_tokens": 1, "cached_tokens": 3},
    {"prompt_tokens": 10_000, "completion_tokens": 1},
])
def test_invalid_usage_releases_and_records_why(svc, raw):
    a = admit(svc)
    assert svc.on_done(a, raw).phase == "released"
    assert svc.wallet.charges() == 0 and svc.wallet.balances("alice")["held"] == 0
    assert svc.wallet.reconciliation_items()[0]["reason"].startswith("upstream_usage_invalid:")


def test_duplicate_or_late_done_charges_once(svc):
    a = admit(svc)
    assert svc.on_done(a, {"prompt_tokens": 1, "completion_tokens": 1}).phase == "charged"
    assert svc.on_done(a, {"prompt_tokens": 1, "completion_tokens": 1}).phase == "already_finished"
    assert svc.on_client_gone(a, 5).phase == "already_finished"
    assert svc.on_failure(a, "provider_disconnected").phase == "already_finished"
    assert svc.wallet.charges() == 1


def test_client_gone_pays_the_delivered_lower_bound(svc):
    a = admit(svc)
    out = svc.on_client_gone(a, delivered_deltas=7)
    assert (out.phase, out.charge) == ("charged", 100)  # 7*2+1 = 15 is below the BILL-004 minimum
    b = admit(svc, "r2")
    assert svc.on_client_gone(b, delivered_deltas=90).charge == 90 * 2 + 1
    assert svc.wallet.receipt("r1")["usage"]["interrupted"] is True


def test_client_gone_before_any_output_is_free(svc):
    a = admit(svc)
    assert svc.on_client_gone(a, delivered_deltas=0).phase == "released"
    assert svc.wallet.charges() == 0


def test_provider_fault_releases_and_vendor_fault_records_cost(svc):
    a = admit(svc, "r1")
    assert svc.on_failure(a, "provider_disconnected").phase == "released"
    b = admit(svc, "r2")
    svc.on_failure(b, "vendor_timeout", possible_upstream_cost=True)
    assert [(i["request_id"], i["reason"]) for i in svc.wallet.reconciliation_items()] == [("r2", "vendor_timeout")]


def test_done_racing_client_gone_has_one_winner(svc):
    for i in range(30):
        a = admit(svc, f"race-{i}")
        gate = threading.Barrier(2)

        def done():
            gate.wait()
            return svc.on_done(a, {"prompt_tokens": 1, "completion_tokens": 1}).phase

        def gone():
            gate.wait()
            return svc.on_client_gone(a, 3).phase

        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(done), pool.submit(gone)]
            phases = sorted(f.result(timeout=30) for f in futures)
        assert phases.count("charged") == 1 and phases.count("already_finished") == 1, phases
    assert svc.wallet.charges() == 30
    assert svc.wallet.check_invariants() == []


def test_reroute_resizes_or_releases(svc):
    a = admit(svc)
    dearer = svc.reroute(a, Rates(input="2", output="4"))
    assert isinstance(dearer, Admitted) and dearer.hold == 22 * 2 + 100 * 4
    assert svc.wallet.balances("alice")["held"] == dearer.hold
    impossible = svc.reroute(dearer, Rates(input="1000", output="1000"))
    assert isinstance(impossible, Refused) and impossible.status == 402
    assert svc.wallet.balances("alice")["held"] == 0  # the hold is released, not leaked


# --- Idempotency keys (D14, design §8.5 F10) ----------------------------------

BODY = {"model": "m", "messages": MSG}


def test_same_key_while_live_after_charge_and_after_release(svc):
    a = admit(svc, "r1", idempotency_key="k", body=BODY)
    live = admit(svc, "r2", idempotency_key="k", body=BODY)
    assert (live.status, live.code, live.request_id) == (409, "request_in_progress", "r1")
    svc.on_done(a, {"prompt_tokens": 1, "completion_tokens": 1})
    done = admit(svc, "r3", idempotency_key="k", body=BODY)
    assert (done.code, done.receipt["phase"]) == ("request_completed", "charged")
    b = admit(svc, "r4", idempotency_key="k2", body=BODY)
    svc.on_failure(b, "provider_disconnected")
    assert admit(svc, "r5", idempotency_key="k2", body=BODY).code == "request_released"
    assert svc.wallet.charges() == 1


def test_same_key_with_a_different_body_is_422(svc):
    admit(svc, "r1", idempotency_key="k", body=BODY)
    other = admit(svc, "r2", idempotency_key="k", body={**BODY, "model": "other"})
    assert (other.status, other.code) == (422, "idempotency_key_reused")


def test_concurrent_retries_with_one_key_hold_once(svc):
    gate = threading.Barrier(10)

    def go(i):
        gate.wait()
        return admit(svc, f"r{i}", idempotency_key="k", body=BODY)

    with ThreadPoolExecutor(10) as pool:
        results = list(pool.map(go, range(10)))
    assert sum(isinstance(r, Admitted) for r in results) == 1
    assert all(r.code == "request_in_progress" for r in results if isinstance(r, Refused))
    assert svc.wallet.balances("alice")["held"] == 22 + 200


def test_lookup_is_owner_scoped(svc):
    a = admit(svc)
    svc.on_done(a, {"prompt_tokens": 3, "completion_tokens": 4})
    mine = svc.lookup("r1", "alice")
    assert mine["phase"] == "charged" and mine["usage"]["completion_tokens"] == 4
    assert "content" not in str(mine)
    assert svc.lookup("r1", "bob") is None
