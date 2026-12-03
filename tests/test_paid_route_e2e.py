"""The chat route on the wallet (#297 slice 5): real coordinator, real HTTP/SSE, real PostgreSQL.

The provider is a scripted WebSocket client, so each test chooses exactly what
the provider sends: usage, timing, errors and disconnects.
"""

import asyncio
import json
import threading

import httpx
import pg
import pytest
import websockets

from inference_exchange.shared.protocol import (
    InferenceDone,
    InferenceError,
    InferenceResponseChunk,
    ProviderCapabilities,
    RegisterMessage,
    TrustLevel,
)
from test_mock_provider_e2e import Coordinator, _free_port, _wait

pytestmark = [
    pytest.mark.skipif(not pg.url(), reason="needs PostgreSQL: set IE_TEST_DATABASE_URL"),
]

MODEL = "paid-model"


class ScriptedProvider:
    """Registers at $1 input / $2 output per Mtok and answers with `script(request)`.

    `script` returns a list of frames: ("chunk", text), ("done", usage dict),
    ("error", text), ("sleep", seconds) or ("hang",).
    """

    def __init__(self, port: int, script):
        self.url = f"ws://127.0.0.1:{port}/ws/provider"
        self.script = script
        self.received: list[dict] = []
        self.ready = threading.Event()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_until_complete, args=(self._run(),), daemon=True).start()

    async def _run(self):
        try:
            async with websockets.connect(self.url) as ws:
                caps = ProviderCapabilities(models=[MODEL], trust_level=TrustLevel.OPEN, max_concurrent=4,
                                            price_per_mtok_input=1.0, price_per_mtok_output=2.0)
                await ws.send(RegisterMessage(provider_name="scripted", capabilities=caps).model_dump_json())
                await ws.recv()
                self.ready.set()
                async for raw in ws:
                    msg = json.loads(raw)
                    self.received.append(msg)
                    if msg["type"] == "inference_request":
                        asyncio.ensure_future(self._answer(ws, msg))
        except websockets.ConnectionClosed:
            pass  # the coordinator stopped at the end of the test

    async def _answer(self, ws, msg):
        rid = msg["request_id"]
        for frame in self.script(msg):
            kind = frame[0]
            if kind == "chunk":
                await ws.send(InferenceResponseChunk(request_id=rid, token=frame[1]).model_dump_json())
            elif kind == "done":
                await ws.send(InferenceDone(request_id=rid, **frame[1]).model_dump_json())
            elif kind == "error":
                await ws.send(InferenceError(request_id=rid, error=frame[1]).model_dump_json())
            elif kind == "sleep":
                await asyncio.sleep(frame[1])
            elif kind == "hang":
                await asyncio.sleep(3600)


@pytest.fixture
def coord(monkeypatch, request):
    """A coordinator whose Store and wallet use one fresh PostgreSQL schema."""
    schemas = pg.Schemas(pg.url(), request.node.nodeid)
    url = schemas.for_path("paid")
    monkeypatch.setenv("IE_ENV", "dev")
    monkeypatch.setenv("IE_DATABASE_URL", url)
    c = Coordinator(_free_port())
    c.start()
    key = httpx.get(f"{c.base}/health?include_key=1").json()["default_api_key"]
    c.headers = {"authorization": f"Bearer {key}"}
    c.services = c._server.config.app.state.services
    yield c
    c.stop()
    schemas.drop()


def provider(coord, script):
    p = ScriptedProvider(coord.port, script)
    assert p.ready.wait(10)
    assert _wait(lambda: coord.provider_count() >= 1)
    return p


def chat(coord, *, stream=False, max_tokens=20, headers=None, **extra):
    body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "max_tokens": max_tokens,
            "stream": stream, "ocip_min_confidence": "open", **extra}
    return httpx.post(f"{coord.base}/v1/chat/completions", headers={**coord.headers, **(headers or {})},
                      json=body, timeout=30)


def wallet(coord):
    return coord.services.requests.wallet


def ok(text="hello", usage=None):
    usage = usage or {"input_tokens": 5, "tokens_generated": 2}
    return lambda msg: [("chunk", text), ("chunk", "!"), ("done", usage)]


# --- the paid path is on ------------------------------------------------------

def test_json_request_is_held_then_charged_once_with_one_usage(coord):
    provider(coord, ok(usage={"input_tokens": 5, "tokens_generated": 2}))
    r = chat(coord)
    assert r.status_code == 200, r.text
    rid = r.headers["x-ie-request-id"]
    body = r.json()
    # The API reports the same usage that was billed (MUSE-063).
    assert body["usage"] == {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}
    receipt = body["ie_receipt"]
    assert receipt["request_id"] == rid and receipt["charge_micro"] == 100  # 5*1 + 2*2 = 9 -> minimum 100
    assert wallet(coord).receipt(rid)["phase"] == "charged"
    assert wallet(coord).charges() == 1 and wallet(coord).check_invariants() == []


