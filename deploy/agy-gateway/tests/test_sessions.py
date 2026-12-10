"""Tests for sessions.py — human-like session blocks and sleep windows."""

from __future__ import annotations

import json
import logging
import random
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sessions import SessionConfig, SessionScheduler


class FakeClock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


_JKT = ZoneInfo("Asia/Jakarta")


def _wib(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, 0, tzinfo=_JKT).timestamp()


class TestSessionConfigFromEnv:
    def test_defaults(self):
        cfg = SessionConfig.from_env({})
        assert cfg.session_min_s == 2 * 3600.0
        assert cfg.session_max_s == 4 * 3600.0
        assert cfg.rest_min_s == 0.5 * 3600.0
        assert cfg.rest_max_s == 1.5 * 3600.0
        assert cfg.sleep_enabled is True
        assert cfg.sleep_min_s == 5 * 3600.0
        assert cfg.sleep_max_s == 7 * 3600.0
        assert cfg.sleep_start_earliest == "22:00"
        assert cfg.sleep_start_latest == "02:00"
        assert cfg.tz_name == "Asia/Jakarta"

    @pytest.mark.parametrize("val", ["0", "false", "no", "OFF"])
    def test_sleep_disabled_values(self, val: str):
        cfg = SessionConfig.from_env({"AGY_SLEEP_ENABLED": val})
        assert cfg.sleep_enabled is False

    def test_overrides(self):
        cfg = SessionConfig.from_env(
            {
                "AGY_SESSION_MIN_H": "1.5",
                "AGY_SESSION_MAX_H": "3",
                "AGY_REST_MIN_H": "0.25",
                "AGY_REST_MAX_H": "1",
                "AGY_SLEEP_ENABLED": "1",
                "AGY_SLEEP_MIN_H": "6",
                "AGY_SLEEP_MAX_H": "8",
                "AGY_SLEEP_START_EARLIEST": "23:00",
                "AGY_SLEEP_START_LATEST": "01:30",
                "AGY_TZ": "UTC",
            }
        )
        assert cfg.session_min_s == 1.5 * 3600.0
        assert cfg.session_max_s == 3 * 3600.0
        assert cfg.rest_min_s == 0.25 * 3600.0
        assert cfg.rest_max_s == 1 * 3600.0
        assert cfg.sleep_min_s == 6 * 3600.0
        assert cfg.sleep_max_s == 8 * 3600.0
        assert cfg.sleep_start_earliest == "23:00"
        assert cfg.sleep_start_latest == "01:30"
        assert cfg.tz_name == "UTC"


