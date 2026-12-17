"""Usage is booked from the PROVIDER's own counts, and a request the provider rejected books nothing.

Background (17 Dec 2026): Claude Code's compaction of an over-long chat was rejected upstream five times. The
streaming error branch finalized each one as a success with the proxy's own size estimate (about 7.6M tokens),
a few phantom output tokens (error body bytes // 40) and status 200, so one person looked like the heaviest user
of the day while the team's allowance never moved.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from headroom.proxy.handlers.streaming import StreamingMixin
from headroom.proxy.outcome import (
    RequestOutcome,
    emit_request_outcome,
    provider_total_input_tokens,
)


def test_provider_total_adds_cache_to_uncached_input():
    usage = {"input_tokens": 2, "cache_read_input_tokens": 186460, "cache_creation_input_tokens": 395}
    assert provider_total_input_tokens(usage) == 2 + 186460 + 395
    assert provider_total_input_tokens({"input_tokens": 2, "cache_creation_input_tokens": 188500}) == 188502


def test_provider_total_is_zero_without_usage():
    assert provider_total_input_tokens({}) == 0
    assert provider_total_input_tokens(None) == 0
    assert provider_total_input_tokens({"input_tokens": None, "cache_read_input_tokens": "x"}) == 0
    assert provider_total_input_tokens({"input_tokens": True}) == 0


def _handler():
    h = MagicMock()
    h.metrics.record_request = AsyncMock()
    h.metrics.record_failed = AsyncMock()
    h.cost_tracker = None
    h.logger = None
    h.usage_events = MagicMock()
    return h


def _outcome(**over) -> RequestOutcome:
    base = dict(
        request_id="r1",
        provider="anthropic",
        model="claude-sonnet-5",
        original_tokens=7_600_000,
        optimized_tokens=7_600_000,
        output_tokens=4,
        tokens_saved=0,
        attempted_input_tokens=7_600_000,
        total_latency_ms=6000.0,
        overhead_ms=10.0,
    )
    base.update(over)
    return RequestOutcome(**base)


@pytest.mark.asyncio
async def test_rejected_request_books_no_usage_and_is_recorded_as_failed():
    h = _handler()
    await emit_request_outcome(h, _outcome(status_code=400))
    h.metrics.record_failed.assert_awaited_once_with(provider="anthropic")
    h.metrics.record_request.assert_not_awaited()          # nothing reaches the success statistics
    kwargs = h.usage_events.record.call_args.kwargs
    assert kwargs["status"] == 400
    assert kwargs["input_tokens"] == 0 and kwargs["output_tokens"] == 0
    assert kwargs["cache_read_tokens"] == 0 and kwargs["cache_write_tokens"] == 0


@pytest.mark.asyncio
async def test_server_error_still_recorded_as_failed_with_zero_tokens():
    h = _handler()
    await emit_request_outcome(h, _outcome(status_code=529))
    h.metrics.record_failed.assert_awaited_once()
    assert h.usage_events.record.call_args.kwargs["input_tokens"] == 0


@pytest.mark.asyncio
async def test_success_books_the_providers_count_not_the_local_estimate():
    h = _handler()
    outcome = _outcome(
        output_tokens=301,
        provider_input_tokens=188_502,
        cache_write_tokens=188_500,
        uncached_input_tokens=2,
        optimized_tokens=144_730,
        original_tokens=144_730,
        attempted_input_tokens=144_730,
    )
    await emit_request_outcome(h, outcome)
    assert h.usage_events.record.call_args.kwargs["input_tokens"] == 188_502
    assert h.metrics.record_request.call_args.kwargs["input_tokens"] == 188_502


def test_from_stream_carries_status_and_provider_count():
    o = RequestOutcome.from_stream(
        body={"messages": []}, provider="anthropic", model="m", request_id="r", original_tokens=10,
        optimized_tokens=10, output_tokens=0, tokens_saved=0, transforms_applied=[], total_latency_ms=1.0,
        overhead_ms=0.0, tags=None, client=None, status_code=400, provider_input_tokens=0,
    )
    assert o.status_code == 400 and o.provider_input_tokens == 0
    o2 = RequestOutcome.from_stream(
        body={"messages": []}, provider="anthropic", model="m", request_id="r", original_tokens=10,
        optimized_tokens=10, output_tokens=5, tokens_saved=0, transforms_applied=[], total_latency_ms=1.0,
        overhead_ms=0.0, tags=None, client=None, provider_input_tokens=77,
    )
    assert o2.status_code == 200 and o2.provider_input_tokens == 77


class _Finalizer(StreamingMixin):
    def __init__(self):
        self.config = MagicMock(log_full_messages=False)
        self.outcomes: list[RequestOutcome] = []

    async def _record_request_outcome(self, outcome):
        self.outcomes.append(outcome)


def _state(**over):
    state = {
        "input_tokens": None, "output_tokens": None, "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None, "cache_creation_ephemeral_5m_input_tokens": None,
        "cache_creation_ephemeral_1h_input_tokens": None, "total_bytes": 0, "ttfb_ms": None,
        "sse_buffer": bytearray(),
    }
    state.update(over)
    return state


async def _finalize(h, state, **over):
    kwargs = dict(
        body={"messages": []}, provider="anthropic", model="claude-sonnet-5", request_id="r1",
        original_tokens=7_600_000, optimized_tokens=7_600_000, tokens_saved=0, transforms_applied=[],
        optimization_latency=1.0, stream_state=state, start_time=0.0,
    )
    kwargs.update(over)
    await h._finalize_stream_response(**kwargs)
    return h.outcomes[-1]


@pytest.mark.asyncio
async def test_streaming_upstream_error_is_not_booked_as_a_successful_request():
    error_body = json.dumps(
        {"type": "error", "error": {"type": "invalid_request_error", "message": "prompt is too long: 7618773 tokens"}}
    ).encode()
    h = _Finalizer()
    outcome = await _finalize(h, _state(total_bytes=len(error_body)), status_code=400)
    assert outcome.status_code == 400
    assert outcome.output_tokens == 0                     # not total_bytes // 40
    assert outcome.provider_input_tokens == 0
    hh = _handler()
    await emit_request_outcome(hh, outcome)
    assert hh.usage_events.record.call_args.kwargs["input_tokens"] == 0
    hh.metrics.record_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_streaming_success_books_the_providers_prompt_size():
    h = _Finalizer()
    state = _state(input_tokens=2, output_tokens=301, cache_creation_input_tokens=188_500, cache_read_input_tokens=0)
    outcome = await _finalize(h, state, optimized_tokens=144_730, original_tokens=144_730)
    assert outcome.status_code == 200
    assert outcome.provider_input_tokens == 188_502
    assert outcome.uncached_input_tokens == 2             # the provider's own uncached count
    assert outcome.output_tokens == 301


@pytest.mark.asyncio
async def test_streaming_success_without_usage_falls_back_to_the_estimate(caplog):
    h = _Finalizer()
    with caplog.at_level("WARNING"):
        outcome = await _finalize(h, _state(output_tokens=5), optimized_tokens=1234, original_tokens=1234)
    assert outcome.provider_input_tokens == 0              # emit_request_outcome then falls back to optimized_tokens
    assert any("no usage reported" in r.message for r in caplog.records)
