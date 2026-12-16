"""Detect when an AI image backend echoed back an uploaded image instead of generating one."""
from __future__ import annotations

from pathlib import Path
from typing import Sequence

import cv2
import numpy as np

# Measured gap on Tests_LocalFirst: re-encoded/resized copies have 64x64 MAD <= 0.68,
# whereas real AI edits vs layout.png have MAD >= 7.33 (single3) and >= 15.15 (set7/8/9/single1).
ASPECT_RATIO_TOL = 0.01
ECHO_MAD_THRESHOLD = 3.5
_THUMB_SIZE = (64, 64)


def _decode(data: bytes) -> np.ndarray | None:
    if not data:
        return None
    arr = np.frombuffer(data, np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    return None if (img is None or img.size == 0) else img


def _aspect_diff(a: np.ndarray, b: np.ndarray) -> float:
    ha, wa = a.shape[:2]
    hb, wb = b.shape[:2]
    ar_a = wa / float(ha)
    ar_b = wb / float(hb)
    return abs(ar_a - ar_b) / max(ar_a, ar_b)


def _thumb_mad(a: np.ndarray, b: np.ndarray) -> float:
    ta = cv2.resize(a, _THUMB_SIZE, interpolation=cv2.INTER_AREA).astype(np.float32)
    tb = cv2.resize(b, _THUMB_SIZE, interpolation=cv2.INTER_AREA).astype(np.float32)
    return float(np.abs(ta - tb).mean())


def is_upload_echo(image: bytes, paths: Sequence[str]) -> bool:
    """Return True if image matches any uploaded file by bytes or re-encoded/resized content."""
    if not image or not paths:
        return False
    decoded: np.ndarray | None = None
    for raw_path in paths:
        path = Path(raw_path)
        try:
            up_bytes = path.read_bytes()
        except OSError:
            continue
        if image == up_bytes:
            return True
        if decoded is None:
            decoded = _decode(image)
            if decoded is None:
                return False
        up_img = _decode(up_bytes)
        if up_img is None:
            continue
        if _aspect_diff(decoded, up_img) > ASPECT_RATIO_TOL:
            continue
        if _thumb_mad(decoded, up_img) <= ECHO_MAD_THRESHOLD:
            return True
    return False
