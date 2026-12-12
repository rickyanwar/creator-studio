"""Tests for policy.py — anti-ban pacing, quota gating, and persistence."""

from __future__ import annotations

import json
import logging
import random
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from policy import Policy, PolicyConfig
from quota import QuotaSnapshot


class FakeClock:
    def __init__(self, start: float = 1_796_880_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _make_policy(
    tmp_path: Path,
    *,
    clock: FakeClock | None = None,
    seed: int = 1,
    **cfg_overrides,
) -> tuple[Policy, FakeClock, Path]:
    clk = clock or FakeClock()
    state_path = tmp_path / "state.json"
    cfg = PolicyConfig(**cfg_overrides)
    pol = Policy(cfg, str(state_path), clock=clk, rng=random.Random(seed))
    return pol, clk, state_path


class TestPolicyConfigFromEnv:
    def test_defaults(self):
        cfg = PolicyConfig.from_env({})
        assert cfg.enabled is True
        assert cfg.max_concurrency == 1
        assert cfg.gap_min_s == 2.0
        assert cfg.gap_max_s == 12.0
        assert cfg.break_every_min == 60
        assert cfg.break_every_max == 150
        assert cfg.break_min_s == 300.0
        assert cfg.break_max_s == 1200.0
        assert cfg.five_hour_floor_pct == 10.0
        assert cfg.weekly_floor_pct == 10.0
        assert cfg.weekly_burst_pct == 10.0
        assert cfg.weekly_window_s == 604800.0
        assert cfg.quiet_start == ""
        assert cfg.quiet_end == ""
        assert cfg.tz_name == "Asia/Jakarta"

    @pytest.mark.parametrize("val", ["0", "false", "FALSE", "no", "Off", " off "])
    def test_enabled_false_values(self, val: str):
        cfg = PolicyConfig.from_env({"AGY_ENABLED": val})
        assert cfg.enabled is False

    def test_custom_values(self):
        cfg = PolicyConfig.from_env(
            {
                "AGY_ENABLED": "true",
                "AGY_MAX_CONCURRENCY": "2",
                "AGY_GAP_MIN_S": "5",
                "AGY_GAP_MAX_S": "15",
                "AGY_BREAK_EVERY_MIN": "10",
                "AGY_BREAK_EVERY_MAX": "20",
                "AGY_BREAK_MIN_S": "60",
                "AGY_BREAK_MAX_S": "120",
                "AGY_FIVE_HOUR_FLOOR_PCT": "15",
                "AGY_WEEKLY_FLOOR_PCT": "12",
                "AGY_WEEKLY_BURST_PCT": "8",
                "AGY_WEEKLY_WINDOW_S": "86400",
                "AGY_QUIET_START": "23:00",
                "AGY_QUIET_END": "06:00",
                "AGY_TZ": "UTC",
            }
        )
        assert cfg.enabled is True
        assert cfg.max_concurrency == 2
        assert cfg.gap_min_s == 5.0
        assert cfg.gap_max_s == 15.0
        assert cfg.break_every_min == 10
        assert cfg.break_every_max == 20
        assert cfg.break_min_s == 60.0
        assert cfg.break_max_s == 120.0
        assert cfg.five_hour_floor_pct == 15.0
        assert cfg.weekly_floor_pct == 12.0
        assert cfg.weekly_burst_pct == 8.0
        assert cfg.weekly_window_s == 86400.0
        assert cfg.quiet_start == "23:00"
        assert cfg.quiet_end == "06:00"
        assert cfg.tz_name == "UTC"


class TestRefusalOrder:
    def test_priority_order_all_conditions(self, tmp_path: Path):
        jkt = ZoneInfo("Asia/Jakarta")
        # 02:00 local time inside 23:00-06:00 quiet window
        clk = FakeClock(datetime(2026, 12, 10, 2, 0, 0, tzinfo=jkt).timestamp())
        state_path = tmp_path / "state.json"

        # Pre-seed a state file with banned=True, cooldown, break, gap, and bad quota
        state_path.write_text(
            json.dumps(
                {
                    "banned": True,
                    "banned_at": clk.now - 10,
                    "banned_reason": "403",
                    "cooldown_until": clk.now + 500,
                    "break_until": clk.now + 400,
                    "next_allowed_at": clk.now + 300,
                    "last_quota": {
                        "five_hour_remaining_pct": 5.0,
                        "five_hour_reset_epoch": clk.now + 3600,
                        "weekly_remaining_pct": 1.0,
                        "weekly_reset_epoch": clk.now + 600000,
                        "fetched_at": clk.now,
                    },
                }
            ),
            encoding="utf-8",
        )

        # 1. disabled beats everything
        cfg_disabled = PolicyConfig(enabled=False, quiet_start="23:00", quiet_end="06:00")
        p = Policy(cfg_disabled, str(state_path), clock=clk, rng=random.Random(1))
        assert p.try_acquire() == (False, "disabled")
        assert p.status()["would_refuse"] == "disabled"

        # 2. banned beats cooldown/quiet/break/gap/quota
        cfg = PolicyConfig(enabled=True, quiet_start="23:00", quiet_end="06:00")
        p = Policy(cfg, str(state_path), clock=clk, rng=random.Random(1))
        assert p.try_acquire() == (False, "banned")

        # Clear banned -> 3. cooldown
        data = json.loads(state_path.read_text(encoding="utf-8"))
        data["banned"] = False
        state_path.write_text(json.dumps(data), encoding="utf-8")
        p = Policy(cfg, str(state_path), clock=clk, rng=random.Random(1))
        assert p.try_acquire() == (False, "cooldown")

        # Pass cooldown -> 4. quiet
        clk.advance(501)
        # Keep break/gap/quota still active in future relative to new clk.now:
        data["break_until"] = clk.now + 400
        data["next_allowed_at"] = clk.now + 300
        data["last_quota"]["fetched_at"] = clk.now
        data["last_quota"]["weekly_reset_epoch"] = clk.now + 600000
        state_path.write_text(json.dumps(data), encoding="utf-8")
        p = Policy(cfg, str(state_path), clock=clk, rng=random.Random(1))
        assert p.try_acquire() == (False, "quiet")

        # Move to 10:00 (outside quiet) -> 5. break
        clk.now = datetime(2026, 12, 10, 10, 0, 0, tzinfo=jkt).timestamp()
        data["break_until"] = clk.now + 400
        data["next_allowed_at"] = clk.now + 600
        data["last_quota"]["fetched_at"] = clk.now
        data["last_quota"]["five_hour_reset_epoch"] = clk.now + 3600
        data["last_quota"]["weekly_reset_epoch"] = clk.now + 600000
        state_path.write_text(json.dumps(data), encoding="utf-8")
        p = Policy(cfg, str(state_path), clock=clk, rng=random.Random(1))
        assert p.try_acquire() == (False, "break")

        # Pass break -> 6. gap
        clk.advance(401)
        assert p.try_acquire() == (False, "gap")

        # Pass gap -> 7. five_hour_floor
        clk.advance(200)
        assert p.try_acquire() == (False, "five_hour_floor")

        # Raise five_hour above floor -> 8. weekly_pace
        data["last_quota"]["five_hour_remaining_pct"] = 50.0
        state_path.write_text(json.dumps(data), encoding="utf-8")
        p = Policy(cfg, str(state_path), clock=clk, rng=random.Random(1))
        assert p.try_acquire() == (False, "weekly_pace")

        # Raise weekly remaining -> 9. ok, then second acquire -> busy
        data["last_quota"]["weekly_remaining_pct"] = 99.0
        state_path.write_text(json.dumps(data), encoding="utf-8")
        p = Policy(cfg, str(state_path), clock=clk, rng=random.Random(1))
        assert p.try_acquire() == (True, "ok")
        assert p.try_acquire() == (False, "busy")
        assert p.status()["would_refuse"] == "busy"


class TestPacingAndBreaks:
    def test_gap_after_release(self, tmp_path: Path):
        pol, clk, _ = _make_policy(tmp_path, gap_min_s=4.0, gap_max_s=10.0)
        assert pol.try_acquire() == (True, "ok")
        pol.release("ok", tokens=100, duration_s=1.5)

        st = pol.status()
        gap = st["next_allowed_at"] - clk.now
        assert 4.0 <= gap <= 10.0
        assert pol.try_acquire() == (False, "gap")

        clk.advance(gap - 0.01)
        assert pol.try_acquire() == (False, "gap")
        clk.advance(0.02)
        assert pol.try_acquire() == (True, "ok")

    def test_break_after_n_ok_calls(self, tmp_path: Path):
        pol, clk, _ = _make_policy(
            tmp_path,
            gap_min_s=1.0,
            gap_max_s=1.0,
            break_every_min=3,
            break_every_max=5,
            break_min_s=300.0,
            break_max_s=600.0,
        )
        initial_break_after = pol.status()["break_after"]
        assert 3 <= initial_break_after <= 5

        for i in range(initial_break_after):
            assert pol.try_acquire() == (True, "ok")
            pol.release("ok")
            if i < initial_break_after - 1:
                assert pol.status()["break_until"] == 0.0
                clk.advance(2.0)

        st = pol.status()
        assert st["calls_since_break"] == 0
        assert 300.0 <= (st["break_until"] - clk.now) <= 600.0
        assert pol.try_acquire() == (False, "break")

        clk.now = st["break_until"] + 1.0
        assert pol.try_acquire() == (True, "ok")


class TestErrorsQuotaBanned:
    def test_error_ladder_and_reset_on_ok(self, tmp_path: Path):
        pol, clk, _ = _make_policy(tmp_path, gap_min_s=1.0, gap_max_s=1.0)

        # Error 1 -> no cooldown (only gap)
        assert pol.try_acquire() == (True, "ok")
        pol.release("error")
        assert pol.status()["consecutive_errors"] == 1
        assert pol.status()["cooldown_until"] == 0.0
        clk.advance(2.0)

        # Error 2 -> 120s
        assert pol.try_acquire() == (True, "ok")
        pol.release("timeout")
        assert pol.status()["consecutive_errors"] == 2
        assert pol.status()["cooldown_until"] == pytest.approx(clk.now + 120.0)
        assert pol.try_acquire() == (False, "cooldown")
        clk.advance(121.0)

        # Error 3 -> 600s
        assert pol.try_acquire() == (True, "ok")
        pol.release("error")
        assert pol.status()["consecutive_errors"] == 3
        assert pol.status()["cooldown_until"] == pytest.approx(clk.now + 600.0)
        clk.advance(601.0)

        # Error 4 -> 1800s
        assert pol.try_acquire() == (True, "ok")
        pol.release("error")
        assert pol.status()["consecutive_errors"] == 4
        assert pol.status()["cooldown_until"] == pytest.approx(clk.now + 1800.0)
        clk.advance(1801.0)

        # Error 5 -> still 1800s
        assert pol.try_acquire() == (True, "ok")
        pol.release("error")
        assert pol.status()["consecutive_errors"] == 5
        assert pol.status()["cooldown_until"] == pytest.approx(clk.now + 1800.0)
        clk.advance(1801.0)

        # Ok resets consecutive_errors
        assert pol.try_acquire() == (True, "ok")
        pol.release("ok")
        assert pol.status()["consecutive_errors"] == 0

    def test_quota_cooldown_uses_reset_time_or_fallback(self, tmp_path: Path):
        pol, clk, _ = _make_policy(tmp_path, gap_min_s=1.0, gap_max_s=1.0)
        reset_epoch = clk.now + 5400.0
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=15.0,
                five_hour_reset_epoch=reset_epoch,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (True, "ok")
        pol.release("quota")
        assert pol.status()["cooldown_until"] == pytest.approx(reset_epoch)
        assert pol.try_acquire() == (False, "cooldown")

        # Fallback to +3600s when reset is in the past
        clk.now = reset_epoch + 100.0
        assert pol.try_acquire() == (True, "ok")
        pol.release("quota")
        assert pol.status()["cooldown_until"] == pytest.approx(clk.now + 3600.0)

    def test_banned_persists_and_redacts_keys(self, tmp_path: Path):
        pol, clk, state_path = _make_policy(tmp_path)
        assert pol.try_acquire() == (True, "ok")
        long_err = "403 Forbidden using key sk-proj-SecretKey12345_abc " + ("x" * 400)
        pol.release("banned", error_text=long_err)

        st = pol.status()
        assert st["banned"] is True
        assert st["banned_at"] == clk.now
        assert "sk-proj-SecretKey12345_abc" not in st["banned_reason"]
        assert "<redacted>" in st["banned_reason"]
        assert len(st["banned_reason"]) <= 300

        # Reload into a new Policy instance
        pol2 = Policy(PolicyConfig(), str(state_path), clock=clk, rng=random.Random(1))
        assert pol2.try_acquire() == (False, "banned")
        assert pol2.status()["banned"] is True
        assert pol2.status()["banned_reason"] == st["banned_reason"]

    def test_quota_cooldown_until_separate_from_error_cooldown_persists_and_expires(
        self, tmp_path: Path
    ):
        clk = FakeClock()
        state_path = tmp_path / "legacy.json"
        # Old JSON without quota_cooldown_until restores safely with zero default
        state_path.write_text(
            json.dumps(
                {
                    "banned": False,
                    "cooldown_until": clk.now + 300.0,
                    "consecutive_errors": 2,
                }
            ),
            encoding="utf-8",
        )
        pol = Policy(PolicyConfig(gap_min_s=1.0, gap_max_s=1.0), str(state_path), clock=clk, rng=random.Random(1))
        assert pol.is_quota_exhausted() is False
        assert pol.try_acquire() == (False, "cooldown")

        # Null quota_cooldown_until in JSON also restores safely to 0.0
        state_path.write_text(
            json.dumps({"quota_cooldown_until": None, "cooldown_until": 0.0}),
            encoding="utf-8",
        )
        pol = Policy(PolicyConfig(gap_min_s=1.0, gap_max_s=1.0), str(state_path), clock=clk, rng=random.Random(1))
        assert pol.is_quota_exhausted() is False

        # Error cooldowns do not set quota_cooldown_until
        assert pol.try_acquire() == (True, "ok")
        pol.release("error")
        clk.advance(2.0)
        assert pol.try_acquire() == (True, "ok")
        pol.release("timeout")
        assert pol.status()["cooldown_until"] == pytest.approx(clk.now + 120.0)
        assert pol.is_quota_exhausted() is False
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["quota_cooldown_until"] == 0.0

        # Confirmed runner quota uses active 5h reset, keeps longer quota window across reloads
        clk.advance(121.0)
        longer_reset = clk.now + 7200.0
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=20.0,
                five_hour_reset_epoch=longer_reset,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (True, "ok")
        pol.release("quota")
        assert pol.status()["cooldown_until"] == pytest.approx(longer_reset)
        assert pol.is_quota_exhausted() is True
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["quota_cooldown_until"] == pytest.approx(longer_reset)

        # Simulate a subsequent quota hit with shorter fallback: longer window is kept
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=20.0,
                five_hour_reset_epoch=None,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        pol.release("quota")
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["quota_cooldown_until"] == pytest.approx(longer_reset)

        # Reload after restart retains active marker until expiry
        pol_reloaded = Policy(PolicyConfig(), str(state_path), clock=clk, rng=random.Random(1))
        assert pol_reloaded.is_quota_exhausted() is True
        clk.now = longer_reset - 1.0
        assert pol_reloaded.is_quota_exhausted() is True
        clk.now = longer_reset
        assert pol_reloaded.is_quota_exhausted() is False

    def test_rate_limit_sets_ordinary_cooldown_without_quota_evidence(self, tmp_path: Path):
        pol, clk, state_path = _make_policy(tmp_path, gap_min_s=1.0, gap_max_s=1.0)
        reset_epoch = clk.now + 2400.0
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=60.0,
                five_hour_reset_epoch=reset_epoch,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (True, "ok")
        pol.release("rate_limit")

        assert pol.status()["cooldown_until"] == pytest.approx(reset_epoch)
        assert pol.status()["today"]["quota"] == 1
        assert pol.try_acquire() == (False, "cooldown")
        assert pol.is_quota_exhausted() is False
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["quota_cooldown_until"] == 0.0

        # Fresh 0% snapshot independently proves quota even without persisted marker
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=0.0,
                five_hour_reset_epoch=reset_epoch,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.is_quota_exhausted() is True

    def test_is_quota_exhausted_snapshot_and_non_quota_boundaries(self, tmp_path: Path):
        pol, clk, _ = _make_policy(
            tmp_path,
            gap_min_s=10.0,
            gap_max_s=10.0,
            break_every_min=1,
            break_every_max=1,
            break_min_s=300.0,
            break_max_s=300.0,
        )
        # Positive protected-floor reserve (5% < 10% floor) -> not exhausted
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=5.0,
                five_hour_reset_epoch=clk.now + 1800.0,
                weekly_remaining_pct=5.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.availability() == (False, "five_hour_floor")
        assert pol.is_quota_exhausted() is False

        # Weekly pacing refusal with positive quota -> not exhausted
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=80.0,
                five_hour_reset_epoch=clk.now + 1800.0,
                weekly_remaining_pct=50.0,
                weekly_reset_epoch=clk.now + 0.9 * 604800.0,
                fetched_at=clk.now,
            )
        )
        assert pol.availability() == (False, "weekly_pace")
        assert pol.is_quota_exhausted() is False

        # Fresh active five-hour <= 0 -> exhausted
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=0.0,
                five_hour_reset_epoch=clk.now + 1800.0,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.is_quota_exhausted() is True

        # Expired five-hour reset -> not exhausted
        clk.advance(1800.0)
        assert pol.is_quota_exhausted() is False

        # Fresh active five-hour <= 0 with None reset_epoch -> exhausted
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=0.0,
                five_hour_reset_epoch=None,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.is_quota_exhausted() is True

        # Stale snapshot (> 3h) with 0% -> not exhausted
        clk.advance(3 * 3600.0 + 1.0)
        assert pol.is_quota_exhausted() is False

        # Fresh active weekly <= 0 -> exhausted until weekly reset
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=80.0,
                five_hour_reset_epoch=clk.now + 1800.0,
                weekly_remaining_pct=0.0,
                weekly_reset_epoch=clk.now + 1000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.is_quota_exhausted() is True
        clk.advance(1000.0)
        assert pol.is_quota_exhausted() is False

        # Busy, break, and gap are insufficient
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=80.0,
                five_hour_reset_epoch=clk.now + 3600.0,
                weekly_remaining_pct=80.0,
                weekly_reset_epoch=clk.now + 500000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (True, "ok")
        assert pol.try_acquire() == (False, "busy")
        assert pol.is_quota_exhausted() is False
        pol.release("ok")
        assert pol.try_acquire() == (False, "break")
        assert pol.is_quota_exhausted() is False
        clk.advance(301.0)
        assert pol.try_acquire() == (True, "ok")
        assert pol.is_quota_exhausted() is False


