"""Vendor usage frames: a malformed count is never billed as a real one (#343 review)."""

import pytest

from inference_exchange.coordinator.supply.vendors.dispatch import _usage_frame


@pytest.mark.parametrize("field", ["prompt_tokens", "completion_tokens"])
@pytest.mark.parametrize("bad", [True, False, 1.5, "3", None])
def test_a_non_integer_token_count_becomes_invalid_usage(field, bad):
    usage = {"prompt_tokens": 3, "completion_tokens": 4, field: bad}
    frame = _usage_frame("r", usage)
    got = frame.input_tokens if field == "prompt_tokens" else frame.tokens_generated
    assert got == -1  # pricing.parse_usage rejects a negative count


def test_a_boolean_cached_count_is_not_trusted():
    frame = _usage_frame("r", {"prompt_tokens": 3, "completion_tokens": 4, "cached_tokens": True})
    assert frame.cached_tokens in (0, -1)


def test_integer_counts_pass_through():
    frame = _usage_frame("r", {"prompt_tokens": 3, "completion_tokens": 4,
                               "prompt_tokens_details": {"cached_tokens": 2}})
    assert (frame.input_tokens, frame.tokens_generated, frame.cached_tokens) == (3, 4, 2)
