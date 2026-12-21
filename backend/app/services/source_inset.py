"""Reuse the circle photo of the source post when we have no photo of that person.

Owner 2026-12-18: when the gallery has no photo of the inset person, or the inset belongs to that source
picture, crop the source's own inset and use it. The crop keeps the real face; the ring of the source
design is cut away.
Owner 2026-12-21 (job 28367): keep the circle whole whatever it shows and encode its side (`c2l_`/`c2r_`).
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_CACHE_KIND = "source_inset_box_v2"
# Measured on source cards: a circle covers 2-25% of the picture. Smaller is a badge, larger is the photo itself.
MIN_AREA, MAX_AREA = 0.015, 0.30
MAX_ASPECT = 1.6
# The ring is located in the pixels, so the whole circle photo is kept: trimming 10% per side cut the hair, the chin
# and the crying hand of job 28289. Without a clear white ring (other colour, no ring) the edge is trimmed a little.
RING_TRIM_UNKNOWN = 0.05
RING_WHITE = 190          # darkest channel of a ring pixel
RING_MIN_SHARE = 0.55     # visible part of the ring; the main person may stand in front of the rest
RING_WIDE_REACH = 0.30    # second-pass search reach when the vision box is off by more than 10%
RING_INNER_SHARE = 0.15   # below this share the ring has ended
RING_MARGIN = 0.012       # soft edge of the ring, share of the diameter
EDGE_TOUCH = 0.01         # a box this close to the picture edge may be cut off by it
MIN_CROP_PX = 120

_PROMPT = (
    "Look at this social media picture. Some designs lay a small separate photo over the main photo, usually "
    "inside a circle with a ring.\n"
    "{who}"
    "Reply with JSON only: {{\"inset\": true|false, \"x0\": 0.0, \"y0\": 0.0, \"x1\": 1.0, \"y1\": 1.0}}.\n"
    "inset=true only when such a separate overlaid photo exists{who_short}. The box is the outer edge of that "
    "inset photo in fractions of the picture width and height. When there are several insets, return the largest "
    "one. Never return the main photo itself."
)


def _ask_box(image: bytes, person: str | None) -> dict | None:
    from app.services import design_images, vision_cache

    who = f"The inset should show {person}.\n" if person else ""
    who_short = f" and shows {person}" if person else ""
    digest = vision_cache.image_digest(image)
    key = hashlib.sha256((person or "").strip().casefold().encode("utf-8")).hexdigest()
    try:
        cached = vision_cache.get_cached(_CACHE_KIND, digest, key)
        if cached is not None:
            return cached
    except Exception as exc:
        logger.warning("source inset cache lookup failed: %s", exc)
    content = [
        {"type": "text", "text": _PROMPT.format(who=who, who_short=who_short)},
        {"type": "image_url", "image_url": {"url": design_images._vision_datauri(image, max_dim=1024)}},
    ]
    raw = design_images._vision_chat(content, max_tokens=3000, temperature=0, context="source_inset", preferred_models=design_images.STRONG_VISION_MODELS)
    text = raw or ""
    box = json.loads(text[text.find("{"): text.rfind("}") + 1])
    try:
        vision_cache.put_cached(_CACHE_KIND, digest, key, box)
    except Exception as exc:
        logger.warning("source inset cache write failed: %s", exc)
    return box


def valid_box(box: dict | None) -> tuple[float, float, float, float] | None:
    """The inset box when it looks like a real overlaid circle photo, else None."""
    if not isinstance(box, dict) or box.get("inset") is not True:
        return None
    try:
        x0, y0, x1, y1 = (float(box[k]) for k in ("x0", "y0", "x1", "y1"))
    except (KeyError, TypeError, ValueError):
        return None
    x0, y0, x1, y1 = max(0.0, x0), max(0.0, y0), min(1.0, x1), min(1.0, y1)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0 or not (MIN_AREA <= w * h <= MAX_AREA):
        return None
    if max(w / h, h / w) > MAX_ASPECT:
        return None
    return x0, y0, x1, y1


def _estimate_circle(box: tuple[float, float, float, float], width: int, height: int) -> tuple[float, float, float]:
    """(cx, cy, radius) in pixels; a circle that runs out of the picture gets its full size back."""
    x0, y0, x1, y1 = box[0] * width, box[1] * height, box[2] * width, box[3] * height
    diameter = max(x1 - x0, y1 - y0)

    def centre(low: float, high: float, size: int) -> float:
        if high - low < diameter:
            if low <= EDGE_TOUCH * size:
                return high - diameter / 2
            if high >= (1 - EDGE_TOUCH) * size:
                return low + diameter / 2
        return (low + high) / 2

    return centre(x0, x1, width), centre(y0, y1, height), diameter / 2


def _inner_circle(img, box: tuple[float, float, float, float]) -> tuple[float, float, float]:
    """(cx, cy, radius) of the photo inside the ring.

    Owner 2026-12-21, job 28367: fall back to a wider 30% ring search when the initial 10% box search misses a
    shifted vision box, before giving up to the unknown-ring trim.
    """
    import numpy as np

    height, width = img.shape[:2]
    cx, cy, radius = _estimate_circle(box, width, height)
    darkest = img.min(axis=2)
    angles = np.linspace(0, 2 * np.pi, 180, endpoint=False)
    cos, sin = np.cos(angles), np.sin(angles)

    def white_share(x: float, y: float, r: float) -> float:
        xs, ys = np.rint(x + r * cos).astype(int), np.rint(y + r * sin).astype(int)
        seen = (xs >= 0) & (xs < width) & (ys >= 0) & (ys < height)
        return float((darkest[ys[seen], xs[seen]] > RING_WHITE).mean()) if seen.sum() >= 90 else 0.0

    def best_near(
        start: tuple[float, float, float],
        reach: float,
        steps: int,
        r_steps: int | None = None,
    ) -> tuple[float, float, float]:
        offsets = np.linspace(-reach, reach, steps) * radius
        r_offsets = offsets if r_steps is None else np.linspace(-reach, reach, r_steps) * radius
        spots = [(start[0] + dx, start[1] + dy, start[2] + dr) for dr in r_offsets for dx in offsets for dy in offsets]
        return max(spots, key=lambda spot: white_share(*spot))

    start = (cx, cy, radius)
    ring = best_near(best_near(start, 0.10, 11), 0.02, 9)
    if white_share(*ring) < RING_MIN_SHARE:
        # 0.02 centre step (31 points) and 0.04 radius step (16 points) across +-RING_WIDE_REACH
        ring = best_near(best_near(start, RING_WIDE_REACH, 31, 16), 0.02, 9)
    if white_share(*ring) < RING_MIN_SHARE:
        return cx, cy, radius * (1 - 2 * RING_TRIM_UNKNOWN)
    inner = ring[2]
    while inner > 0.8 * ring[2] and white_share(ring[0], ring[1], inner) > RING_INNER_SHARE:
        inner -= 1
    return ring[0], ring[1], inner - RING_MARGIN * 2 * radius


def _cut_circle(img, cx: float, cy: float, radius: float):
    """Square around the circle; everything outside the circle becomes a soft blur of the photo itself."""
    import cv2
    import numpy as np

    r = int(radius)
    x0, y0, side = int(round(cx)) - r, int(round(cy)) - r, 2 * r
    xs = np.clip(np.arange(x0, x0 + side), 0, img.shape[1] - 1)
    ys = np.clip(np.arange(y0, y0 + side), 0, img.shape[0] - 1)
    square = img[np.ix_(ys, xs)].astype(np.float32)
    mask = np.zeros((side, side), np.float32)
    cv2.circle(mask, (r, r), r, 1.0, -1)
    sigma = max(2.0, 0.08 * side)
    weight = cv2.GaussianBlur(mask, (0, 0), sigma)[..., None]
    fill = cv2.GaussianBlur(square * mask[..., None], (0, 0), sigma) / np.maximum(weight, 1e-3)
    return np.where(mask[..., None] > 0, square, fill).clip(0, 255).astype(np.uint8)


def crop_source_inset(image: bytes, person: str | None, out_dir: Path) -> str | None:
    """Path of a JPEG with the whole circle photo of the source (without its ring), or None when there is no usable inset.

    Any error means no crop: the caller keeps its own fallback (fail closed).
    """
    try:
        box = valid_box(_ask_box(image, person))
        if box is None:
            return None
        import numpy as np
        from PIL import Image

        img = np.asarray(Image.open(io.BytesIO(image)).convert("RGB"))
        cx, cy, radius = _inner_circle(img, box)
        crop = Image.fromarray(_cut_circle(img, cx, cy, radius))
        if min(crop.size) < MIN_CROP_PX:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        prefix = "c2l_" if cx / img.shape[1] < 0.5 else "c2r_"
        name = prefix + hashlib.sha256(image).hexdigest()[:16] + "_" + hashlib.sha256((person or "").encode()).hexdigest()[:8]
        path = out_dir / f"{name}.jpg"
        crop.save(path, "JPEG", quality=95)
        return str(path)
    except Exception as exc:
        logger.warning("source inset crop failed: %s", exc)
        return None