class TestWeeklyPacingAndStaleness:
    def test_weekly_pacing_boundaries(self, tmp_path: Path):
        pol, clk, _ = _make_policy(tmp_path)
        window = 604800.0
        reset = clk.now + window

        # Start of window: 0% elapsed, 95% remaining (5% used <= 10% burst) -> allowed
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=100.0,
                five_hour_reset_epoch=clk.now + 18000.0,
                weekly_remaining_pct=95.0,
                weekly_reset_epoch=reset,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (True, "ok")
        pol.release("ok")
        clk.advance(20.0)

        # 10% elapsed, 50% used (remaining 50%) -> allowed_used = 0.1*90 + 10 = 19 -> refused
        clk.now = reset - 0.90 * window
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=80.0,
                five_hour_reset_epoch=clk.now + 18000.0,
                weekly_remaining_pct=50.0,
                weekly_reset_epoch=reset,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (False, "weekly_pace")

        # 70% elapsed, 50% used -> allowed_used = 0.7*90 + 10 = 73 -> allowed
        clk.now = reset - 0.30 * window
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=80.0,
                five_hour_reset_epoch=clk.now + 18000.0,
                weekly_remaining_pct=50.0,
                weekly_reset_epoch=reset,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (True, "ok")
        pol.release("ok")
        clk.advance(20.0)

        # 100% elapsed, 5% remaining (< 10% floor) -> refused
        clk.now = reset - 60.0
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=80.0,
                five_hour_reset_epoch=clk.now + 18000.0,
                weekly_remaining_pct=5.0,
                weekly_reset_epoch=reset,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (False, "weekly_pace")

    def test_stale_snapshot_ignored(self, tmp_path: Path):
        pol, clk, _ = _make_policy(tmp_path)
        fetched = clk.now
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=1.0,
                five_hour_reset_epoch=clk.now + 1000.0,
                weekly_remaining_pct=1.0,
                weekly_reset_epoch=clk.now + 600000.0,
                fetched_at=fetched,
            )
        )
        assert pol.try_acquire() == (False, "five_hour_floor")

        # Advance just over 3 hours -> snapshot becomes stale -> allowed
        clk.now = fetched + 3 * 3600 + 1
        assert pol.try_acquire() == (True, "ok")

    def test_past_reset_epoch_ignores_five_hour_and_weekly_limits(self, tmp_path: Path):
        pol, clk, _ = _make_policy(tmp_path)
        fetched = clk.now - 600.0  # fresh snapshot (<= 3h)

        # 5-hour reset reached (now == reset), weekly still healthy -> allowed
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=2.0,
                five_hour_reset_epoch=clk.now,
                weekly_remaining_pct=95.0,
                weekly_reset_epoch=clk.now + 550000.0,
                fetched_at=fetched,
            )
        )
        assert pol.availability() == (True, "ok")
        assert pol.try_acquire() == (True, "ok")
        pol.release("ok")
        clk.advance(20.0)

        # 5-hour reset passed, weekly reset still future and depleted -> weekly_pace
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=2.0,
                five_hour_reset_epoch=clk.now - 10.0,
                weekly_remaining_pct=5.0,
                weekly_reset_epoch=clk.now + 550000.0,
                fetched_at=clk.now - 600.0,
            )
        )
        assert pol.availability() == (False, "weekly_pace")
        assert pol.try_acquire() == (False, "weekly_pace")

        # Weekly reset reached (now >= reset) -> weekly_pace/floor ignored -> allowed
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=50.0,
                five_hour_reset_epoch=clk.now + 3600.0,
                weekly_remaining_pct=1.0,
                weekly_reset_epoch=clk.now,
                fetched_at=clk.now - 600.0,
            )
        )
        assert pol.availability() == (True, "ok")
        assert pol.try_acquire() == (True, "ok")
        pol.release("ok")
        clk.advance(20.0)

        # None five_hour_reset_epoch still enforces five_hour_floor
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=2.0,
                five_hour_reset_epoch=None,
                weekly_remaining_pct=95.0,
                weekly_reset_epoch=clk.now + 550000.0,
                fetched_at=clk.now - 600.0,
            )
        )
        assert pol.availability() == (False, "five_hour_floor")
        assert pol.try_acquire() == (False, "five_hour_floor")


