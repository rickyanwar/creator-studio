"""Human-like session block scheduler for multi-account agy-gateway."""

from __future__ import annotations

import json
import logging
import os
import random
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_MAX_SLEEP_DATES = 3
_ALL_UNAVAILABLE_MIN_S = 600.0
_ALL_UNAVAILABLE_MAX_S = 1800.0


@dataclass(frozen=True)
class SessionConfig:
    """Configuration for human-like agy/codex session blocks and sleep windows."""

    session_min_s: float = 2.0 * 3600.0
    session_max_s: float = 4.0 * 3600.0
    rest_min_s: float = 0.5 * 3600.0
    rest_max_s: float = 1.5 * 3600.0
    sleep_enabled: bool = True
    sleep_min_s: float = 5.0 * 3600.0
    sleep_max_s: float = 7.0 * 3600.0
    sleep_start_earliest: str = "22:00"
    sleep_start_latest: str = "02:00"
    tz_name: str = "Asia/Jakarta"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> SessionConfig:
        """Build a SessionConfig from environment variables (hours converted to seconds)."""
        src = os.environ if env is None else env

        def _get(key: str, default: str) -> str:
            val = src.get(key)
            if val is None:
                return default
            stripped = val.strip()
            return default if stripped == "" else stripped

        raw_sleep = _get("AGY_SLEEP_ENABLED", "1").lower()
        return cls(
            session_min_s=float(_get("AGY_SESSION_MIN_H", "2")) * 3600.0,
            session_max_s=float(_get("AGY_SESSION_MAX_H", "4")) * 3600.0,
            rest_min_s=float(_get("AGY_REST_MIN_H", "0.5")) * 3600.0,
            rest_max_s=float(_get("AGY_REST_MAX_H", "1.5")) * 3600.0,
            sleep_enabled=raw_sleep not in _FALSE_VALUES,
            sleep_min_s=float(_get("AGY_SLEEP_MIN_H", "5")) * 3600.0,
            sleep_max_s=float(_get("AGY_SLEEP_MAX_H", "7")) * 3600.0,
            sleep_start_earliest=_get("AGY_SLEEP_START_EARLIEST", "22:00"),
            sleep_start_latest=_get("AGY_SLEEP_START_LATEST", "02:00"),
            tz_name=_get("AGY_TZ", "Asia/Jakarta"),
        )


def _parse_hhmm(value: str) -> dt_time:
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time: {value!r}")
    return dt_time(hour=int(parts[0]), minute=int(parts[1]))


def _iso_or_none(ts: float | None, tz: ZoneInfo) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=tz).isoformat()