def test_stream_sends_the_receipt_before_done(coord):
    provider(coord, ok())
    with httpx.stream("POST", f"{coord.base}/v1/chat/completions", headers=coord.headers, timeout=30,
                      json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True,
                            "max_tokens": 20, "ocip_min_confidence": "open"}) as r:
        rid = r.headers["x-ie-request-id"]
        lines = [line for line in r.iter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    final = json.loads(lines[-2][6:])
    assert final["choices"] == [] and final["usage"]["completion_tokens"] == 2
    assert final["ie_receipt"]["request_id"] == rid
    assert wallet(coord).receipt(rid)["phase"] == "charged"


def test_lookup_shows_the_receipt_to_the_owner_only(coord):
    provider(coord, ok())
    rid = chat(coord).headers["x-ie-request-id"]
    mine = httpx.get(f"{coord.base}/v1/requests/{rid}", headers=coord.headers).json()
    assert mine["phase"] == "charged" and mine["usage"]["completion_tokens"] == 2
    assert "hello" not in json.dumps(mine)  # never the completion
    other_key = httpx.post(f"{coord.base}/v1/auth/keys", json={"name": "other"}).json()["api_key"]
    other = httpx.get(f"{coord.base}/v1/requests/{rid}", headers={"authorization": f"Bearer {other_key}"})
    assert other.status_code == 404


# --- MUSE-033: usage is bounded -------------------------------------------------

def test_a_million_token_report_for_max_tokens_8_is_not_charged(coord):
    provider(coord, ok(usage={"input_tokens": 1, "tokens_generated": 1_000_000}))
    r = chat(coord, max_tokens=8)
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_usage_invalid"
    rid = r.headers["x-ie-request-id"]
    assert wallet(coord).receipt(rid)["phase"] == "released"
    assert wallet(coord).charges() == 0


# --- BILL-015: the hold comes first --------------------------------------------

def test_no_funds_is_402_and_the_provider_gets_nothing(coord):
    p = provider(coord, ok())
    svc = coord.services.requests
    svc.ensure_account("default-consumer")
    left = svc.wallet.balances("default-consumer")["available"]
    svc.wallet.reserve("spend-it-all", "default-consumer", left, mode="test")  # another request holds it all
    r = chat(coord)
    assert r.status_code == 402 and r.json()["error"]["code"] == "insufficient_balance"
    assert not [m for m in p.received if m["type"] == "inference_request"]


def test_concurrent_requests_at_low_balance_never_overspend(coord):
    """#91: the hold, not the balance check, decides admission."""
    provider(coord, lambda msg: [("sleep", 0.3), ("chunk", "a"), ("done", {"tokens_generated": 1})])
    svc = coord.services.requests
    svc.ensure_account("default-consumer")
    available = wallet(coord).balances("default-consumer")["available"]
    per_request = 16 + 4 + 2 + 20 * 2  # input bound + max_tokens at the output rate, from the request below
    assert per_request < available
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda _: chat(coord).status_code, range(8)))
    assert set(codes) <= {200, 402, 429}
    assert wallet(coord).check_invariants() == []


# --- BILL-019: interrupted streams ---------------------------------------------

def test_client_that_leaves_mid_stream_pays_the_delivered_lower_bound(coord):
    p = provider(coord, lambda msg: [("chunk", "a"), ("chunk", "b"), ("hang",)])
    with httpx.stream("POST", f"{coord.base}/v1/chat/completions", headers=coord.headers, timeout=30,
                      json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True,
                            "max_tokens": 20, "ocip_min_confidence": "open"}) as r:
        rid = r.headers["x-ie-request-id"]
        seen = 0
        for line in r.iter_lines():
            if line.startswith("data: {") and '"content"' in line:
                seen += 1
            if seen == 2:
                break  # the client leaves
    assert _wait(lambda: wallet(coord).receipt(rid)["phase"] != "held", timeout=10)
    receipt = wallet(coord).receipt(rid)
    assert receipt["phase"] == "charged" and receipt["usage"]["interrupted"] is True
    assert _wait(lambda: any(m["type"] == "cancel_request" for m in p.received), timeout=5)


def test_provider_error_mid_stream_is_free(coord):
    provider(coord, lambda msg: [("chunk", "a"), ("error", "engine crashed")])
    with httpx.stream("POST", f"{coord.base}/v1/chat/completions", headers=coord.headers, timeout=30,
                      json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "stream": True,
                            "max_tokens": 20, "ocip_min_confidence": "open"}) as r:
        rid = r.headers["x-ie-request-id"]
        lines = [line for line in r.iter_lines() if line.startswith("data: ")]
    assert "data: [DONE]" not in lines  # a stream without [DONE] is not a success (design §8.5)
    assert wallet(coord).receipt(rid)["phase"] == "released" and wallet(coord).charges() == 0


# --- Idempotency (F10) ----------------------------------------------------------

