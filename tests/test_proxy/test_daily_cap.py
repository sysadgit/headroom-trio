"""Daily cap: counting, blocking, hot reload and fail-open behaviour."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from headroom.proxy.daily_cap import DailyCap, next_ist_midnight, parse_limits

import pytest

UTC = timezone.utc
T0 = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)  # 11:30 IST on 1 Dec
RESETS = datetime(2026, 12, 8, 3, 30, tzinfo=UTC)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


def snap(pct, polled, resets=RESETS):
    return SimpleNamespace(
        seven_day=SimpleNamespace(utilization_pct=pct, resets_at=resets), polled_at=polled
    )


def make(tmp_path, limits=None, clock=None):
    clock = clock or Clock(T0)
    box = {"snap": None}
    if limits is not None:
        (tmp_path / "cap.json").write_text(json.dumps(limits))
    cap = DailyCap(tmp_path / "cap.json", tmp_path / "state.json", lambda: box["snap"], clock)
    return cap, box, clock


def feed(box, clock, pct, resets=RESETS):
    box["snap"] = snap(pct, clock.now, resets)


def test_off_by_default_without_file(tmp_path):
    cap, box, clock = make(tmp_path)
    feed(box, clock, 50)
    assert not cap.check().blocked


def test_blocks_when_rise_reaches_cap_and_message_is_clear(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 15})
    feed(box, clock, 60)
    assert not cap.check().blocked  # count starts here
    clock.advance(minutes=5)
    feed(box, clock, 70)
    assert not cap.check().blocked  # 10 points
    clock.advance(minutes=5)
    feed(box, clock, 75)
    d = cap.check()
    assert d.blocked and "blocked by your organisation" in d.message and "00:00 IST" in d.message
    assert cap.status()["blocked_now"] is True


def test_raising_the_cap_unblocks_without_restart(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 15})
    feed(box, clock, 60)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 78)
    assert cap.check().blocked
    p = tmp_path / "cap.json"
    p.write_text(json.dumps({"mode": "enforce", "daily_points": 20, "pad": "x"}))
    assert not cap.check().blocked


def test_dry_run_only_reports(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "dry_run", "daily_points": 5})
    feed(box, clock, 10)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 30)
    d = cap.check()
    assert d.would_block and not d.blocked


def test_new_india_day_starts_fresh(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 15})
    feed(box, clock, 60)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 80)
    assert cap.check().blocked
    clock.now = next_ist_midnight(T0) + timedelta(minutes=10)
    assert not cap.check().blocked  # stale reading, new day: open
    feed(box, clock, 80)
    assert not cap.check().blocked  # first reading of the day, count restarts
    clock.advance(minutes=5)
    feed(box, clock, 90)
    assert not cap.check().blocked  # 10 points today


def test_window_reset_counts_new_usage_not_a_fall(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 15})
    feed(box, clock, 90)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 6, resets=RESETS + timedelta(days=7))  # allowance reset; 6 points used since
    assert not cap.check().blocked
    assert cap.status()["today_rise"] == 6.0
    clock.advance(minutes=5)
    feed(box, clock, 16, resets=RESETS + timedelta(days=7))
    assert cap.check().blocked  # 6 + 10 = 16


def test_no_reading_fails_open(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 1})
    assert not cap.check().blocked  # no reading at all


def test_stale_reading_fails_open_when_under_cap(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 15})
    feed(box, clock, 10)
    cap.check()
    clock.advance(hours=2)  # reading is now old and nothing says the cap was hit
    assert not cap.check().blocked
    assert "stale" in cap.status()["reading_problem"]


def test_block_holds_when_reading_goes_stale(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 1})
    feed(box, clock, 10)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 40)
    assert cap.check().blocked
    clock.advance(hours=3)  # nobody can send requests, so no fresh reading arrives
    assert cap.check().blocked
    clock.now = next_ist_midnight(T0) + timedelta(minutes=1)
    assert not cap.check().blocked  # new day


def test_bad_settings_keep_last_good(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 15})
    feed(box, clock, 60)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 80)
    assert cap.check().blocked
    (tmp_path / "cap.json").write_text("{not json")
    assert cap.check().blocked  # last good settings still in force


def _blocked_state(tmp_path, extra):
    cap, box, clock = make(tmp_path, dict({"mode": "enforce", "daily_points": 5}, **extra))
    feed(box, clock, 10)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 40)
    return cap


def test_exempt_person_and_device_continue(tmp_path):
    until = "2026-12-01T12:00:00+00:00"
    cap = _blocked_state(tmp_path, {"exempt_people": ["ceo:vignesh"], "exempt_devices": ["vignesh-mac"],
                                    "exempt_until": {"person:ceo:vignesh": until, "device:vignesh-mac": until}})
    assert cap.check("developer:x", None).blocked
    assert not cap.check("ceo:vignesh", None).blocked
    assert not cap.check("developer:x", "vignesh-mac").blocked
    assert cap.check(None, None).blocked  # unlabelled requests are not exempt
    assert cap.status()["exempt_people"] == ["ceo:vignesh"]


def test_revoking_an_exemption_takes_effect_on_reload(tmp_path):
    cap = _blocked_state(tmp_path, {"exempt_people": ["ceo:vignesh"],
                                    "exempt_until": {"person:ceo:vignesh": "2026-12-01T12:00:00+00:00"}})
    assert not cap.check("ceo:vignesh", None).blocked
    (tmp_path / "cap.json").write_text(json.dumps({"mode": "enforce", "daily_points": 5, "exempt_people": []}))
    assert cap.check("ceo:vignesh", None).blocked


def test_exemption_expires_and_one_without_expiry_is_not_exempt(tmp_path):
    cap = _blocked_state(tmp_path, {"exempt_people": ["ceo:vignesh", "dev:old"],
                                    "exempt_until": {"person:ceo:vignesh": "2026-12-01T06:30:00+00:00"}})
    assert not cap.check("ceo:vignesh", None).blocked
    assert cap.check("dev:old", None).blocked  # permanent (no expiry) exemptions no longer exist
    cap._clock.advance(hours=1) if hasattr(cap, "_clock") and hasattr(cap._clock, "advance") else None
    cap._clock = lambda: datetime(2026, 12, 1, 7, 30, tzinfo=UTC)
    assert cap.check("ceo:vignesh", None).blocked  # expired


def test_starts_on_keeps_cap_quiet_until_that_day(tmp_path):
    cap = _blocked_state(tmp_path, {"starts_on": "2026-12-02"})  # T0 is 1 Dec IST
    assert not cap.check("developer:x", None).blocked
    assert cap.status()["blocked_now"] is False


def test_message_says_the_org_is_blocking(tmp_path):
    d = _blocked_state(tmp_path, {}).check("developer:x", None)
    assert "blocked by your organisation" in d.message and "00:00 IST" in d.message


def test_lift_until_pauses_the_cap(tmp_path):
    lift = (T0 + timedelta(hours=3)).isoformat()
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 5, "lift_until": lift})
    feed(box, clock, 10)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 50)
    assert not cap.check().blocked
    clock.advance(hours=4)
    feed(box, clock, 51)
    assert cap.check().blocked


def test_counter_survives_restart(tmp_path):
    cap, box, clock = make(tmp_path, {"mode": "enforce", "daily_points": 15})
    feed(box, clock, 60)
    cap.check()
    clock.advance(minutes=5)
    feed(box, clock, 70)
    cap.check()
    cap2 = DailyCap(tmp_path / "cap.json", tmp_path / "state.json", lambda: box["snap"], clock)
    assert cap2.status()["today_rise"] == 10.0


@pytest.mark.parametrize(
    "raw",
    [[], {"mode": "stop"}, {"daily_points": 0}, {"daily_points": 500}, {"daily_points": True},
     {"lift_until": "junk"}, {"starts_on": "tomorrow"}, {"exempt_people": "ceo"}, {"exempt_people": [""]}],
)
def test_parse_rejects_bad_settings(raw):
    with pytest.raises(ValueError):
        parse_limits(raw)


def test_check_never_raises(tmp_path):
    def boom():
        raise RuntimeError("x")

    (tmp_path / "cap.json").write_text(json.dumps({"mode": "enforce"}))
    cap = DailyCap(tmp_path / "cap.json", tmp_path / "state.json", boom, Clock(T0))
    assert not cap.check().blocked
