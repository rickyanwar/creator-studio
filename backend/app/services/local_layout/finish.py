"""Light post-AI finish: subtle luminance edge sharpening and deterministic fine film grain."""
from __future__ import annotations

import cv2
import numpy as np

from app.services.local_layout.types import LocalLayoutError

DEFAULT_SHARPEN = 0.30
DEFAULT_RADIUS = 0.9
DEFAULT_GRAIN = 2.4
DEFAULT_SEED = 7


def grain(shape: tuple[int, int], *, seed: int = DEFAULT_SEED) -> np.ndarray:
    """Generate zero-mean, unit-variance fine luminance grain deterministically from seed."""
    noise = np.random.default_rng(seed).normal(0.0, 1.0, shape).astype(np.float32)
    noise = noise - 0.4 * cv2.GaussianBlur(noise, (0, 0), 1.0)
    std = float(noise.std())
    if std <= 1e-6:
        return np.zeros(shape, np.float32)
    return noise / std


def finish_bgr(bgr: np.ndarray, finish: dict) -> np.ndarray:
    """Apply luminance sharpening and fine grain to a BGR uint8 array."""
    sharpen = float(finish.get("sharpen", DEFAULT_SHARPEN))
    radius = float(finish.get("radius", DEFAULT_RADIUS))
    grain_amt = float(finish.get("grain", DEFAULT_GRAIN))
    seed = int(finish.get("seed", DEFAULT_SEED))

    lab = cv2.cvtColor(bgr.astype(np.float32) / 255.0, cv2.COLOR_BGR2LAB)
    light, a, b = cv2.split(lab)
    edges = sharpen * (light - cv2.GaussianBlur(light, (0, 0), radius)) if (sharpen and radius > 0) else 0.0
    noise = np.where(light > 98.0, 0.0, grain_amt * grain(light.shape, seed=seed)) if grain_amt else 0.0
    out_l = np.clip(light + edges + noise, 0.0, 100.0).astype(np.float32)
    merged = cv2.merge([out_l, a, b])
    return np.clip(cv2.cvtColor(merged, cv2.COLOR_LAB2BGR) * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)


def finish_image(image: bytes, finish: dict) -> bytes:
    """Apply finish parameters to encoded image bytes and return PNG bytes of identical dimensions."""
    if not image:
        raise LocalLayoutError("empty image bytes")
    bgr = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
    if bgr is None or bgr.size == 0:
        raise LocalLayoutError("cannot decode image bytes")
    out = finish_bgr(bgr, finish)
    ok, encoded = cv2.imencode(".png", out)
    if not ok:
        raise LocalLayoutError("cannot encode finished PNG")
    return bytes(encoded)