class TestQuietWindowAndStatePersistence:
    def test_quiet_window_across_midnight(self, tmp_path: Path):
        jkt = ZoneInfo("Asia/Jakarta")
        clk = FakeClock(datetime(2026, 12, 10, 23, 30, 0, tzinfo=jkt).timestamp())
        pol, clk, _ = _make_policy(
            tmp_path,
            clock=clk,
            quiet_start="23:00",
            quiet_end="06:00",
            tz_name="Asia/Jakarta",
        )
        assert pol.try_acquire() == (False, "quiet")

        clk.now = datetime(2026, 12, 11, 5, 59, 0, tzinfo=jkt).timestamp()
        assert pol.try_acquire() == (False, "quiet")

        clk.now = datetime(2026, 12, 11, 6, 0, 0, tzinfo=jkt).timestamp()
        assert pol.try_acquire() == (True, "ok")

    def test_corrupt_state_file_recovers_with_warning(self, tmp_path: Path, caplog):
        state_path = tmp_path / "nested" / "state.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text("{not valid json", encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            pol = Policy(PolicyConfig(), str(state_path), clock=FakeClock(), rng=random.Random(1))

        assert any("Failed to load policy state" in rec.message for rec in caplog.records)
        assert pol.try_acquire() == (True, "ok")

    def test_concurrency_limit_and_not_persisted(self, tmp_path: Path):
        pol, clk, state_path = _make_policy(tmp_path, max_concurrency=1)
        assert pol.try_acquire() == (True, "ok")
        assert pol.try_acquire() == (False, "busy")
        assert pol.status()["in_flight"] == 1

        # Releasing frees the slot
        pol.release("ok")
        assert pol.status()["in_flight"] == 0
        clk.advance(20.0)
        assert pol.try_acquire() == (True, "ok")

        # Persisted JSON does not keep in_flight across restart
        pol.release("ok")
        pol2 = Policy(PolicyConfig(max_concurrency=1), str(state_path), clock=clk, rng=random.Random(1))
        assert pol2.status()["in_flight"] == 0

    def test_daily_counters_and_14_day_retention(self, tmp_path: Path):
        jkt = ZoneInfo("Asia/Jakarta")
        clk = FakeClock(datetime(2026, 12, 1, 12, 0, 0, tzinfo=jkt).timestamp())
        pol, clk, state_path = _make_policy(tmp_path, clock=clk, gap_min_s=1.0, gap_max_s=1.0)

        for day_offset in range(16):
            clk.now = datetime(2026, 12, 1 + day_offset, 12, 0, 0, tzinfo=jkt).timestamp()
            assert pol.try_acquire() == (True, "ok")
            pol.release("ok", tokens=10 + day_offset, duration_s=1.5)

        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert len(saved["daily"]) == 14
        assert "2026-12-01" not in saved["daily"]
        assert "2026-12-02" not in saved["daily"]
        assert "2026-12-16" in saved["daily"]

        st = pol.status()
        assert st["today_date"] == "2026-12-16"
        assert st["today"]["ok"] == 1
        assert st["today"]["tokens"] == 25
        assert st["today"]["total_duration_s"] == pytest.approx(1.5)


class TestAvailability:
    def test_ignores_gap_break_and_busy_without_acquiring(self, tmp_path: Path):
        pol, clk, state_path = _make_policy(
            tmp_path,
            max_concurrency=1,
            gap_min_s=60.0,
            gap_max_s=60.0,
            break_every_min=1,
            break_every_max=1,
            break_min_s=300.0,
            break_max_s=300.0,
        )
        # First call triggers break + gap after release
        assert pol.try_acquire() == (True, "ok")
        pol.release("ok")
        assert pol.try_acquire() == (False, "break")
        assert pol.availability() == (True, "ok")

        # Advance past break, still inside gap? Let's test gap directly on fresh policy
        clk.advance(301.0)
        assert pol.try_acquire() == (True, "ok")
        assert pol.try_acquire() == (False, "busy")
        assert pol.availability() == (True, "ok")
        assert pol.status()["in_flight"] == 1  # availability() did not acquire

        pol.release("ok")
        # Break again + gap; advance only past break? No, break is 300s > gap 60s.
        # Verify on a fresh policy with large gap and no break
        pol2, _, _ = _make_policy(
            tmp_path / "sub",
            gap_min_s=100.0,
            gap_max_s=100.0,
            break_every_min=50,
            break_every_max=50,
        )
        assert pol2.try_acquire() == (True, "ok")
        pol2.release("ok")
        assert pol2.try_acquire() == (False, "gap")
        assert pol2.availability() == (True, "ok")
        assert pol2.status()["in_flight"] == 0
        assert state_path.exists()

    def test_refuses_disabled_banned_cooldown_quiet_and_floors(self, tmp_path: Path):
        jkt = ZoneInfo("Asia/Jakarta")
        clk = FakeClock(datetime(2026, 12, 10, 12, 0, 0, tzinfo=jkt).timestamp())

        # disabled
        pol_dis, _, _ = _make_policy(tmp_path / "dis", clock=clk, enabled=False)
        assert pol_dis.availability() == (False, "disabled")

        # quiet
        pol_q, _, _ = _make_policy(
            tmp_path / "q",
            clock=clk,
            quiet_start="11:00",
            quiet_end="13:00",
            tz_name="Asia/Jakarta",
        )
        assert pol_q.availability() == (False, "quiet")

        # five_hour_floor & weekly_pace
        pol, clk, _ = _make_policy(tmp_path / "main", clock=clk)
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=5.0,
                five_hour_reset_epoch=clk.now + 1000.0,
                weekly_remaining_pct=1.0,
                weekly_reset_epoch=clk.now + 550000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.availability() == (False, "five_hour_floor")

        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=50.0,
                five_hour_reset_epoch=clk.now + 1000.0,
                weekly_remaining_pct=1.0,
                weekly_reset_epoch=clk.now + 550000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.availability() == (False, "weekly_pace")

        # cooldown
        pol.update_quota(
            QuotaSnapshot(
                five_hour_remaining_pct=80.0,
                five_hour_reset_epoch=clk.now + 2000.0,
                weekly_remaining_pct=95.0,
                weekly_reset_epoch=clk.now + 550000.0,
                fetched_at=clk.now,
            )
        )
        assert pol.try_acquire() == (True, "ok")
        pol.release("quota")
        assert pol.availability() == (False, "cooldown")

        # banned
        clk.advance(3000.0)
        assert pol.try_acquire() == (True, "ok")
        pol.release("banned", error_text="403 suspended")
        assert pol.availability() == (False, "banned")