def test_retry_with_the_same_key_returns_the_first_outcome(coord):
    provider(coord, ok())
    first = chat(coord, headers={"idempotency-key": "k-1"})
    assert first.status_code == 200
    again = chat(coord, headers={"idempotency-key": "k-1"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "request_completed"
    assert again.headers["x-ie-request-id"] == first.headers["x-ie-request-id"]
    other = chat(coord, headers={"idempotency-key": "k-1"}, max_tokens=21)
    assert other.status_code == 422 and other.json()["error"]["code"] == "idempotency_key_reused"
    assert wallet(coord).charges() == 1


# --- MUSE-054: telemetry cannot change a paid result ------------------------------

def test_a_telemetry_failure_after_settlement_keeps_the_200(coord):
    provider(coord, ok())

    def boom(*a, **k):
        raise RuntimeError("reputation store down")

    coord.services.reputation.record_success = boom
    r = chat(coord)
    assert r.status_code == 200
    assert wallet(coord).receipt(r.headers["x-ie-request-id"])["phase"] == "charged"


# --- OPS-013: holds expire while the coordinator runs ------------------------------

def test_expiry_worker_releases_a_stuck_hold(coord):
    svc = coord.services.requests
    svc.ensure_account("default-consumer")
    from inference_exchange.coordinator.paid.model import Rates
    admitted = svc.admit(request_id="stuck", account_id="default-consumer",
                         messages=[{"role": "user", "content": "x"}], max_tokens=10, rates=Rates("1", "2"))
    wallet(coord)._sql("UPDATE paid_requests SET deadline_at = 1 WHERE request_id = %s", (admitted.request_id,))
    assert _wait(lambda: wallet(coord).request_state("stuck") == "released", timeout=15)


# --- #342 review: queueing, provider credit, history, idempotency ------------------

def test_342_busy_compatible_provider_queues_instead_of_503(coord):
    """ROUTE-010: only a request that no provider could ever serve fails at once."""
    p = provider(coord, lambda msg: [("sleep", 0.5), ("chunk", "a"), ("done", {"tokens_generated": 1})])
    hub = coord.services.hub
    busy = next(iter(hub._providers.values()))
    busy.capabilities.max_concurrent = 1
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(lambda _: chat(coord).status_code, range(2)))
    assert codes == [200, 200]
    assert len([m for m in p.received if m["type"] == "inference_request"]) == 2


def test_342_settlement_credits_the_provider_and_the_platform_fee(coord):
    """BILL-010: consumer debit = stable provider credit + platform fee."""
    provider(coord, ok(usage={"input_tokens": 400, "tokens_generated": 300}))  # 400*1 + 300*2 = 1000
    r = chat(coord, max_tokens=300, messages=[{"role": "user", "content": "x" * 380}])  # bound 400
    assert r.status_code == 200, r.text
    rid = r.headers["x-ie-request-id"]
    lines = {row["kind"]: row["amount_micro"] for row in wallet(coord).postings_for_request(rid)
             if row["amount_micro"] > 0}
    assert lines == {"provider_payable": 900, "platform_revenue": 100}
    principal = next(iter(coord.services.hub._providers.values())).billing_account_id
    assert wallet(coord).provider_earnings(principal) == 900
    assert wallet(coord).check_invariants() == []


def test_342_paid_charges_appear_in_billing_history(coord):
    """BILL-009: the history endpoint lists paid charges with exact amounts."""
    provider(coord, ok(usage={"input_tokens": 400, "tokens_generated": 300}))
    rid = chat(coord, max_tokens=300, messages=[{"role": "user", "content": "x" * 380}]).headers["x-ie-request-id"]
    rows = httpx.get(f"{coord.base}/v1/exchange/history", headers=coord.headers).json()["transactions"]
    row = next(r for r in rows if r["full_request_id"] == rid)
    assert (row["cost_micro"], row["provider_earning_micro"], row["platform_fee_micro"]) == (1000, 900, 100)
    assert (row["input_tokens"], row["output_tokens"], row["minimum_applied"]) == (400, 300, False)


def test_342_idempotent_replay_works_when_no_provider_is_connected(coord):
    """BILL-026: the first outcome is returned before any routing."""
    provider(coord, ok())
    first = chat(coord, headers={"idempotency-key": "k-replay"})
    assert first.status_code == 200
    for pid in list(coord.services.hub._providers):
        coord.services.hub.disconnect_provider(pid)
    again = chat(coord, headers={"idempotency-key": "k-replay"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "request_completed"
    assert again.headers["x-ie-request-id"] == first.headers["x-ie-request-id"]


def test_342_same_key_with_a_different_stream_flag_is_422(coord):
    provider(coord, ok())
    assert chat(coord, headers={"idempotency-key": "k-stream"}).status_code == 200
    other = chat(coord, headers={"idempotency-key": "k-stream"}, stream=True)
    assert other.status_code == 422 and other.json()["error"]["code"] == "idempotency_key_reused"
