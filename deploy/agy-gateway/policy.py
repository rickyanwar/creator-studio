"""Anti-ban pacing, quota gating, and persistent state for agy-gateway."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from quota import QuotaSnapshot

log = logging.getLogger(__name__)

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_VALID_OUTCOMES = frozenset({"ok", "quota", "rate_limit", "banned", "error", "timeout"})
_SNAPSHOT_MAX_AGE_S = 3 * 3600.0
_MAX_DAILY_DAYS = 14
_KEY_RE = re.compile(r"sk-[A-Za-z0-9._-]+")
_ERROR_COOLDOWNS_S = {
    1: 0.0,
    2: 120.0,
    3: 600.0,
}
_MAX_ERROR_COOLDOWN_S = 1800.0
_QUOTA_FALLBACK_COOLDOWN_S = 3600.0


@dataclass(frozen=True)
class PolicyConfig:
    """Configuration for agy-gateway anti-ban and quota policy."""

    enabled: bool = True
    max_concurrency: int = 1
    gap_min_s: float = 2.0
    gap_max_s: float = 12.0
    break_every_min: int = 60
    break_every_max: int = 150
    break_min_s: float = 300.0
    break_max_s: float = 1200.0
    five_hour_floor_pct: float = 10.0
    weekly_floor_pct: float = 10.0
    weekly_burst_pct: float = 10.0
    weekly_window_s: float = 604800.0
    quiet_start: str = ""
    quiet_end: str = ""
    tz_name: str = "Asia/Jakarta"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PolicyConfig:
        """Build a PolicyConfig from environment variables."""
        src = os.environ if env is None else env

        def _get(key: str, default: str) -> str:
            val = src.get(key)
            if val is None:
                return default
            stripped = val.strip()
            return default if stripped == "" else stripped

        raw_enabled = _get("AGY_ENABLED", "1").lower()
        return cls(
            enabled=raw_enabled not in _FALSE_VALUES,
            max_concurrency=int(_get("AGY_MAX_CONCURRENCY", "1")),
            gap_min_s=float(_get("AGY_GAP_MIN_S", "2")),
            gap_max_s=float(_get("AGY_GAP_MAX_S", "12")),
            break_every_min=int(_get("AGY_BREAK_EVERY_MIN", "60")),
            break_every_max=int(_get("AGY_BREAK_EVERY_MAX", "150")),
            break_min_s=float(_get("AGY_BREAK_MIN_S", "300")),
            break_max_s=float(_get("AGY_BREAK_MAX_S", "1200")),
            five_hour_floor_pct=float(_get("AGY_FIVE_HOUR_FLOOR_PCT", "10")),
            weekly_floor_pct=float(_get("AGY_WEEKLY_FLOOR_PCT", "10")),
            weekly_burst_pct=float(_get("AGY_WEEKLY_BURST_PCT", "10")),
            weekly_window_s=float(_get("AGY_WEEKLY_WINDOW_S", "604800")),
            quiet_start=_get("AGY_QUIET_START", ""),
            quiet_end=_get("AGY_QUIET_END", ""),
            tz_name=_get("AGY_TZ", "Asia/Jakarta"),
        )


def _parse_hhmm(value: str) -> dt_time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time: {value!r}")
    hour, minute = int(parts[0]), int(parts[1])
    return dt_time(hour=hour, minute=minute)


def _empty_day_counters() -> dict[str, int | float]:
    return {
        "ok": 0,
        "error": 0,
        "timeout": 0,
        "quota": 0,
        "banned": 0,
        "tokens": 0,
        "total_duration_s": 0.0,
    }


def _sanitize_error_text(text: str) -> str:
    cleaned = _KEY_RE.sub("<redacted>", text or "")
    return cleaned[:300]


def _snapshot_to_dict(snap: QuotaSnapshot | None) -> dict[str, float | None] | None:
    if snap is None:
        return None
    return {
        "five_hour_remaining_pct": snap.five_hour_remaining_pct,
        "five_hour_reset_epoch": snap.five_hour_reset_epoch,
        "weekly_remaining_pct": snap.weekly_remaining_pct,
        "weekly_reset_epoch": snap.weekly_reset_epoch,
        "fetched_at": snap.fetched_at,
    }


def _snapshot_from_dict(raw: Any) -> QuotaSnapshot | None:
    if not isinstance(raw, dict):
        return None
    try:
        five_pct = raw.get("five_hour_remaining_pct")
        five_reset = raw.get("five_hour_reset_epoch")
        week_pct = raw.get("weekly_remaining_pct")
        week_reset = raw.get("weekly_reset_epoch")
        fetched_at = raw.get("fetched_at")
        if fetched_at is None:
            return None
        return QuotaSnapshot(
            five_hour_remaining_pct=float(five_pct) if five_pct is not None else None,
            five_hour_reset_epoch=float(five_reset) if five_reset is not None else None,
            weekly_remaining_pct=float(week_pct) if week_pct is not None else None,
            weekly_reset_epoch=float(week_reset) if week_reset is not None else None,
            fetched_at=float(fetched_at),
        )
    except (TypeError, ValueError):
        return None


class Policy:
    """Thread-safe admission and anti-ban pacing controller with JSON persistence."""

    def __init__(
        self,
        cfg: PolicyConfig,
        state_path: str,
        *,
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self._cfg = cfg
        self._state_path = Path(state_path)
        self._clock = clock
        self._rng = rng if rng is not None else random.Random()
        self._lock = threading.Lock()
        self._tz = ZoneInfo(cfg.tz_name)
        self._quiet_window: tuple[dt_time, dt_time] | None = None
        if cfg.quiet_start and cfg.quiet_end:
            self._quiet_window = (_parse_hhmm(cfg.quiet_start), _parse_hhmm(cfg.quiet_end))

        self._in_flight = 0
        self._load_or_init()

    def _draw_break_after(self) -> int:
        return self._rng.randint(self._cfg.break_every_min, self._cfg.break_every_max)

    def _reset_state_locked(self) -> None:
        self._banned = False
        self._banned_at: float | None = None
        self._banned_reason = ""
        self._cooldown_until = 0.0
        self._quota_cooldown_until = 0.0
        self._break_until = 0.0
        self._next_allowed_at = 0.0
        self._consecutive_errors = 0
        self._calls_since_break = 0
        self._break_after = self._draw_break_after()
        self._last_quota: QuotaSnapshot | None = None
        self._daily: dict[str, dict[str, int | float]] = {}

    def _load_or_init(self) -> None:
        if not self._state_path.exists():
            log.warning("Policy state file missing (%s); starting fresh", self._state_path)
            self._reset_state_locked()
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("State root must be a JSON object")

            self._banned = bool(raw.get("banned", False))
            banned_at = raw.get("banned_at")
            self._banned_at = float(banned_at) if banned_at is not None else None
            self._banned_reason = str(raw.get("banned_reason", ""))
            self._cooldown_until = float(raw.get("cooldown_until", 0.0))
            raw_quota_cooldown = raw.get("quota_cooldown_until")
            self._quota_cooldown_until = (
                float(raw_quota_cooldown) if raw_quota_cooldown is not None else 0.0
            )
            self._break_until = float(raw.get("break_until", 0.0))
            self._next_allowed_at = float(raw.get("next_allowed_at", 0.0))
            self._consecutive_errors = int(raw.get("consecutive_errors", 0))
            self._calls_since_break = int(raw.get("calls_since_break", 0))

            break_after = raw.get("break_after")
            if isinstance(break_after, int) and not isinstance(break_after, bool) and break_after > 0:
                self._break_after = break_after
            else:
                self._break_after = self._draw_break_after()

            self._last_quota = _snapshot_from_dict(raw.get("last_quota"))

            daily_raw = raw.get("daily", {})
            if not isinstance(daily_raw, dict):
                raise ValueError("daily must be an object")
            daily: dict[str, dict[str, int | float]] = {}
            for day_key, counts in daily_raw.items():
                if not isinstance(day_key, str) or not isinstance(counts, dict):
                    continue
                entry = _empty_day_counters()
                for k in ("ok", "error", "timeout", "quota", "banned", "tokens"):
                    entry[k] = int(counts.get(k, 0))
                entry["total_duration_s"] = float(counts.get("total_duration_s", 0.0))
                daily[day_key] = entry
            self._daily = daily
            self._prune_daily_locked()
        except Exception as exc:
            log.warning("Failed to load policy state (%s): %s; starting fresh", self._state_path, exc)
            self._reset_state_locked()

    def _prune_daily_locked(self) -> None:
        if len(self._daily) > _MAX_DAILY_DAYS:
            for old_key in sorted(self._daily.keys())[:-_MAX_DAILY_DAYS]:
                del self._daily[old_key]

    def _save_locked(self) -> None:
        payload = {
            "banned": self._banned,
            "banned_at": self._banned_at,
            "banned_reason": self._banned_reason,
            "cooldown_until": self._cooldown_until,
            "quota_cooldown_until": self._quota_cooldown_until,
            "break_until": self._break_until,
            "next_allowed_at": self._next_allowed_at,
            "consecutive_errors": self._consecutive_errors,
            "calls_since_break": self._calls_since_break,
            "break_after": self._break_after,
            "last_quota": _snapshot_to_dict(self._last_quota),
            "daily": self._daily,
        }
        parent = self._state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=f".{self._state_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(payload, tmp, indent=2, sort_keys=True)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self._state_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _in_quiet_window(self, now: float) -> bool:
        if self._quiet_window is None:
            return False
        start_t, end_t = self._quiet_window
        cur_t = datetime.fromtimestamp(now, tz=self._tz).time()
        if start_t < end_t:
            return start_t <= cur_t < end_t
        if start_t > end_t:
            return cur_t >= start_t or cur_t < end_t
        return False

    def _check_acquire_locked(
        self, now: float, *, include_pacing: bool = True
    ) -> tuple[bool, str]:
        cfg = self._cfg
        if not cfg.enabled:
            return False, "disabled"
        if self._banned:
            return False, "banned"
        if now < self._cooldown_until:
            return False, "cooldown"
        if self._in_quiet_window(now):
            return False, "quiet"
        if include_pacing:
            if now < self._break_until:
                return False, "break"
            if now < self._next_allowed_at:
                return False, "gap"

        snap = self._last_quota
        if snap is not None and (now - snap.fetched_at) <= _SNAPSHOT_MAX_AGE_S:
            five_hour_active = (
                snap.five_hour_reset_epoch is None or now < snap.five_hour_reset_epoch
            )
            if (
                five_hour_active
                and snap.five_hour_remaining_pct is not None
                and snap.five_hour_remaining_pct < cfg.five_hour_floor_pct
            ):
                return False, "five_hour_floor"

            if (
                snap.weekly_remaining_pct is not None
                and snap.weekly_reset_epoch is not None
                and now < snap.weekly_reset_epoch
            ):
                if cfg.weekly_window_s > 0:
                    raw_elapsed = 1.0 - (snap.weekly_reset_epoch - now) / cfg.weekly_window_s
                    frac_elapsed = max(0.0, min(1.0, raw_elapsed))
                else:
                    frac_elapsed = 1.0
                allowed_used = (
                    frac_elapsed * (100.0 - cfg.weekly_floor_pct)
                    + cfg.weekly_burst_pct
                )
                used = 100.0 - snap.weekly_remaining_pct
                if used > allowed_used or snap.weekly_remaining_pct < cfg.weekly_floor_pct:
                    return False, "weekly_pace"

        if include_pacing and self._in_flight >= cfg.max_concurrency:
            return False, "busy"

        return True, "ok"

    def _is_quota_exhausted_locked(self, now: float) -> bool:
        if now < self._quota_cooldown_until:
            return True

        snap = self._last_quota
        if snap is None or (now - snap.fetched_at) > _SNAPSHOT_MAX_AGE_S:
            return False

        five_hour_active = (
            snap.five_hour_reset_epoch is None or now < snap.five_hour_reset_epoch
        )
        if (
            five_hour_active
            and snap.five_hour_remaining_pct is not None
            and snap.five_hour_remaining_pct <= 0.0
        ):
            return True

        weekly_active = (
            snap.weekly_reset_epoch is not None and now < snap.weekly_reset_epoch
        )
        if (
            weekly_active
            and snap.weekly_remaining_pct is not None
            and snap.weekly_remaining_pct <= 0.0
        ):
            return True

        return False

    def is_quota_exhausted(self) -> bool:
        """Return True when this account has confirmed quota exhaustion."""
        with self._lock:
            now = float(self._clock())
            return self._is_quota_exhausted_locked(now)

    def availability(self) -> tuple[bool, str]:
        """Check coarse account availability without acquiring (ignores gap, break, busy)."""
        with self._lock:
            now = float(self._clock())
            return self._check_acquire_locked(now, include_pacing=False)

    def try_acquire(self) -> tuple[bool, str]:
        """Non-blocking slot acquisition; returns (True, 'ok') or (False, reason)."""
        with self._lock:
            now = float(self._clock())
            ok, reason = self._check_acquire_locked(now)
            if ok:
                self._in_flight += 1
            return ok, reason

    def release(
        self,
        outcome: str,
        *,
        tokens: int = 0,
        duration_s: float = 0.0,
        error_text: str = "",
    ) -> None:
        """Release an acquired slot, update pacing/cooldowns/counters, and persist."""
        if outcome not in _VALID_OUTCOMES:
            log.warning("Unknown release outcome %r; treating as 'error'", outcome)
            outcome = "error"

        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)
            now = float(self._clock())
            cfg = self._cfg

            self._next_allowed_at = now + self._rng.uniform(cfg.gap_min_s, cfg.gap_max_s)

            if outcome == "ok":
                self._consecutive_errors = 0
                self._calls_since_break += 1
                if self._calls_since_break >= self._break_after:
                    self._break_until = now + self._rng.uniform(cfg.break_min_s, cfg.break_max_s)
                    self._calls_since_break = 0
                    self._break_after = self._draw_break_after()
            elif outcome in ("error", "timeout"):
                self._consecutive_errors += 1
                cooldown_s = _ERROR_COOLDOWNS_S.get(
                    self._consecutive_errors, _MAX_ERROR_COOLDOWN_S
                )
                if cooldown_s > 0.0:
                    self._cooldown_until = max(self._cooldown_until, now + cooldown_s)
            elif outcome in ("quota", "rate_limit"):
                snap = self._last_quota
                if (
                    snap is not None
                    and snap.five_hour_reset_epoch is not None
                    and snap.five_hour_reset_epoch > now
                ):
                    quota_until = snap.five_hour_reset_epoch
                else:
                    quota_until = now + _QUOTA_FALLBACK_COOLDOWN_S
                self._cooldown_until = max(self._cooldown_until, quota_until)
                if outcome == "quota":
                    self._quota_cooldown_until = max(self._quota_cooldown_until, quota_until)
            elif outcome == "banned":
                self._banned = True
                self._banned_at = now
                self._banned_reason = _sanitize_error_text(error_text)

            day_key = datetime.fromtimestamp(now, tz=self._tz).date().isoformat()
            entry = self._daily.setdefault(day_key, _empty_day_counters())
            daily_key = "quota" if outcome == "rate_limit" else outcome
            entry[daily_key] = int(entry[daily_key]) + 1
            entry["tokens"] = int(entry["tokens"]) + int(tokens)
            entry["total_duration_s"] = float(entry["total_duration_s"]) + float(duration_s)
            self._prune_daily_locked()
            self._save_locked()

    def update_quota(self, snap: QuotaSnapshot) -> None:
        """Store the latest QuotaSnapshot and persist state."""
        with self._lock:
            self._last_quota = snap
            self._save_locked()

    def status(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of current policy state (no secrets)."""
        with self._lock:
            now = float(self._clock())
            _, would = self._check_acquire_locked(now)
            day_key = datetime.fromtimestamp(now, tz=self._tz).date().isoformat()
            today = dict(self._daily.get(day_key, _empty_day_counters()))
            return {
                "enabled": self._cfg.enabled,
                "banned": self._banned,
                "banned_at": self._banned_at,
                "banned_reason": self._banned_reason,
                "cooldown_until": self._cooldown_until,
                "break_until": self._break_until,
                "next_allowed_at": self._next_allowed_at,
                "in_flight": self._in_flight,
                "consecutive_errors": self._consecutive_errors,
                "calls_since_break": self._calls_since_break,
                "break_after": self._break_after,
                "quota": _snapshot_to_dict(self._last_quota),
                "today_date": day_key,
                "today": today,
                "would_refuse": would,
            }
