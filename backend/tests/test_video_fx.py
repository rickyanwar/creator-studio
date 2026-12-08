"""Unit tests for video_fx.py (Mode 7 procedural glitch effects)."""

import numpy as np
import pytest

from app.services.video_fx import (
    GLITCH_CUT_AFTER_S,
    GLITCH_CUT_BEFORE_S,
    GLITCH_INTRO_S,
    GLITCH_MAX_WINDOWS,
    apply_glitch,
    glitch_windows,
    in_windows,
)


class TestGlitchWindows:
    def test_off_returns_empty(self):
        shots = [(0.0, 5.0, "FIT"), (5.0, 10.0, "TRACK")]
        assert glitch_windows("off", shots, 10.0) == []

    def test_intro_returns_intro_window(self):
        shots = [(0.0, 5.0, "FIT"), (5.0, 10.0, "TRACK")]
        assert glitch_windows("intro", shots, 10.0) == [(0.0, GLITCH_INTRO_S)]

    def test_intro_clamped_to_short_duration(self):
        assert glitch_windows("intro", [(0.0, 0.2, "FIT")], 0.2) == [(0.0, 0.2)]
        assert glitch_windows("intro", [], 0.0) == []

    def test_cuts_includes_intro_and_shot_boundaries(self):
        shots = [(0.0, 4.0, "FIT"), (4.0, 8.0, "TRACK"), (8.0, 12.0, "CROP")]
        wins = glitch_windows("cuts", shots, 12.0)
        assert wins == [
            (0.0, GLITCH_INTRO_S),
            (pytest.approx(4.0 - GLITCH_CUT_BEFORE_S), pytest.approx(4.0 + GLITCH_CUT_AFTER_S)),
            (pytest.approx(8.0 - GLITCH_CUT_BEFORE_S), pytest.approx(8.0 + GLITCH_CUT_AFTER_S)),
        ]

    def test_cuts_merges_overlapping_and_clamps_to_duration(self):
        shots = [
            (0.0, 0.35, "FIT"),
            (0.35, 0.50, "TRACK"),
            (0.50, 9.95, "CROP"),
            (9.95, 10.0, "FIT"),
        ]
        wins = glitch_windows("cuts", shots, 10.0)
        # 0.35 - 0.08 = 0.27 overlaps intro (0..0.35), and 0.50 - 0.08 = 0.42 overlaps 0.35 + 0.20 = 0.55
        # Last cut at 9.95 + 0.20 = 10.15 clamps to 10.0.
        assert wins == [
            (0.0, pytest.approx(0.50 + GLITCH_CUT_AFTER_S)),
            (pytest.approx(9.95 - GLITCH_CUT_BEFORE_S), 10.0),
        ]

    def test_cuts_capped_at_max_windows(self):
        shots = [(float(i * 2), float((i + 1) * 2), "FIT") for i in range(20)]
        wins = glitch_windows("cuts", shots, 40.0)
        assert len(wins) == GLITCH_MAX_WINDOWS
        assert wins == sorted(wins)

    def test_unknown_mode_raises(self):
        with pytest.raises(ValueError):
            glitch_windows("heavy", [(0.0, 5.0, "FIT")], 5.0)


class TestInWindows:
    def test_outside_returns_zero(self):
        wins = [(1.0, 2.0)]
        assert in_windows(0.5, wins) == 0.0
        assert in_windows(2.5, wins) == 0.0
        assert in_windows(1.5, []) == 0.0

    def test_triangle_shape_peaks_at_midpoint(self):
        wins = [(1.0, 2.0)]
        assert in_windows(1.0, wins) == pytest.approx(0.0)
        assert in_windows(1.25, wins) == pytest.approx(0.5)
        assert in_windows(1.5, wins) == pytest.approx(1.0)
        assert in_windows(1.75, wins) == pytest.approx(0.5)
        assert in_windows(2.0, wins) == pytest.approx(0.0)


class TestApplyGlitch:
    def _sample_frame(self) -> np.ndarray:
        rng = np.random.default_rng(42)
        return rng.integers(20, 230, size=(120, 160, 3), dtype=np.uint8)

    def test_strength_zero_returns_equal_new_copy(self):
        frame = self._sample_frame()
        before = frame.copy()
        out = apply_glitch(frame, 0.0, np.random.default_rng(1))
        assert out is not frame
        assert not np.shares_memory(out, frame)
        assert np.array_equal(out, before)
        assert np.array_equal(frame, before)

    def test_nonzero_returns_new_array_without_mutating_input(self):
        frame = self._sample_frame()
        before = frame.copy()
        out = apply_glitch(frame, 0.8, np.random.default_rng(1234))
        assert out is not frame
        assert not np.shares_memory(out, frame)
        assert out.shape == frame.shape
        assert out.dtype == np.uint8
        assert np.array_equal(frame, before)
        assert not np.array_equal(out, frame)

    def test_deterministic_for_same_seed(self):
        frame = self._sample_frame()
        out1 = apply_glitch(frame, 0.75, np.random.default_rng(999))
        out2 = apply_glitch(frame, 0.75, np.random.default_rng(999))
        assert np.array_equal(out1, out2)
