"""Procedural per-frame glitch effects for Mode 7 clips."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

GLITCH_INTRO_S = 0.35
GLITCH_CUT_BEFORE_S = 0.08
GLITCH_CUT_AFTER_S = 0.20
GLITCH_MAX_WINDOWS = 12

_VALID_GLITCH_MODES = ("off", "intro", "cuts")


def glitch_windows(
    mode: str,
    shots: Sequence[tuple[float, float, str] | tuple[float, float]],
    duration_s: float,
) -> list[tuple[float, float]]:
    """Return sorted, merged, clamped glitch time windows (start_s, end_s)."""
    if mode not in _VALID_GLITCH_MODES:
        raise ValueError(f"Unknown glitch mode: {mode!r}")
    if mode == "off" or duration_s <= 0:
        return []

    raw: list[tuple[float, float]] = [(0.0, GLITCH_INTRO_S)]
    if mode == "cuts":
        for shot in shots[1:]:
            t = float(shot[0])
            raw.append((t - GLITCH_CUT_BEFORE_S, t + GLITCH_CUT_AFTER_S))

    clamped = [(max(0.0, a), min(float(duration_s), b)) for a, b in raw]
    valid = sorted((a, b) for a, b in clamped if b > a)
    if not valid:
        return []

    merged: list[tuple[float, float]] = [valid[0]]
    for a, b in valid[1:]:
        prev_a, prev_b = merged[-1]
        if a <= prev_b:
            merged[-1] = (prev_a, max(prev_b, b))
        else:
            merged.append((a, b))
    return merged[:GLITCH_MAX_WINDOWS]


def in_windows(t: float, windows: Sequence[tuple[float, float]]) -> float:
    """Return 0.0 outside windows, or triangular strength in [0, 1] peaking at window midpoint."""
    best = 0.0
    for start, end in windows:
        if end <= start or t < start or t > end:
            continue
        mid = (start + end) * 0.5
        half = (end - start) * 0.5
        strength = 1.0 - abs(t - mid) / half
        if strength > best:
            best = strength
    return max(0.0, min(1.0, best))


def apply_glitch(frame: np.ndarray, strength: float, rng: np.random.Generator) -> np.ndarray:
    """Apply horizontal channel shift, slice shifts, and noise to a BGR uint8 frame.

    Returns a new array and never mutates ``frame``.
    """
    if strength <= 0:
        return frame.copy()

    s = min(1.0, float(strength))
    h, w = frame.shape[:2]
    out = frame.copy()

    # (a) Horizontal channel shift: B left, R right.
    shift = round((w * 0.012 + float(rng.uniform(0.0, w * 0.008))) * s)
    if shift > 0:
        out[:, :, 0] = np.roll(out[:, :, 0], -shift, axis=1)
        out[:, :, 2] = np.roll(out[:, :, 2], shift, axis=1)

    # (b) 3-6 random horizontal slices (2-6% height) shifted horizontally by ±(1-6% width).
    n_slices = int(rng.integers(3, 7))
    for _ in range(n_slices):
        slice_h = max(1, round(h * float(rng.uniform(0.02, 0.06))))
        y0 = int(rng.integers(0, max(1, h - slice_h + 1)))
        y1 = min(h, y0 + slice_h)
        dx = round(w * float(rng.uniform(0.01, 0.06)) * s)
        if rng.random() < 0.5:
            dx = -dx
        if dx != 0:
            out[y0:y1] = np.roll(out[y0:y1], dx, axis=1)

    # (c) Light additive Gaussian noise clipped to 0..255.
    noise = rng.standard_normal(out.shape, dtype=np.float32) * np.float32(12.0 * s)
    return np.clip(out.astype(np.float32) + noise, 0.0, 255.0).astype(np.uint8)