class SessionScheduler:
    """Block-based account scheduler alternating agy sessions with codex rests."""

    def __init__(
        self,
        cfg: SessionConfig,
        accounts: list[str],
        state_path: str,
        *,
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self._cfg = cfg
        self._accounts = list(accounts)
        self._state_path = Path(state_path)
        self._clock = clock
        self._rng = rng if rng is not None else random.Random()
        self._lock = threading.Lock()
        self._tz = ZoneInfo(cfg.tz_name)
        self._sleep_earliest_t = _parse_hhmm(cfg.sleep_start_earliest)
        self._sleep_latest_t = _parse_hhmm(cfg.sleep_start_latest)

        self._block: dict[str, Any] | None = None
        self._last_block_end: dict[str, float] = {}
        self._sleeps: dict[str, dict[str, dict[str, float]]] = {}
        self._load_or_init()

    def _reset_state_locked(self) -> None:
        self._block = None
        self._last_block_end = {}
        self._sleeps = {}

    def _load_or_init(self) -> None:
        if not self._state_path.exists():
            log.warning("Session state file missing (%s); starting fresh", self._state_path)
            self._reset_state_locked()
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("Session state root must be a JSON object")

            block_raw = raw.get("block")
            if block_raw is None:
                self._block = None
            elif isinstance(block_raw, dict):
                kind = block_raw.get("kind")
                if kind not in ("agy", "codex"):
                    raise ValueError(f"Invalid block kind: {kind!r}")
                acct = block_raw.get("account")
                if acct is not None and not isinstance(acct, str):
                    raise ValueError("block.account must be str or null")
                until = float(block_raw["until"])
                self._block = {"kind": kind, "account": acct, "until": until}
            else:
                raise ValueError("block must be object or null")

            lbe_raw = raw.get("last_block_end", {})
            if not isinstance(lbe_raw, dict):
                raise ValueError("last_block_end must be an object")
            self._last_block_end = {
                str(k): float(v) for k, v in lbe_raw.items()
            }

            sleeps_raw = raw.get("sleeps", {})
            if not isinstance(sleeps_raw, dict):
                raise ValueError("sleeps must be an object")
            sleeps: dict[str, dict[str, dict[str, float]]] = {}
            for acct, dates_raw in sleeps_raw.items():
                if not isinstance(acct, str) or not isinstance(dates_raw, dict):
                    raise ValueError("Invalid sleeps entry")
                acct_dates: dict[str, dict[str, float]] = {}
                for day_key, win in dates_raw.items():
                    if not isinstance(day_key, str) or not isinstance(win, dict):
                        raise ValueError("Invalid sleep window entry")
                    acct_dates[day_key] = {
                        "start": float(win["start"]),
                        "end": float(win["end"]),
                    }
                sleeps[acct] = acct_dates
            self._sleeps = sleeps
            self._prune_sleeps_locked()
        except Exception as exc:
            log.warning("Failed to load session state (%s): %s; starting fresh", self._state_path, exc)
            self._reset_state_locked()

    def _prune_sleeps_locked(self) -> None:
        for acct_dates in self._sleeps.values():
            if len(acct_dates) > _MAX_SLEEP_DATES:
                for old_key in sorted(acct_dates.keys())[:-_MAX_SLEEP_DATES]:
                    del acct_dates[old_key]

    def _save_locked(self) -> None:
        payload = {
            "block": self._block,
            "last_block_end": self._last_block_end,
            "sleeps": self._sleeps,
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

    def _draw_sleep_window_locked(self, day: date) -> dict[str, float]:
        earliest_dt = datetime.combine(day, self._sleep_earliest_t, tzinfo=self._tz)
        latest_day = day + timedelta(days=1) if self._sleep_latest_t < self._sleep_earliest_t else day
        latest_dt = datetime.combine(latest_day, self._sleep_latest_t, tzinfo=self._tz)

        start = self._rng.uniform(earliest_dt.timestamp(), latest_dt.timestamp())
        dur = self._rng.uniform(self._cfg.sleep_min_s, self._cfg.sleep_max_s)
        return {"start": start, "end": start + dur}

    def _ensure_today_sleeps_locked(self, now: float) -> bool:
        if not self._cfg.sleep_enabled:
            return False
        today = datetime.fromtimestamp(now, tz=self._tz).date()
        today_key = today.isoformat()
        changed = False
        for acct in self._accounts:
            acct_dates = self._sleeps.setdefault(acct, {})
            if today_key not in acct_dates:
                acct_dates[today_key] = self._draw_sleep_window_locked(today)
                changed = True
        if changed:
            self._prune_sleeps_locked()
        return changed

    def _is_sleeping_locked(self, acct: str, now: float) -> bool:
        if not self._cfg.sleep_enabled:
            return False
        today = datetime.fromtimestamp(now, tz=self._tz).date()
        yesterday = today - timedelta(days=1)
        acct_dates = self._sleeps.get(acct, {})
        for day_key in (today.isoformat(), yesterday.isoformat()):
            win = acct_dates.get(day_key)
            if win is not None and win["start"] <= now < win["end"]:
                return True
        return False

    def _next_sleep_start_locked(self, acct: str, now: float) -> float | None:
        if not self._cfg.sleep_enabled:
            return None
        today = datetime.fromtimestamp(now, tz=self._tz).date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        acct_dates = self._sleeps.setdefault(acct, {})
        tomorrow_key = tomorrow.isoformat()
        if tomorrow_key not in acct_dates:
            acct_dates[tomorrow_key] = self._draw_sleep_window_locked(tomorrow)
            self._prune_sleeps_locked()
        future_starts: list[float] = []
        for day_key in (yesterday.isoformat(), today.isoformat(), tomorrow_key):
            win = acct_dates.get(day_key)
            if win is not None and win["start"] > now:
                future_starts.append(win["start"])
        return min(future_starts) if future_starts else None

    def _sleep_window_for_status_locked(self, acct: str, now: float) -> dict[str, float] | None:
        if not self._cfg.sleep_enabled:
            return None
        today = datetime.fromtimestamp(now, tz=self._tz).date()
        yesterday = today - timedelta(days=1)
        acct_dates = self._sleeps.get(acct, {})
        for day_key in (yesterday.isoformat(), today.isoformat()):
            win = acct_dates.get(day_key)
            if win is not None and win["start"] <= now < win["end"]:
                return win
        return acct_dates.get(today.isoformat())

    def _pick_oldest_candidate_locked(self, candidates: list[str]) -> str:
        never_used = [a for a in candidates if a not in self._last_block_end]
        if never_used:
            tied = never_used
        else:
            min_end = min(self._last_block_end[a] for a in candidates)
            tied = [a for a in candidates if self._last_block_end[a] == min_end]
        return tied[0] if len(tied) == 1 else self._rng.choice(tied)

    def current(self, available: Callable[[str], bool]) -> tuple[str | None, str]:
        """Return the active (account_name, reason) or transition blocks as needed."""
        with self._lock:
            if not self._accounts:
                return None, "no_accounts"

            now = float(self._clock())
            dirty = self._ensure_today_sleeps_locked(now)
            blk = self._block

            if blk is not None and blk["kind"] == "agy":
                acct = blk["account"]
                until = float(blk["until"])
                if (
                    acct in self._accounts
                    and now < until
                    and not self._is_sleeping_locked(acct, now)
                    and available(acct)
                ):
                    if dirty:
                        self._save_locked()
                    return acct, "agy_block"

                # Interrupted mid-block or expired: record end and enter codex rest
                # (unless natural expiry already sat idle past rest_max_s).
                if isinstance(acct, str):
                    self._last_block_end[acct] = min(now, until)
                if now < until or now < until + self._cfg.rest_max_s:
                    rest_dur = self._rng.uniform(self._cfg.rest_min_s, self._cfg.rest_max_s)
                    self._block = {"kind": "codex", "account": None, "until": now + rest_dur}
                    self._save_locked()
                    return None, "codex_block"

            if blk is not None and blk["kind"] == "codex" and now < float(blk["until"]):
                if dirty:
                    self._save_locked()
                return None, "codex_block"

            # Codex block expired or no block yet: select an available, awake candidate
            candidates = [
                a
                for a in self._accounts
                if not self._is_sleeping_locked(a, now) and available(a)
            ]
            if not candidates:
                dur = self._rng.uniform(_ALL_UNAVAILABLE_MIN_S, _ALL_UNAVAILABLE_MAX_S)
                self._block = {"kind": "codex", "account": None, "until": now + dur}
                self._save_locked()
                return None, "all_unavailable"

            chosen = self._pick_oldest_candidate_locked(candidates)
            dur = self._rng.uniform(self._cfg.session_min_s, self._cfg.session_max_s)
            until = now + dur
            next_sleep = self._next_sleep_start_locked(chosen, now)
            if next_sleep is not None and next_sleep < until:
                until = next_sleep

            self._block = {"kind": "agy", "account": chosen, "until": until}
            self._save_locked()
            return chosen, "agy_block"

    def status(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of the current block and per-account sleep/history."""
        with self._lock:
            now = float(self._clock())
            if self._accounts and self._ensure_today_sleeps_locked(now):
                self._save_locked()

            block_info: dict[str, Any] | None = None
            if self._block is not None:
                block_info = {
                    "kind": self._block["kind"],
                    "account": self._block["account"],
                    "until": _iso_or_none(float(self._block["until"]), self._tz),
                    "until_epoch": float(self._block["until"]),
                }

            accounts_info: dict[str, dict[str, Any]] = {}
            for acct in self._accounts:
                last_end = self._last_block_end.get(acct)
                sleep_win = self._sleep_window_for_status_locked(acct, now)
                accounts_info[acct] = {
                    "last_block_end": _iso_or_none(last_end, self._tz),
                    "last_block_end_epoch": last_end,
                    "sleep_window": (
                        {
                            "start": _iso_or_none(sleep_win["start"], self._tz),
                            "end": _iso_or_none(sleep_win["end"], self._tz),
                        }
                        if sleep_win is not None
                        else None
                    ),
                    "sleeping": self._is_sleeping_locked(acct, now),
                }

            return {
                "block": block_info,
                "accounts": accounts_info,
            }
