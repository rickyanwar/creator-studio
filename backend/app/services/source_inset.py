"""Reuse the circle photo of the source post when we have no photo of that person.

Owner 2026-12-18: when the gallery has no photo of the inset person, or the inset belongs to that source
picture, crop the source's own inset and use it. The crop keeps the real face; the ring of the source
design is cut away.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_CACHE_KIND = "source_inset_box"
# Measured on source cards: a circle covers 2-25% of the picture. Smaller is a badge, larger is the photo itself.
MIN_AREA, MAX_AREA = 0.015, 0.30
MAX_ASPECT = 1.6
# Share of the box trimmed on every side so the white ring and its shadow stay out.
RING_TRIM = 0.10
MIN_CROP_PX = 120

_PROMPT = (
    "Look at this social media picture. Some designs lay a small separate photo over the main photo, usually "
    "inside a circle with a ring.\n"
    "{who}"
    "Reply with JSON only: {{\"inset\": true|false, \"x0\": 0.0, \"y0\": 0.0, \"x1\": 1.0, \"y1\": 1.0}}.\n"
    "inset=true only when such a separate overlaid photo exists{who_short}. The box is the outer edge of that "
    "inset photo in fractions of the picture width and height. Never return the main photo itself."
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


def crop_source_inset(image: bytes, person: str | None, out_dir: Path) -> str | None:
    """Path of a JPEG with the source's inset photo (ring trimmed), or None when there is no usable inset.

    Any error means no crop: the caller keeps its own fallback (fail closed).
    """
    try:
        box = valid_box(_ask_box(image, person))
        if box is None:
            return None
        from PIL import Image

        img = Image.open(io.BytesIO(image)).convert("RGB")
        W, H = img.size
        x0, y0, x1, y1 = box[0] * W, box[1] * H, box[2] * W, box[3] * H
        dx, dy = (x1 - x0) * RING_TRIM, (y1 - y0) * RING_TRIM
        crop = img.crop((int(x0 + dx), int(y0 + dy), int(x1 - dx), int(y1 - dy)))
        if min(crop.size) < MIN_CROP_PX:
            return None
        out_dir.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(image).hexdigest()[:16] + "_" + hashlib.sha256((person or "").encode()).hexdigest()[:8]
        path = out_dir / f"{name}.jpg"
        crop.save(path, "JPEG", quality=95)
        return str(path)
    except Exception as exc:
        logger.warning("source inset crop failed: %s", exc)
        return None
