"""Per-request usage events: numbers only, never prompt or reply text.

Why this exists
---------------
``/stats`` only exposes running totals per project, so anything reading it can see
usage no finer than its own polling interval. This module records one small event
per finished request (who, which model, how many tokens, what it cost) so a
consumer such as the Headroom sidecar can show each request as it happens and
build exact hourly history.

Design rules (kept conservative so this can never hurt the request path):

* **Opt-in.** Nothing happens unless ``HEADROOM_USAGE_EVENTS`` is truthy.
* **Instant off switch.** Creating a file named ``disabled`` in the events
  directory stops recording within a few seconds, with no restart.
* **Never on the request path.** ``record()`` only appends a tuple to a bounded
  queue. A background thread does the price lookup, numbering and file writing.
  If the queue is full the event is dropped and counted; a request is never
  slowed, failed or blocked by this module.
* **Numbers only.** Events have a fixed allowlist of fields. The only strings
  are the project label, model name and provider, each length-limited and
  stripped of control characters. No prompt, reply, header, URL or file name is
  ever stored.
* **Read access needs a key.** The read route requires a secret in the
  ``x-headroom-events-key`` header. Only its SHA-256 hash is configured
  (``HEADROOM_USAGE_EVENTS_KEY_SHA256``). Without a configured hash the route
  answers 404. A "local only" check is not used because Docker's port mapping
  makes every caller, including remote ones, look like the bridge gateway.
* **Durable and resumable.** Events are appended to one JSONL file per UTC day
  with a running sequence number that survives restarts, so a consumer can ask
  for "everything after sequence N" and never miss or double count.
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ENV_ENABLE = "HEADROOM_USAGE_EVENTS"
ENV_KEY_HASH = "HEADROOM_USAGE_EVENTS_KEY_SHA256"
ENV_DIR = "HEADROOM_USAGE_EVENTS_DIR"
ENV_RETAIN_DAYS = "HEADROOM_USAGE_EVENTS_RETAIN_DAYS"
KEY_HEADER = "x-headroom-events-key"
DISABLE_FILE = "disabled"

DEFAULT_RETAIN_DAYS = 7
DEFAULT_RING_SIZE = 5000
DEFAULT_PENDING_MAX = 20000
DEFAULT_FLUSH_INTERVAL_S = 0.25
_DISABLE_CHECK_EVERY_S = 5.0
_MAX_LABEL = 128
_MAX_KEY_LENGTH = 256
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# Fixed schema. Anything not listed here can never reach the file or the route.
EVENT_FIELDS: tuple[str, ...] = (
    "seq",
    "ts",
    "project",
    "model",
    "provider",
    "status",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "uncached_input_tokens",
    "tokens_saved",
    "latency_ms",
    "input_cost_usd",
    "output_cost_usd",
)

_TRUTHY = {"1", "true", "yes", "on"}


def _label(value: Any) -> str:
    """Length-limit and clean a label so it can never carry content."""
    if not isinstance(value, str):
        return ""
    return _CONTROL_CHARS.sub("", value).strip()[:_MAX_LABEL]


def _int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _float(value: Any) -> float:
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return number if number >= 0 and number == number else 0.0  # drops NaN and negatives


def default_events_dir() -> Path:
    """``HEADROOM_USAGE_EVENTS_DIR``, else ``$HEADROOM_WORKSPACE_DIR/usage_events``,
    else ``~/.headroom/usage_events``."""
    explicit = os.environ.get(ENV_DIR, "").strip()
    if explicit:
        return Path(explicit)
    workspace = os.environ.get("HEADROOM_WORKSPACE_DIR", "").strip()
    if workspace:
        return Path(workspace) / "usage_events"
    return Path.home() / ".headroom" / "usage_events"


# ---------------------------------------------------------------------------
# Cost. Reuses the exact function behind the per-project totals in /stats so a
# consumer summing event costs matches those totals.
# ---------------------------------------------------------------------------


def _estimate_costs(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    uncached_input_tokens: int,
) -> tuple[float, float]:
    """Return ``(input_cost_usd, output_cost_usd)``. Never raises."""
    input_cost = 0.0
    output_cost = 0.0
    try:
        from headroom.proxy import savings_tracker as st

        input_cost = float(
            st._estimate_input_cost_usd(
                model,
                input_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
                uncached_input_tokens=uncached_input_tokens,
            )
        )
        if output_tokens > 0:
            litellm = st._get_litellm_module()
            if litellm is not None:
                info = litellm.model_cost.get(st._resolve_litellm_model(model), {})
                per_token = info.get("output_cost_per_token")
                if per_token is not None:
                    output_cost = float(output_tokens) * float(per_token)
    except Exception:  # pricing must never break bookkeeping
        logger.debug("usage event cost lookup failed", exc_info=True)
    return _float(input_cost), _float(output_cost)


class UsageEventRecorder:
    """Collects usage events off the request path. See the module docstring."""

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        enabled: bool = False,
        key_sha256: str = "",
        retain_days: int = DEFAULT_RETAIN_DAYS,
        ring_size: int = DEFAULT_RING_SIZE,
        pending_max: int = DEFAULT_PENDING_MAX,
        flush_interval_s: float = DEFAULT_FLUSH_INTERVAL_S,
        start_worker: bool = True,
    ) -> None:
        self.enabled = bool(enabled)
        self.directory = Path(directory) if directory else default_events_dir()
        self._key_sha256 = (key_sha256 or "").strip().lower()
        self._retain_days = max(1, int(retain_days))
        self._pending_max = max(1, int(pending_max))
        self._flush_interval_s = max(0.01, float(flush_interval_s))
        self._pending: collections.deque[tuple[Any, ...]] = collections.deque()
        self._ring: collections.deque[dict[str, Any]] = collections.deque(maxlen=max(1, ring_size))
        self._lock = threading.Lock()
        self._seq = 0
        self._dropped = 0
        self._written = 0
        self._write_errors = 0
        self._last_disable_check = 0.0
        self._disabled_by_file = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_cleanup_day = ""
        if self.enabled:
            self._resume_sequence()
            if start_worker:
                self.start()

    # -- construction ------------------------------------------------------

    @classmethod
    def from_env(cls) -> UsageEventRecorder:
        enabled = os.environ.get(ENV_ENABLE, "").strip().lower() in _TRUTHY
        try:
            retain = int(os.environ.get(ENV_RETAIN_DAYS, "") or DEFAULT_RETAIN_DAYS)
        except ValueError:
            retain = DEFAULT_RETAIN_DAYS
        recorder = cls(
            enabled=enabled,
            key_sha256=os.environ.get(ENV_KEY_HASH, ""),
            retain_days=retain,
        )
        if enabled:
            logger.info(
                "usage events on (dir=%s, retain=%dd, read_key=%s)",
                recorder.directory,
                recorder._retain_days,
                "configured" if recorder._key_sha256 else "NOT configured (route returns 404)",
            )
        return recorder

    # -- request-path side -------------------------------------------------

    @property
    def active(self) -> bool:
        """True when recording is on and the ``disabled`` file is absent."""
        if not self.enabled:
            return False
        now = time.monotonic()
        if now - self._last_disable_check >= _DISABLE_CHECK_EVERY_S:
            self._last_disable_check = now
            try:
                self._disabled_by_file = (self.directory / DISABLE_FILE).exists()
            except OSError:
                self._disabled_by_file = False
        return not self._disabled_by_file

    def record(
        self,
        *,
        project: str | None,
        model: str | None,
        provider: str | None,
        status: int = 200,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        uncached_input_tokens: int = 0,
        tokens_saved: int = 0,
        latency_ms: float = 0.0,
    ) -> None:
        """Queue one event. Constant-time and never raises."""
        try:
            if not self.active:
                return
            if len(self._pending) >= self._pending_max:
                self._dropped += 1
                return
            self._pending.append(
                (
                    time.time(),
                    project,
                    model,
                    provider,
                    status,
                    input_tokens,
                    output_tokens,
                    cache_read_tokens,
                    cache_write_tokens,
                    uncached_input_tokens,
                    tokens_saved,
                    latency_ms,
                )
            )
        except Exception:  # pragma: no cover - defensive: never touch the request
            self._dropped += 1

    # -- worker ------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="usage-events-writer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        """Flush what is queued and stop the worker."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
        # flush() takes one batch at a time; keep going until the queue is
        # empty (or the time budget is spent) so a restart during a burst does
        # not lose what was queued.
        deadline = time.monotonic() + timeout
        while self._pending and time.monotonic() < deadline:
            if self.flush() == 0:
                break

    def _run(self) -> None:
        while not self._stop.wait(self._flush_interval_s):
            try:
                self.flush()
            except Exception:  # pragma: no cover - the worker must survive anything
                self._write_errors += 1
                logger.debug("usage events flush failed", exc_info=True)

    def flush(self) -> int:
        """Turn queued tuples into events, number them and append them to disk."""
        batch: list[tuple[Any, ...]] = []
        while self._pending and len(batch) < 5000:
            try:
                batch.append(self._pending.popleft())
            except IndexError:
                break
        if not batch:
            return 0

        events: list[dict[str, Any]] = []
        for (ts, project, model, provider, status, in_tok, out_tok, c_read, c_write,
             uncached, saved, latency) in batch:
            model_label = _label(model)
            in_tok, out_tok = _int(in_tok), _int(out_tok)
            c_read, c_write, uncached = _int(c_read), _int(c_write), _int(uncached)
            input_cost, output_cost = _estimate_costs(
                model_label, in_tok, out_tok, c_read, c_write, uncached
            )
            events.append(
                {
                    "ts": datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%S.%f"
                    )[:-3]
                    + "Z",
                    "project": _label(project),
                    "model": model_label,
                    "provider": _label(provider),
                    "status": _int(status),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cache_read_tokens": c_read,
                    "cache_write_tokens": c_write,
                    "uncached_input_tokens": uncached,
                    "tokens_saved": _int(saved),
                    "latency_ms": round(_float(latency), 1),
                    "input_cost_usd": round(input_cost, 8),
                    "output_cost_usd": round(output_cost, 8),
                }
            )

        with self._lock:
            for event in events:
                self._seq += 1
                event["seq"] = self._seq
                self._ring.append(event)
        self._append_to_file(events)
        return len(events)

    def _append_to_file(self, events: list[dict[str, Any]]) -> None:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        lines = "".join(
            json.dumps({k: e[k] for k in EVENT_FIELDS}, separators=(",", ":")) + "\n"
            for e in events
        )
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with open(self.directory / f"usage_events-{today}.jsonl", "a", encoding="utf-8") as fh:
                fh.write(lines)
            self._written += len(events)
        except OSError as exc:
            # The ring still serves these events; only durability is lost.
            self._write_errors += 1
            logger.warning("usage events could not be written: %s", exc)
            return
        if today != self._last_cleanup_day:
            self._last_cleanup_day = today
            self._cleanup_old_files()

    def _cleanup_old_files(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self._retain_days)).strftime(
            "%Y%m%d"
        )
        try:
            for path in self.directory.glob("usage_events-*.jsonl"):
                day = path.stem.rsplit("-", 1)[-1]
                if day.isdigit() and day < cutoff:
                    path.unlink(missing_ok=True)
        except OSError:
            logger.debug("usage events cleanup failed", exc_info=True)

    def _resume_sequence(self) -> None:
        """Continue numbering after a restart from the newest event on disk."""
        try:
            for path in sorted(self.directory.glob("usage_events-*.jsonl"), reverse=True):
                with open(path, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 8192))
                    tail = fh.read().decode("utf-8", errors="ignore").splitlines()
                for line in reversed(tail):
                    try:
                        self._seq = max(self._seq, int(json.loads(line)["seq"]))
                        return
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            logger.debug("usage events resume failed", exc_info=True)

    # -- read side ---------------------------------------------------------

    def key_is_valid(self, presented: str | None) -> bool:
        """Constant-time check of the presented read key against the stored hash."""
        if not self.enabled or not self._key_sha256:
            return False
        if not presented or len(presented) > _MAX_KEY_LENGTH:
            return False
        digest = hashlib.sha256(presented.encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, self._key_sha256)

    def events_after(self, after: int = 0, limit: int = 500) -> dict[str, Any]:
        """Events with ``seq > after``, oldest first.

        Served from memory when the cursor is inside the ring, otherwise read
        from the daily files. ``gap`` is True when events between the cursor and
        the oldest available one no longer exist (the consumer was away longer
        than the retention window).
        """
        after = max(0, int(after))
        limit = max(1, min(int(limit), 2000))
        with self._lock:
            last_seq = self._seq
            ring_oldest = self._ring[0]["seq"] if self._ring else None
            ring_events = list(self._ring) if ring_oldest is not None else []
        out: list[dict[str, Any]] = []
        gap = False
        if after < last_seq:
            if ring_oldest is not None and after >= ring_oldest - 1:
                out = [e for e in ring_events if e["seq"] > after][:limit]
            else:
                out, gap = self._read_files_after(after, limit)
        return {
            "events": [{k: e[k] for k in EVENT_FIELDS} for e in out],
            "last_seq": last_seq,
            "gap": gap,
            "dropped": self._dropped,
        }

    def _read_files_after(self, after: int, limit: int) -> tuple[list[dict[str, Any]], bool]:
        out: list[dict[str, Any]] = []
        first_seen: int | None = None
        try:
            for path in sorted(self.directory.glob("usage_events-*.jsonl")):
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            event = json.loads(line)
                            seq = int(event["seq"])
                        except (ValueError, KeyError, TypeError):
                            continue
                        if first_seen is None:
                            first_seen = seq
                        if seq > after:
                            out.append(event)
                            if len(out) >= limit:
                                return out, first_seen is not None and first_seen > after + 1
        except OSError:
            logger.debug("usage events read failed", exc_info=True)
        gap = first_seen is not None and first_seen > after + 1
        return out, gap

    def stats(self) -> dict[str, Any]:
        """Counters for health checks. Contains no event content."""
        return {
            "enabled": self.enabled,
            "active": self.active,
            "last_seq": self._seq,
            "pending": len(self._pending),
            "dropped": self._dropped,
            "written": self._written,
            "write_errors": self._write_errors,
        }
