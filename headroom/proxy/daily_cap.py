"""Team-wide daily cap on how much of the shared weekly allowance may be used.

One number, set by an admin: ``daily_points``. It is how many percentage points of
the 7-day allowance the whole team may use per India-time day. When today's rise
reaches it, Anthropic requests are refused with a clear message until midnight
India time. The number lives in a small JSON file that is re-read when it changes,
so raising 15 to 20 needs no rebuild and no restart.

Rules kept deliberately safe, because this can stop everyone at once:

* **Off by default.** No file, or mode "off": nothing changes.
* **Fail open.** A missing/stale usage reading, an unreadable file or any error lets
  requests through (and logs it). A glitch must never take the team down.
* **Dry run.** Mode "dry_run" only logs what would have been blocked.
* **Bad file on reload** keeps the last good settings, like the device-token file.
* The proxy only READS the settings file. The admin site writes it. The proxy writes
  only its own counter file (today's rise), never the settings.

Settings file (JSON object)::

    {"mode": "enforce", "daily_points": 15, "starts_on": "2026-12-02",
     "exempt_people": ["ceo:vignesh"], "exempt_devices": [], "lift_until": null,
     "updated_at": "2026-12-01T10:00:00Z", "updated_by": "admin"}

``starts_on`` (India-time day) keeps the cap quiet until that day. People and devices
listed as exempt are never blocked. A person is the ``team:name`` project label; it is
self-declared by the client, so a device (the name of a device token) is the stronger
way to exempt someone.

``lift_until`` (an ISO time) pauses the cap until then, for emergencies.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

LIMITS_FILE_ENV = "HEADROOM_DAILY_CAP_FILE"
STATE_FILE_ENV = "HEADROOM_DAILY_CAP_STATE_FILE"
MODES = ("off", "dry_run", "enforce")
MIN_POINTS, MAX_POINTS = 1.0, 100.0
STALE_AFTER_S = 1800  # a usage reading older than this is not trusted: fail open
IST = timezone(timedelta(hours=5, minutes=30), "IST")


def _config_dir() -> Path:
    explicit = os.environ.get("HEADROOM_CONFIG_DIR", "").strip()
    if explicit:
        return Path(explicit)
    workspace = os.environ.get("HEADROOM_WORKSPACE_DIR", "").strip()
    if workspace:
        return Path(workspace) / "config"
    return Path.home() / ".headroom" / "config"


def default_limits_file() -> Path:
    explicit = os.environ.get(LIMITS_FILE_ENV, "").strip()
    return Path(explicit) if explicit else _config_dir() / "daily_cap.json"


def default_state_file() -> Path:
    explicit = os.environ.get(STATE_FILE_ENV, "").strip()
    return Path(explicit) if explicit else _config_dir() / "daily_cap_state.json"


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def ist_day(moment: datetime) -> str:
    return moment.astimezone(IST).strftime("%Y-%m-%d")


def next_ist_midnight(moment: datetime) -> datetime:
    local = moment.astimezone(IST)
    return (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(
        timezone.utc
    )


@dataclass(frozen=True)
class Limits:
    mode: str = "off"
    daily_points: float = 15.0
    lift_until: datetime | None = None
    starts_on: str | None = None
    exempt_people: tuple = ()
    exempt_devices: tuple = ()
    exempt_until: Any = field(default_factory=dict)  # "person:team:name" / "device:name" -> expiry time
    updated_at: str | None = None
    updated_by: str | None = None


def _names(raw: Any, label: str) -> tuple:
    if raw in (None, []):
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError("%s must be a list of names" % label)
    if len(raw) > 500:
        raise ValueError("%s is too long" % label)
    return tuple(dict.fromkeys(x.strip()[:128] for x in raw))


def _expiries(raw: Any) -> dict:
    out: dict = {}
    if isinstance(raw, dict):
        for key, value in list(raw.items())[:1000]:
            moment = _parse_time(value) if isinstance(value, str) else None
            if isinstance(key, str) and moment is not None:
                out[key] = moment
    return out


def is_exempt(limits: "Limits", kind: str, name: str | None, now: datetime) -> bool:
    """Exempt only while the expiry time has not passed. A name without an expiry is not exempt."""
    if not name:
        return False
    names = limits.exempt_people if kind == "person" else limits.exempt_devices
    until = limits.exempt_until.get("%s:%s" % (kind, name))
    return name in names and until is not None and now < until


def parse_limits(raw: Any) -> Limits:
    """Validate a settings object. Raises ValueError when it is not usable."""
    if not isinstance(raw, dict):
        raise ValueError("settings must be a JSON object")
    mode = raw.get("mode", "off")
    if mode not in MODES:
        raise ValueError("mode must be one of %s" % (", ".join(MODES),))
    points = raw.get("daily_points", 15)
    if isinstance(points, bool) or not isinstance(points, (int, float)):
        raise ValueError("daily_points must be a number")
    if not MIN_POINTS <= float(points) <= MAX_POINTS:
        raise ValueError("daily_points must be between %g and %g" % (MIN_POINTS, MAX_POINTS))
    lift = raw.get("lift_until")
    lift_at = _parse_time(lift) if lift else None
    if lift and lift_at is None:
        raise ValueError("lift_until must be an ISO time or null")
    starts = raw.get("starts_on")
    if starts is not None:
        try:
            datetime.strptime(str(starts), "%Y-%m-%d")
        except ValueError:
            raise ValueError("starts_on must be a date like 2026-12-02 or null") from None
        starts = str(starts)
    return Limits(
        mode=mode,
        daily_points=float(points),
        lift_until=lift_at,
        starts_on=starts,
        exempt_people=_names(raw.get("exempt_people"), "exempt_people"),
        exempt_devices=_names(raw.get("exempt_devices"), "exempt_devices"),
        exempt_until=_expiries(raw.get("exempt_until")),
        updated_at=raw.get("updated_at") if isinstance(raw.get("updated_at"), str) else None,
        updated_by=str(raw.get("updated_by"))[:64] if raw.get("updated_by") else None,
    )


@dataclass(frozen=True)
class Decision:
    blocked: bool = False  # refuse this request now
    would_block: bool = False  # dry run: would have been refused
    message: str = ""


OPEN = Decision()


class DailyCap:
    def __init__(
        self,
        limits_path: Path | str | None = None,
        state_path: Path | str | None = None,
        snapshot_getter: Callable[[], Any] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._limits_path = Path(limits_path) if limits_path else default_limits_file()
        self._state_path = Path(state_path) if state_path else default_state_file()
        self._snapshot_getter = snapshot_getter
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._limits = Limits()
        self._limits_stamp: tuple[int, int] | None = None
        self._warned_stamp: tuple[int, int] | None = None
        self._state: dict[str, Any] = self._read_state()
        self._seen_poll: str | None = None
        self._last_logged: str | None = None

    # ---- settings ---------------------------------------------------------
    def _refresh_limits(self) -> None:
        try:
            stat = self._limits_path.stat()
        except FileNotFoundError:
            if self._limits_stamp is not None:
                logger.info("event=daily_cap_file_removed path=%s", self._limits_path)
            self._limits, self._limits_stamp = Limits(), None
            return
        except OSError as exc:
            logger.warning("event=daily_cap_stat_failed path=%s error=%s", self._limits_path, exc)
            return
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp in (self._limits_stamp, self._warned_stamp):
            return
        try:
            with open(self._limits_path, encoding="utf-8") as handle:
                limits = parse_limits(json.load(handle))
        except (OSError, ValueError) as exc:
            self._warned_stamp = stamp
            logger.warning(
                "event=daily_cap_reload_failed path=%s error=%s keeping previous settings",
                self._limits_path,
                exc,
            )
            return
        self._limits, self._limits_stamp, self._warned_stamp = limits, stamp, None
        logger.info(
            "event=daily_cap_loaded mode=%s daily_points=%g", limits.mode, limits.daily_points
        )

    # ---- today's counter ----------------------------------------------------
    def _read_state(self) -> dict[str, Any]:
        try:
            with open(self._state_path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._state), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except OSError as exc:  # never fail a request because the counter cannot be saved
            logger.warning("event=daily_cap_state_write_failed error=%s", exc)

    def _update_counter(self, now: datetime) -> str | None:
        """Fold the latest usage reading into today's rise. Returns a reason when unusable."""
        getter = self._snapshot_getter
        snap = getter() if getter else None
        if snap is None:
            return "no usage reading yet"
        window = getattr(snap, "seven_day", None)
        pct = getattr(window, "utilization_pct", None)
        resets = getattr(window, "resets_at", None)
        polled = getattr(snap, "polled_at", None)
        if pct is None or resets is None or polled is None:
            return "usage reading incomplete"
        if polled.tzinfo is None:
            polled = polled.replace(tzinfo=timezone.utc)
        if (now - polled).total_seconds() > STALE_AFTER_S:
            return "usage reading is stale"
        poll_key = polled.isoformat()
        if poll_key == self._seen_poll:
            return None
        self._seen_poll = poll_key
        st = self._state
        today = ist_day(now)
        pct = float(pct)
        last_resets = _parse_time(st.get("last_resets"))
        if st.get("day") != today or last_resets is None:
            # First reading of a new day (or first run): the count starts here.
            st.update(day=today, rise=0.0, last_pct=pct)
        elif abs((resets - last_resets).total_seconds()) > 120:
            # The allowance window reset since the last reading: what is used now is all new.
            st["rise"] = float(st.get("rise", 0.0)) + max(pct, 0.0)
            st["last_pct"] = pct
        else:
            step = pct - float(st.get("last_pct", pct))
            if step > 0:
                st["rise"] = float(st.get("rise", 0.0)) + step
            st["last_pct"] = pct
        st["last_resets"] = resets.isoformat()
        st["polled_at"] = polled.isoformat()
        self._write_state()
        return None

    # ---- the decision -------------------------------------------------------
    def check(self, person: str | None = None, device: str | None = None) -> Decision:
        try:
            return self._check(person, device)
        except Exception:  # fail open, always
            logger.exception("event=daily_cap_check_failed failing open")
            return OPEN

    def _check(self, person: str | None, device: str | None) -> Decision:
        now = self._clock()
        with self._lock:
            self._refresh_limits()
            limits = self._limits
            if limits.mode == "off":
                return OPEN
            reason = self._update_counter(now)  # keep counting while lifted, so the tally stays right
            if limits.lift_until is not None and now < limits.lift_until:
                return OPEN
            if limits.starts_on and ist_day(now) < limits.starts_on:
                return OPEN  # not started yet
            if self._state.get("day") != ist_day(now):
                return OPEN  # new day, no count yet: do not carry yesterday's block over
            rise = float(self._state.get("rise", 0.0))
            if rise < limits.daily_points:
                if reason is not None and self._last_logged != reason:
                    logger.warning("event=daily_cap_open reason=%r", reason)
                self._last_logged = reason
                return OPEN  # under the cap, or no usable reading to say otherwise: fail open
            # Over the cap today. Once blocked nobody sends requests, so the usage reading goes stale;
            # the tally cannot go down within a day, so the block holds until midnight regardless.
            self._last_logged = None
        if is_exempt(limits, "person", person, now) or is_exempt(limits, "device", device, now):
            logger.info("event=daily_cap_exempt person=%s device=%s", person, device)
            return OPEN
        message = (
            "Claude usage is being blocked by your organisation. The team has reached today's "
            "daily Claude limit (%.0f%% of the weekly allowance used today, limit %.0f%%). "
            "Access resumes at 00:00 IST. Please use another provider until then, or ask an "
            "admin if you need an exemption." % (rise, limits.daily_points)
        )
        if limits.mode == "dry_run":
            logger.info("event=daily_cap_would_block rise=%.1f cap=%g", rise, limits.daily_points)
            return Decision(would_block=True, message=message)
        logger.info("event=daily_cap_blocked rise=%.1f cap=%g", rise, limits.daily_points)
        return Decision(blocked=True, message=message)

    def status(self) -> dict[str, Any]:
        """Numbers only, for the admin site. Never raises."""
        try:
            now = self._clock()
            with self._lock:
                self._refresh_limits()
                reason = self._update_counter(now) if self._limits.mode != "off" else None
                limits, st = self._limits, dict(self._state)
            today_rise = float(st.get("rise", 0.0)) if st.get("day") == ist_day(now) else 0.0
            lifted = limits.lift_until is not None and now < limits.lift_until
            return {
                "mode": limits.mode,
                "daily_points": limits.daily_points,
                "today_rise": round(today_rise, 1),
                "day": ist_day(now),
                "blocked_now": limits.mode == "enforce"
                and not lifted
                and not (limits.starts_on and ist_day(now) < limits.starts_on)
                and today_rise >= limits.daily_points,
                "lift_until": limits.lift_until.isoformat() if limits.lift_until else None,
                "starts_on": limits.starts_on,
                "exempt_people": list(limits.exempt_people),
                "exempt_devices": list(limits.exempt_devices),
                "exempt_until": {k: v.isoformat() for k, v in limits.exempt_until.items()},
                "resumes_at": next_ist_midnight(now).isoformat(),
                "reading_problem": reason,
                "updated_at": limits.updated_at,
                "updated_by": limits.updated_by,
            }
        except Exception:
            logger.exception("event=daily_cap_status_failed")
            return {"mode": "unknown"}
