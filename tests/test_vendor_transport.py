"""The openai_compatible vendor transport against a mock vendor (#297 slice 6).

This is the vendor contract suite (decision 0011): every transport must map
these upstream behaviours to the same events. CI runs it against the mock; a
capped staging run uses a real vendor key.
"""

import asyncio

import pytest

from inference_exchange.coordinator.supply.vendors.base import Accepted, Done, Failed, Output, Rejected
from inference_exchange.coordinator.supply.vendors.openai_compatible import OpenAICompatible
from mock_vendor import MockVendor


@pytest.fixture
def vendor():
    v = MockVendor().start()
    yield v
    v.stop()


def transport(v, **kw):
    return OpenAICompatible(base_url=v.base_url, api_key=v.key, timeout_seconds=kw.pop("timeout", 5.0), **kw)


async def collect(t, *, stream, max_tokens=10, model="vendor/model"):
    events = []
    async for ev in t.run(model=model, messages=[{"role": "user", "content": "hi"}],
                          max_tokens=max_tokens, temperature=0.5, stream=stream):
        events.append(ev)
    return events


@pytest.mark.parametrize("stream", [False, True])
def test_ok_yields_output_then_done_with_usage(vendor, stream):
    events = asyncio.run(collect(transport(vendor), stream=stream))
    assert isinstance(events[0], Accepted)
    assert "".join(e.text for e in events if isinstance(e, Output)) == "Hello from the vendor"
    done = events[-1]
    assert isinstance(done, Done) and done.usage["completion_tokens"] == 4
    assert vendor.calls[0]["auth_ok"] and vendor.calls[0]["model"] == "vendor/model"


def test_stream_asks_the_vendor_for_final_usage(vendor):
    asyncio.run(collect(transport(vendor), stream=True))
    assert "stream_options" in vendor.calls[0]["fields"]


def test_only_supported_fields_are_forwarded(vendor):
    asyncio.run(collect(transport(vendor), stream=False))
    assert set(vendor.calls[0]["fields"]) <= {"model", "messages", "max_tokens", "temperature", "stream",
                                              "stream_options"}


@pytest.mark.parametrize("behavior,definite", [("http_429", True), ("http_401", True), ("http_500", False)])
def test_errors_before_output(vendor, behavior, definite):
    """429 and 401 arrive before acceptance: the vendor did no work. A 500 may have."""
    vendor.behavior = behavior
    events = asyncio.run(collect(transport(vendor), stream=True))
    assert len(events) == 1
    ev = events[0]
    if definite:
        assert isinstance(ev, Rejected) and ev.status in (401, 429)
    else:
        assert isinstance(ev, Failed)


@pytest.mark.parametrize("stream", [False, True])
def test_missing_usage_is_done_without_usage(vendor, stream):
    vendor.behavior = "no_usage"
    done = asyncio.run(collect(transport(vendor), stream=stream))[-1]
    assert isinstance(done, Done) and done.usage is None


def test_timeout_is_failed_not_rejected(vendor):
    vendor.behavior = "timeout"
    events = asyncio.run(collect(transport(vendor, timeout=0.5), stream=False))
    assert isinstance(events[-1], Failed) and events[-1].reason == "vendor_timeout"


def test_dropped_stream_after_output_is_failed(vendor):
    vendor.behavior = "drop_stream"
    events = asyncio.run(collect(transport(vendor), stream=True))
    assert any(isinstance(e, Output) for e in events)
    assert isinstance(events[-1], Failed)


def test_unreachable_vendor_is_a_definite_rejection():
    t = OpenAICompatible(base_url="http://127.0.0.1:9/v1", api_key="k", timeout_seconds=2)
    events = asyncio.run(collect(t, stream=False))
    assert isinstance(events[-1], Rejected) and events[-1].status == 0


def test_the_key_never_appears_in_an_event_or_repr(vendor):
    vendor.behavior = "http_500"
    t = transport(vendor)
    events = asyncio.run(collect(t, stream=False))
    assert vendor.key not in repr(t) and all(vendor.key not in repr(e) for e in events)
