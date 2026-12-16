"""Tests for local_layout.finish (light grain + edge sharpening)."""
from __future__ import annotations

import cv2
import numpy as np
import pytest

from app.services.local_layout.finish import finish_image
from app.services.local_layout.types import LocalLayoutError


def _png_bytes(bgr: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".png", bgr)
    assert ok
    return bytes(buf)


def test_finish_deterministic_and_preserves_dimensions() -> None:
    rng = np.random.default_rng(42)
    bgr = rng.integers(30, 210, (120, 90, 3), dtype=np.uint8)
    raw = _png_bytes(bgr)
    cfg = {"sharpen": 0.30, "radius": 0.9, "grain": 2.4}

    out1 = finish_image(raw, cfg)
    out2 = finish_image(raw, cfg)

    assert out1 == out2
    assert out1[:8] == b"\x89PNG\r\n\x1a\n"
    decoded = cv2.imdecode(np.frombuffer(out1, np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert decoded.shape == bgr.shape


def test_finish_accepts_jpeg_and_leaves_pure_white_grain_free() -> None:
    white = np.full((64, 64, 3), 255, dtype=np.uint8)
    ok, jpg = cv2.imencode(".jpg", white, [cv2.IMWRITE_JPEG_QUALITY, 100])
    assert ok

    out = finish_image(bytes(jpg), {"sharpen": 0.30, "radius": 0.9, "grain": 2.4})
    decoded = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert decoded.shape == white.shape
    assert np.all(decoded >= 253)


def test_finish_zero_params_matches_input_closely() -> None:
    bgr = np.full((50, 50, 3), 120, dtype=np.uint8)
    out = finish_image(_png_bytes(bgr), {"sharpen": 0.0, "radius": 0.9, "grain": 0.0})
    decoded = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    assert decoded is not None
    assert np.abs(decoded.astype(np.int16) - bgr.astype(np.int16)).max() <= 1


def test_finish_rejects_empty_or_invalid_bytes() -> None:
    with pytest.raises(LocalLayoutError):
        finish_image(b"", {})
    with pytest.raises(LocalLayoutError):
        finish_image(b"not-an-image", {})
