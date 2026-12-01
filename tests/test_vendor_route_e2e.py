"""Paid requests served by a hosted vendor (#297 slice 6): real coordinator, HTTP/SSE,
PostgreSQL and a real HTTP mock vendor. No real vendor key is used."""

import json

import httpx
import pg
import pytest

from inference_exchange.coordinator.paid.limits import Limits
from inference_exchange.coordinator.supply.vendors.registry import VendorRegistry
from mock_vendor import MockVendor
from test_mock_provider_e2e import Coordinator, _free_port

pytestmark = [pytest.mark.skipif(not pg.url(), reason="needs PostgreSQL: set IE_TEST_DATABASE_URL")]

MODEL = "ie/deepseek-v4.1-flash"


@pytest.fixture
def vendor():
    v = MockVendor().start()
    yield v
    v.stop()


@pytest.fixture
def coord(monkeypatch, request, vendor):
    schemas = pg.Schemas(pg.url(), request.node.nodeid)
    monkeypatch.setenv("IE_ENV", "dev")
    monkeypatch.setenv("IE_DATABASE_URL", schemas.for_path("vendor"))
    monkeypatch.setenv("IE_VENDOR_MOCK_KEY", vendor.key)
    c = Coordinator(_free_port())
    c.start()
    c.services = c._server.config.app.state.services
    reg = VendorRegistry(c.services.requests.wallet)
    reg.upsert_vendor("mock", display_name="Mock Vendor", base_url=vendor.base_url,
                      secret_env="IE_VENDOR_MOCK_KEY", timeout_seconds=2.0)
    reg.add_route("mock", model=MODEL, vendor_model="vendor/deepseek", price_input="1", price_output="2")
    reg.approve("mock", approved=True)
    reg.record_contract_pass("mock")
    key = httpx.get(f"{c.base}/health?include_key=1").json()["default_api_key"]
    c.headers = {"authorization": f"Bearer {key}"}
    yield c
    c.stop()
    schemas.drop()


def chat(coord, *, consent=True, stream=False, max_tokens=20, headers=None, **extra):
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": max_tokens,
            "stream": stream, "ocip_min_confidence": "open", **extra}
    if consent:
        body["ocip_allow_external"] = True
    return httpx.post(f"{coord.base}/v1/chat/completions", headers={**coord.headers, **(headers or {})},
                      json=body, timeout=30)


def wallet(coord):
    return coord.services.requests.wallet


# --- consent and trust (ROUTE-009, D4, P1) --------------------------------------

def test_without_consent_the_vendor_is_never_called(coord, vendor):
    r = chat(coord, consent=False)
    assert r.status_code == 503 and "ocip_allow_external" in r.json()["error"]["message"]
    assert vendor.calls == []


def test_a_trust_minimum_above_open_never_reaches_a_vendor(coord, vendor):
    r = chat(coord, ocip_min_confidence="hardened")
    assert r.status_code == 503 and vendor.calls == []


# --- served and billed ---------------------------------------------------------------

def test_json_through_the_vendor_is_charged_once_with_the_vendor_usage(coord, vendor):
    r = chat(coord)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["choices"][0]["message"]["content"] == "Hello from the vendor"
    assert body["usage"]["completion_tokens"] == 4
    assert r.headers["x-ocip-route"] == "vendor:mock" and r.headers["x-ocip-trust-level"] == "external"
    rid = r.headers["x-ie-request-id"]
    assert wallet(coord).receipt(rid)["phase"] == "charged"
    assert vendor.calls[0]["model"] == "vendor/deepseek" and vendor.calls[0]["max_tokens"] == 20
    attempts = wallet(coord)._sql("SELECT route_id, dispatch FROM attempts WHERE request_id = %s", (rid,))
    assert [(a["route_id"], a["dispatch"]) for a in attempts] == [("mock", "final")]
    assert wallet(coord).reconciliation_items() == []


