"""Tests for per-request usage events (headroom.proxy.usage_events)."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from headroom.proxy.usage_events import (
    DISABLE_FILE,
    ENV_DIR,
    ENV_ENABLE,
    ENV_KEY_HASH,
    EVENT_FIELDS,
    KEY_HEADER,
    UsageEventRecorder,
)

KEY = "ue_test_key_123"
KEY_HASH = hashlib.sha256(KEY.encode()).hexdigest()


def _rec(tmp_path, **kw) -> UsageEventRecorder:
    kw.setdefault("enabled", True)
    kw.setdefault("key_sha256", KEY_HASH)
    kw.setdefault("start_worker", False)  # tests flush by hand, no timing games
    return UsageEventRecorder(tmp_path, **kw)


def _one(rec, **over) -> None:
    args = dict(
        project="developer:test",
        model="claude-sonnet-4-5",
        provider="anthropic",
        status=200,
        input_tokens=1000,
        output_tokens=200,
        cache_read_tokens=600,
        cache_write_tokens=100,
        uncached_input_tokens=300,
        tokens_saved=50,
        latency_ms=812.4,
    )
    args.update(over)
    rec.record(**args)


# ---------------------------------------------------------------------------
# Off by default, instant off switch
# ---------------------------------------------------------------------------


def test_off_by_default_writes_nothing(tmp_path) -> None:
    rec = UsageEventRecorder(tmp_path, start_worker=False)
    _one(rec)
    assert rec.flush() == 0
    assert list(tmp_path.iterdir()) == []
    assert rec.stats()["active"] is False


def test_from_env_off_unless_set(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv(ENV_DIR, str(tmp_path))
    monkeypatch.delenv(ENV_ENABLE, raising=False)
    assert UsageEventRecorder.from_env().enabled is False
    monkeypatch.setenv(ENV_ENABLE, "1")
    rec = UsageEventRecorder.from_env()
    try:
        assert rec.enabled is True
    finally:
        rec.stop()


def test_disabled_file_stops_recording_without_restart(tmp_path) -> None:
    rec = _rec(tmp_path)
    _one(rec)
    assert rec.flush() == 1
    (tmp_path / DISABLE_FILE).touch()
    rec._last_disable_check = 0.0  # let the 5 s cache expire
    _one(rec)
    assert rec.flush() == 0
    (tmp_path / DISABLE_FILE).unlink()
    rec._last_disable_check = 0.0
    _one(rec)
    assert rec.flush() == 1


# ---------------------------------------------------------------------------
# Numbers only
# ---------------------------------------------------------------------------


def test_event_has_only_allowlisted_fields_and_no_long_text(tmp_path) -> None:
    rec = _rec(tmp_path)
    _one(rec, project="developer:" + "x" * 5000, model="m\x00od\nel" + "y" * 5000)
    rec.flush()
    event = rec.events_after(0)["events"][0]
    assert tuple(event.keys()) == EVENT_FIELDS
    for key, value in event.items():
        assert isinstance(value, (int, float, str)), key
        if isinstance(value, str):
            assert len(value) <= 128, key
            assert not any(ord(c) < 32 for c in value), key
    line = (next(tmp_path.glob("usage_events-*.jsonl"))).read_text().strip()
    assert set(json.loads(line)) == set(EVENT_FIELDS)


def test_record_signature_cannot_carry_content(tmp_path) -> None:
    rec = _rec(tmp_path)
    with pytest.raises(TypeError):
        rec.record(project="a:b", model="m", provider="p", prompt="secret text")  # type: ignore[call-arg]


def test_garbage_values_are_clamped(tmp_path) -> None:
    rec = _rec(tmp_path)
    _one(rec, input_tokens=-5, output_tokens="abc", latency_ms=float("nan"), status=None)
    rec.flush()
    e = rec.events_after(0)["events"][0]
    assert e["input_tokens"] == 0 and e["output_tokens"] == 0
    assert e["latency_ms"] == 0.0 and e["status"] == 0


def test_cost_matches_the_function_behind_stats_totals(tmp_path) -> None:
    from headroom.proxy import savings_tracker as st

    rec = _rec(tmp_path)
    _one(rec)
    rec.flush()
    e = rec.events_after(0)["events"][0]
    expected = st._estimate_input_cost_usd(
        "claude-sonnet-4-5",
        1000,
        cache_read_tokens=600,
        cache_write_tokens=100,
        uncached_input_tokens=300,
    )
    assert e["input_cost_usd"] == pytest.approx(expected, rel=1e-6, abs=1e-8)
    assert e["output_cost_usd"] >= 0.0


def test_unknown_model_does_not_break_recording(tmp_path) -> None:
    rec = _rec(tmp_path)
    _one(rec, model="totally-unknown-model-9")
    assert rec.flush() == 1
    assert rec.events_after(0)["events"][0]["input_cost_usd"] >= 0.0


# ---------------------------------------------------------------------------
# Never hurts the request path
# ---------------------------------------------------------------------------


def test_full_queue_drops_and_counts_instead_of_blocking(tmp_path) -> None:
    rec = _rec(tmp_path, pending_max=3)
    for _ in range(10):
        _one(rec)
    assert rec.stats()["pending"] == 3
    assert rec.stats()["dropped"] == 7
    assert rec.flush() == 3


def test_record_never_raises_even_if_disk_is_unwritable(tmp_path) -> None:
    blocker = tmp_path / "file_not_dir"
    blocker.write_text("x")
    rec = _rec(blocker / "events")  # parent is a file, so mkdir must fail
    _one(rec)
    assert rec.flush() == 1  # event is still numbered and served from memory
    assert rec.stats()["write_errors"] == 1
    assert rec.events_after(0)["events"][0]["seq"] == 1


def test_record_is_fast(tmp_path) -> None:
    rec = _rec(tmp_path, pending_max=100000)
    start = time.perf_counter()
    n = 20000
    for _ in range(n):
        _one(rec)
    per_call_us = (time.perf_counter() - start) / n * 1e6
    # Generous ceiling (CI machines vary); the real figure is a few microseconds.
    assert per_call_us < 100, per_call_us


# ---------------------------------------------------------------------------
# Numbering, restart and reading
# ---------------------------------------------------------------------------


def test_sequence_numbers_increase_and_resume_after_restart(tmp_path) -> None:
    rec = _rec(tmp_path)
    for _ in range(3):
        _one(rec)
    rec.flush()
    assert [e["seq"] for e in rec.events_after(0)["events"]] == [1, 2, 3]

    again = _rec(tmp_path)  # a restart: new object, same folder
    _one(again)
    again.flush()
    assert again.events_after(3)["events"][0]["seq"] == 4


def test_events_after_pages_and_never_repeats(tmp_path) -> None:
    rec = _rec(tmp_path)
    for _ in range(7):
        _one(rec)
    rec.flush()
    first = rec.events_after(0, limit=3)
    assert [e["seq"] for e in first["events"]] == [1, 2, 3]
    second = rec.events_after(3, limit=10)
    assert [e["seq"] for e in second["events"]] == [4, 5, 6, 7]
    assert rec.events_after(7)["events"] == []
    assert rec.events_after(7)["last_seq"] == 7


def test_reads_from_files_when_cursor_is_older_than_memory(tmp_path) -> None:
    rec = _rec(tmp_path, ring_size=2)
    for _ in range(6):
        _one(rec)
    rec.flush()
    got = rec.events_after(1)
    assert [e["seq"] for e in got["events"]] == [2, 3, 4, 5, 6]
    assert got["gap"] is False


def test_gap_is_reported_when_old_events_are_gone(tmp_path) -> None:
    rec = _rec(tmp_path, ring_size=2)
    for _ in range(6):
        _one(rec)
    rec.flush()
    # Simulate retention having removed the start of the history.
    path = next(tmp_path.glob("usage_events-*.jsonl"))
    kept = path.read_text().splitlines()[3:]
    path.write_text("\n".join(kept) + "\n")
    got = rec.events_after(0)
    assert got["gap"] is True
    assert [e["seq"] for e in got["events"]] == [4, 5, 6]


def test_old_files_are_removed_after_retention(tmp_path) -> None:
    old_day = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y%m%d")
    old = tmp_path / f"usage_events-{old_day}.jsonl"
    old.write_text('{"seq":1}\n')
    rec = _rec(tmp_path, retain_days=7)
    _one(rec)
    rec.flush()
    assert not old.exists()
    assert any(tmp_path.glob("usage_events-*.jsonl"))


def test_stop_flushes_everything_queued_not_just_one_batch(tmp_path) -> None:
    rec = _rec(tmp_path, pending_max=100000)
    for _ in range(5300):  # more than one 5000-event flush batch
        _one(rec)
    rec.stop(timeout=30)
    assert rec.stats()["pending"] == 0
    assert rec.stats()["last_seq"] == 5300
    lines = sum(len(p.read_text().splitlines()) for p in tmp_path.glob("usage_events-*.jsonl"))
    assert lines == 5300


def test_background_worker_flushes_by_itself(tmp_path) -> None:
    rec = _rec(tmp_path, start_worker=True, flush_interval_s=0.02)
    try:
        _one(rec)
        deadline = time.time() + 3
        while time.time() < deadline and rec.stats()["last_seq"] == 0:
            time.sleep(0.02)
        assert rec.stats()["last_seq"] == 1
    finally:
        rec.stop()


# ---------------------------------------------------------------------------
# Read key
# ---------------------------------------------------------------------------


def test_key_check(tmp_path) -> None:
    rec = _rec(tmp_path)
    assert rec.key_is_valid(KEY) is True
    assert rec.key_is_valid("wrong") is False
    assert rec.key_is_valid("") is False
    assert rec.key_is_valid(None) is False
    assert rec.key_is_valid("k" * 5000) is False
    assert _rec(tmp_path, key_sha256="").key_is_valid(KEY) is False
    assert _rec(tmp_path, enabled=False).key_is_valid(KEY) is False


# ---------------------------------------------------------------------------
# End to end through the app
# ---------------------------------------------------------------------------

MESSAGES = "/v1/messages"


def _app_client(monkeypatch, tmp_path, *, enabled=True, key=True):
    from headroom.proxy.server import ProxyConfig, create_app

    monkeypatch.setenv(ENV_DIR, str(tmp_path))
    monkeypatch.setenv("HEADROOM_DEVICE_TOKENS_FILE", str(tmp_path / "no_tokens.json"))
    if enabled:
        monkeypatch.setenv(ENV_ENABLE, "1")
    else:
        monkeypatch.delenv(ENV_ENABLE, raising=False)
    if key:
        monkeypatch.setenv(ENV_KEY_HASH, KEY_HASH)
    else:
        monkeypatch.delenv(ENV_KEY_HASH, raising=False)
    cfg = ProxyConfig(
        optimize=False,
        cache_enabled=False,
        rate_limit_enabled=False,
        cost_tracking_enabled=False,
        ccr_inject_tool=False,
        ccr_handle_responses=False,
        ccr_context_tracking=False,
        mode="token",
    )
    client = TestClient(create_app(cfg))
    client.__enter__()
    upstream = MagicMock()
    upstream.post = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "SECRET-REPLY-TEXT"}],
                "usage": {"input_tokens": 120, "output_tokens": 30},
            },
            request=httpx.Request("POST", "http://up/v1/messages"),
        )
    )
    upstream.aclose = AsyncMock()
    client.app.state.proxy.http_client = upstream
    return client


def test_route_is_404_without_the_key(monkeypatch, tmp_path) -> None:
    client = _app_client(monkeypatch, tmp_path)
    try:
        assert client.get("/usage-events").status_code == 404
        assert client.get("/usage-events", headers={KEY_HEADER: "nope"}).status_code == 404
        assert client.get("/usage-events", headers={KEY_HEADER: KEY}).status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_route_is_404_when_feature_off_or_no_key_configured(monkeypatch, tmp_path) -> None:
    client = _app_client(monkeypatch, tmp_path, enabled=False)
    try:
        assert client.get("/usage-events", headers={KEY_HEADER: KEY}).status_code == 404
    finally:
        client.__exit__(None, None, None)
    client = _app_client(monkeypatch, tmp_path, key=False)
    try:
        assert client.get("/usage-events", headers={KEY_HEADER: KEY}).status_code == 404
    finally:
        client.__exit__(None, None, None)


def test_route_works_when_project_is_required(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HEADROOM_REQUIRE_PROJECT", "1")
    client = _app_client(monkeypatch, tmp_path)
    try:
        assert client.get("/usage-events", headers={KEY_HEADER: KEY}).status_code == 200
    finally:
        client.__exit__(None, None, None)


def test_a_real_request_produces_one_event_with_no_text(monkeypatch, tmp_path) -> None:
    client = _app_client(monkeypatch, tmp_path)
    try:
        body = {
            "model": "claude-sonnet-4-5",
            "max_tokens": 16,
            "messages": [{"role": "user", "content": "SECRET-PROMPT-TEXT"}],
        }
        resp = client.post(MESSAGES, json=body, headers={"x-headroom-project": "sysad:anand"})
        assert resp.status_code == 200
        recorder = client.app.state.proxy.usage_events
        recorder.flush()
        got = client.get("/usage-events?after=0", headers={KEY_HEADER: KEY}).json()
        assert got["last_seq"] == len(got["events"]) >= 1
        event = got["events"][-1]
        assert event["project"] == "sysad:anand"
        assert event["model"] == "claude-sonnet-4-5"
        assert event["status"] == 200
        raw = json.dumps(got) + "".join(p.read_text() for p in tmp_path.glob("*.jsonl"))
        assert "SECRET-PROMPT-TEXT" not in raw
        assert "SECRET-REPLY-TEXT" not in raw
    finally:
        client.__exit__(None, None, None)


def test_feature_off_means_requests_behave_exactly_as_before(monkeypatch, tmp_path) -> None:
    client = _app_client(monkeypatch, tmp_path, enabled=False)
    try:
        body = {"model": "claude-sonnet-4-5", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
        assert client.post(MESSAGES, json=body, headers={"x-headroom-project": "sysad:anand"}).status_code == 200
        assert list(tmp_path.glob("*.jsonl")) == []
    finally:
        client.__exit__(None, None, None)