class TestSessionBlocks:
    def test_no_accounts(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 12, 0))
        sched = SessionScheduler(
            SessionConfig(), [], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )
        assert sched.current(lambda _: True) == (None, "no_accounts")

    def test_single_account_agy_codex_agy_cycle(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 10, 0))
        cfg = SessionConfig(sleep_enabled=False)
        sched = SessionScheduler(
            cfg, ["app1"], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )

        # First agy block in [2h, 4h]
        name, reason = sched.current(lambda _: True)
        assert (name, reason) == ("app1", "agy_block")
        st = sched.status()
        agy_dur = st["block"]["until_epoch"] - clk.now
        assert 2 * 3600.0 <= agy_dur <= 4 * 3600.0
        assert st["block"]["until"].endswith("+07:00")

        # Still same block before until
        clk.advance(agy_dur - 1.0)
        assert sched.current(lambda _: True) == ("app1", "agy_block")

        # Expire -> codex block in [0.5h, 1.5h]
        clk.advance(2.0)
        assert sched.current(lambda _: True) == (None, "codex_block")
        st = sched.status()
        codex_dur = st["block"]["until_epoch"] - clk.now
        assert 0.5 * 3600.0 <= codex_dur <= 1.5 * 3600.0
        assert st["accounts"]["app1"]["last_block_end_epoch"] is not None

        # Still codex before expiry
        clk.advance(codex_dur - 1.0)
        assert sched.current(lambda _: True) == (None, "codex_block")

        # Codex expires -> agy again
        clk.advance(2.0)
        assert sched.current(lambda _: True) == ("app1", "agy_block")

    def test_two_accounts_alternate_after_codex_rest(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 10, 0))
        cfg = SessionConfig(sleep_enabled=False)
        sched = SessionScheduler(
            cfg, ["app1", "app2"], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )

        first, reason = sched.current(lambda _: True)
        assert reason == "agy_block"
        assert first in ("app1", "app2")
        other = "app2" if first == "app1" else "app1"

        # Expire first agy block -> codex rest
        clk.now = sched.status()["block"]["until_epoch"] + 1.0
        assert sched.current(lambda _: True) == (None, "codex_block")

        # Expire codex rest -> second agy block goes to the other account
        clk.now = sched.status()["block"]["until_epoch"] + 1.0
        assert sched.current(lambda _: True) == (other, "agy_block")

        # Expire second agy block -> codex -> back to first
        clk.now = sched.status()["block"]["until_epoch"] + 1.0
        assert sched.current(lambda _: True) == (None, "codex_block")
        clk.now = sched.status()["block"]["until_epoch"] + 1.0
        assert sched.current(lambda _: True) == (first, "agy_block")

    def test_mid_block_unavailable_triggers_codex_without_immediate_switch(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 10, 0))
        cfg = SessionConfig(sleep_enabled=False)
        sched = SessionScheduler(
            cfg, ["app1", "app2"], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )

        first, reason = sched.current(lambda _: True)
        assert reason == "agy_block"
        other = "app2" if first == "app1" else "app1"

        # Active account becomes unavailable mid-block -> immediate codex_block, NOT switching to other yet
        clk.advance(600.0)
        avail = {first: False, other: True}
        assert sched.current(lambda a: avail[a]) == (None, "codex_block")
        assert sched.status()["block"]["kind"] == "codex"

        # Still in codex_block before rest expires
        clk.advance(300.0)
        assert sched.current(lambda a: avail[a]) == (None, "codex_block")

        # After codex rest expires, other account gets the agy block
        clk.now = sched.status()["block"]["until_epoch"] + 1.0
        assert sched.current(lambda a: avail[a]) == (other, "agy_block")

    def test_expired_agy_block_after_long_idle_skips_codex_rest(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 10, 0))
        cfg = SessionConfig(
            session_min_s=2 * 3600.0,
            session_max_s=2 * 3600.0,
            rest_min_s=0.5 * 3600.0,
            rest_max_s=1.5 * 3600.0,
            sleep_enabled=False,
        )
        sched = SessionScheduler(
            cfg, ["app1", "app2"], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )

        first, reason = sched.current(lambda _: True)
        assert reason == "agy_block"
        other = "app2" if first == "app1" else "app1"
        until = sched.status()["block"]["until_epoch"]

        # Idle past until + rest_max_s -> rest already happened -> skip codex and pick next account
        clk.now = until + cfg.rest_max_s
        assert sched.current(lambda _: True) == (other, "agy_block")
        assert sched.status()["accounts"][first]["last_block_end_epoch"] == pytest.approx(until)

        # If all unavailable after long idle, still returns all_unavailable (short recheck block)
        until2 = sched.status()["block"]["until_epoch"]
        clk.now = until2 + cfg.rest_max_s + 60.0
        assert sched.current(lambda _: False) == (None, "all_unavailable")
        assert sched.status()["accounts"][other]["last_block_end_epoch"] == pytest.approx(until2)