def test_stream_through_the_vendor_ends_with_receipt_then_done(coord, vendor):
    with httpx.stream("POST", f"{coord.base}/v1/chat/completions", headers=coord.headers, timeout=30,
                      json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True,
                            "max_tokens": 20, "ocip_min_confidence": "open", "ocip_allow_external": True}) as r:
        rid = r.headers["x-ie-request-id"]
        lines = [line for line in r.iter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    assert json.loads(lines[-2][6:])["ie_receipt"]["request_id"] == rid
    assert wallet(coord).receipt(rid)["phase"] == "charged"


# --- failures and possible vendor cost (BILL-023) ---------------------------------------

def test_a_vendor_429_is_free_and_leaves_no_cost_item(coord, vendor):
    vendor.behavior = "http_429"
    r = chat(coord)
    assert r.status_code == 503
    assert wallet(coord).charges() == 0 and wallet(coord).reconciliation_items() == []


def test_a_vendor_timeout_is_free_to_the_customer_and_tracked_as_possible_cost(coord, vendor):
    vendor.behavior = "timeout"
    r = chat(coord)
    assert r.status_code == 504
    rid = r.headers["x-ie-request-id"]
    assert wallet(coord).receipt(rid)["phase"] == "released"
    items = wallet(coord).reconciliation_items()
    assert [(i["request_id"], i["reason"]) for i in items] == [(rid, "vendor_timeout")]
    assert len(vendor.calls) == 1  # never replayed


def test_bad_vendor_usage_is_not_charged_and_tracked(coord, vendor):
    vendor.behavior = "bad_usage"
    r = chat(coord, max_tokens=8)
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_usage_invalid"
    assert wallet(coord).charges() == 0
    assert wallet(coord).reconciliation_items()[0]["reason"].startswith("upstream_usage_invalid")


def test_missing_vendor_usage_is_not_charged_and_tracked(coord, vendor):
    vendor.behavior = "no_usage"
    r = chat(coord)
    assert r.status_code == 502 and wallet(coord).charges() == 0
    assert wallet(coord).reconciliation_items()[0]["reason"] == "upstream_usage_invalid:missing"


def test_a_dropped_vendor_stream_is_free_and_tracked(coord, vendor):
    vendor.behavior = "drop_stream"
    with httpx.stream("POST", f"{coord.base}/v1/chat/completions", headers=coord.headers, timeout=30,
                      json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True,
                            "max_tokens": 20, "ocip_min_confidence": "open", "ocip_allow_external": True}) as r:
        rid = r.headers["x-ie-request-id"]
        lines = [line for line in r.iter_lines() if line.startswith("data: ")]
    assert "data: [DONE]" not in lines
    assert wallet(coord).receipt(rid)["phase"] == "released"
    assert [i["request_id"] for i in wallet(coord).reconciliation_items()] == [rid]


# --- caps and breaker (BILL-024) --------------------------------------------------------------

def test_the_vendor_daily_cap_refuses_before_any_hold_or_call(coord, vendor):
    Limits(wallet(coord)).set("vendor_daily_micro", "test", 50, actor="test")  # below one request's hold
    r = chat(coord)
    assert r.status_code == 503 and r.json()["error"]["code"] == "vendor_cap_reached"
    assert vendor.calls == [] and wallet(coord).balances("default-consumer")["held"] == 0


def test_the_breaker_opens_after_a_429_and_stops_calls(coord, vendor):
    vendor.behavior = "http_429"
    chat(coord)
    vendor.behavior = "ok"
    r = chat(coord)
    assert r.status_code == 503 and len(vendor.calls) == 1  # the open breaker blocked the second call


def test_admin_can_read_and_change_limits_with_an_audit_row(coord):
    r = httpx.get(f"{coord.base}/v1/admin/limits")
    assert r.status_code == 200 and r.json()["limits"]["vendor_daily_micro"] == 10_000_000
    r = httpx.post(f"{coord.base}/v1/admin/limits", json={"name": "vendor_daily_micro", "value_micro": 7_000_000})
    assert r.status_code == 200 and r.json()["limits"]["vendor_daily_micro"] == 7_000_000
    assert r.json()["changes"][-1]["new_micro"] == 7_000_000
    bad = httpx.post(f"{coord.base}/v1/admin/limits", json={"name": "vendor_daily_micro", "value_micro": -5})
    assert bad.status_code == 422 or bad.status_code == 400


def test_admin_vendor_view_never_shows_the_key(coord, vendor):
    r = httpx.get(f"{coord.base}/v1/admin/vendors")
    assert r.status_code == 200
    assert r.json()["vendors"][0]["key_present"] is True and vendor.key not in r.text