class TestSleepWindowsAndAvailability:
    def test_sleep_window_blocks_selection_cuts_block_and_spans_midnight(self, tmp_path: Path):
        # Fixed sleep window starting at 23:30 for 6h -> [23:30, 05:30 next day]
        clk = FakeClock(_wib(2026, 12, 10, 22, 0))
        cfg = SessionConfig(
            session_min_s=3 * 3600.0,
            session_max_s=4 * 3600.0,
            sleep_enabled=True,
            sleep_min_s=6 * 3600.0,
            sleep_max_s=6 * 3600.0,
            sleep_start_earliest="23:30",
            sleep_start_latest="23:30",
        )
        sched = SessionScheduler(
            cfg, ["app1"], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )

        # At 22:00, a 3-4h block would overshoot 23:30, so it is cut to end at 23:30
        name, reason = sched.current(lambda _: True)
        assert (name, reason) == ("app1", "agy_block")
        sleep_start = _wib(2026, 12, 10, 23, 30)
        sleep_end = _wib(2026, 12, 11, 5, 30)
        st = sched.status()
        assert st["block"]["until_epoch"] == pytest.approx(sleep_start)
        assert st["accounts"]["app1"]["sleeping"] is False
        assert st["accounts"]["app1"]["sleep_window"] == {
            "start": datetime.fromtimestamp(sleep_start, tz=_JKT).isoformat(),
            "end": datetime.fromtimestamp(sleep_end, tz=_JKT).isoformat(),
        }

        # At 23:30 -> sleeping -> current block ends and codex_block begins
        clk.now = sleep_start
        assert sched.current(lambda _: True) == (None, "codex_block")
        assert sched.status()["accounts"]["app1"]["sleeping"] is True

        # At 03:00 next day -> yesterday's 23:30 sleep window is STILL active -> all_unavailable
        # and status() reports the active (yesterday's) sleep_window
        clk.now = _wib(2026, 12, 11, 3, 0)
        st_night = sched.status()
        assert st_night["accounts"]["app1"]["sleeping"] is True
        assert st_night["accounts"]["app1"]["sleep_window"] == {
            "start": datetime.fromtimestamp(sleep_start, tz=_JKT).isoformat(),
            "end": datetime.fromtimestamp(sleep_end, tz=_JKT).isoformat(),
        }
        assert sched.current(lambda _: True) == (None, "all_unavailable")

        # At 05:31 next day -> awake again; status() switches to today's upcoming sleep_window
        clk.now = _wib(2026, 12, 11, 5, 31)
        st_morning = sched.status()
        assert st_morning["accounts"]["app1"]["sleeping"] is False
        assert st_morning["accounts"]["app1"]["sleep_window"] == {
            "start": datetime.fromtimestamp(_wib(2026, 12, 11, 23, 30), tz=_JKT).isoformat(),
            "end": datetime.fromtimestamp(_wib(2026, 12, 12, 5, 30), tz=_JKT).isoformat(),
        }
        assert sched.current(lambda _: True) == ("app1", "agy_block")

    def test_next_sleep_start_considers_tomorrow_after_midnight(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 23, 0))
        cfg = SessionConfig(
            session_min_s=3 * 3600.0,
            session_max_s=4 * 3600.0,
            sleep_enabled=True,
            sleep_min_s=6 * 3600.0,
            sleep_max_s=6 * 3600.0,
            sleep_start_earliest="00:30",
            sleep_start_latest="02:00",
        )
        sched = SessionScheduler(
            cfg, ["app1"], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )

        name, reason = sched.current(lambda _: True)
        assert (name, reason) == ("app1", "agy_block")
        until = sched.status()["block"]["until_epoch"]
        assert _wib(2026, 12, 11, 0, 30) <= until <= _wib(2026, 12, 11, 2, 0)

        # At `until`, that exact tomorrow sleep window starts and puts app1 to sleep
        clk.now = until
        assert sched.current(lambda _: True) == (None, "codex_block")
        assert sched.status()["accounts"]["app1"]["sleeping"] is True

    def test_status_sleep_window_none_when_disabled(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 12, 0))
        sched = SessionScheduler(
            SessionConfig(sleep_enabled=False),
            ["app1"],
            str(tmp_path / "s.json"),
            clock=clk,
            rng=random.Random(1),
        )
        st = sched.status()
        assert st["accounts"]["app1"]["sleeping"] is False
        assert st["accounts"]["app1"]["sleep_window"] is None

    def test_all_unavailable_short_codex_block_and_recheck(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 10, 12, 0))
        cfg = SessionConfig(sleep_enabled=False)
        sched = SessionScheduler(
            cfg, ["app1", "app2"], str(tmp_path / "s.json"), clock=clk, rng=random.Random(1)
        )

        assert sched.current(lambda _: False) == (None, "all_unavailable")
        until = sched.status()["block"]["until_epoch"]
        assert 600.0 <= (until - clk.now) <= 1800.0

        # Before short codex block ends, stays on codex_block even if account becomes available
        clk.advance(300.0)
        assert sched.current(lambda _: True) == (None, "codex_block")

        # Once short codex block ends, re-checks and picks available account
        clk.now = until + 1.0
        name, reason = sched.current(lambda _: True)
        assert reason == "agy_block"
        assert name in ("app1", "app2")

    def test_sleep_date_pruning_keeps_last_3_dates(self, tmp_path: Path):
        clk = FakeClock(_wib(2026, 12, 1, 12, 0))
        state_path = tmp_path / "s.json"
        sched = SessionScheduler(
            SessionConfig(), ["app1"], str(state_path), clock=clk, rng=random.Random(1)
        )
        for day in range(1, 7):
            clk.now = _wib(2026, 12, day, 12, 0)
            sched.status()

        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert sorted(saved["sleeps"]["app1"].keys()) == [
            "2026-12-04",
            "2026-12-05",
            "2026-12-06",
        ]


class TestPersistence:
    def test_state_survives_reload_and_corrupt_recovers(self, tmp_path: Path, caplog):
        clk = FakeClock(_wib(2026, 12, 10, 12, 0))
        state_path = tmp_path / "nested" / "sessions.json"
        cfg = SessionConfig(sleep_enabled=False)

        sched = SessionScheduler(
            cfg, ["app1", "app2"], str(state_path), clock=clk, rng=random.Random(1)
        )
        name, reason = sched.current(lambda _: True)
        assert reason == "agy_block"
        until = sched.status()["block"]["until_epoch"]

        # Reload into a new scheduler instance
        sched2 = SessionScheduler(
            cfg, ["app1", "app2"], str(state_path), clock=clk, rng=random.Random(99)
        )
        assert sched2.current(lambda _: True) == (name, "agy_block")
        assert sched2.status()["block"]["until_epoch"] == pytest.approx(until)

        # Corrupt file -> fresh state + warning
        state_path.write_text("{corrupt", encoding="utf-8")
        with caplog.at_level(logging.WARNING):
            sched3 = SessionScheduler(
                cfg, ["app1"], str(state_path), clock=clk, rng=random.Random(1)
            )
        assert any("Failed to load session state" in r.message for r in caplog.records)
        assert sched3.status()["block"] is None
        assert sched3.current(lambda _: True) == ("app1", "agy_block")
