"""Small per-card adjustments on top of the shared templates: logo corner and long quotes."""
from __future__ import annotations

import base64
import copy
import io
import logging
from typing import Any, Sequence

from PIL import Image

from app.services.design_images import find_role_object

logger = logging.getLogger(__name__)

# Logo box as drawn by renderer/inject.js addWatermark (shares of the canvas width).
LOGO_WIDTH, LOGO_MARGIN, LOGO_TOP = 0.20, 0.05, 0.045
# A detected face box leaves out hair, cap and ears.
HEAD_SIDE, HEAD_TOP = 0.25, 0.60
FULL_FRAME_TOLERANCE = 0.02

LONG_QUOTE_CHARS = 180
LONG_QUOTE_TITLE = {"titleGrowMaxHeight": 235, "lineHeight": 0.92}
LONG_QUOTE_SCRIM_PAD = 150


def _decode(datauri: str) -> bytes:
    return base64.b64decode(datauri.split(",", 1)[1])


def _size(raw: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(raw)) as image:
        return image.size


def _overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def logo_side(image_srcs: Sequence[str | None], canvas_w: int, canvas_h: int, logo: str | None) -> str:
    """Top corner for the logo: "left" as always, "right" when only the left one would cover a head.

    Only for a full-frame picture, where a place in the picture is the same place on the card.
    """
    if not logo or len(image_srcs) != 1 or not image_srcs[0]:
        return "left"
    try:
        from app.services.speaker_design import _detect_faces

        raw = _decode(image_srcs[0])
        width, height = _size(raw)
        if abs(width / height - canvas_w / canvas_h) > FULL_FRAME_TOLERANCE:
            return "left"
        logo_w, logo_h = _size(_decode(logo))
        faces = _detect_faces(raw)
    except Exception as exc:
        logger.warning("logo side check failed: %s", exc)
        return "left"
    top, box_h = LOGO_TOP * width, LOGO_WIDTH * width * logo_h / max(1, logo_w)
    left_box = (LOGO_MARGIN * width, top, (LOGO_MARGIN + LOGO_WIDTH) * width, top + box_h)
    right_box = ((1 - LOGO_MARGIN - LOGO_WIDTH) * width, top, (1 - LOGO_MARGIN) * width, top + box_h)
    heads = [
        (x - HEAD_SIDE * w, y - HEAD_TOP * h, x + (1 + HEAD_SIDE) * w, y + h)
        for x, y, w, h in (face["box"] for face in faces)
    ]
    on_left, on_right = (sum(_overlap(box, head) for head in heads) for box in (left_box, right_box))
    return "right" if on_left > 0 and on_right < on_left else "left"


def fit_long_quote(template_json: dict[str, Any], title: str | None) -> dict[str, Any]:
    """A copy of a quote template with a lower, smaller text block when the quote is long.

    The words never change: only the space the quote may take and the dark area above it shrink.
    """
    if len((title or "").replace("**", "")) <= LONG_QUOTE_CHARS or find_role_object(template_json, "quoteIcon") is None:
        return template_json
    compact = copy.deepcopy(template_json)
    text, scrim = find_role_object(compact, "title"), find_role_object(compact, "scrim")
    grow = (text or {}).get("titleGrowMaxHeight")
    if text is None or not isinstance(grow, (int, float)) or grow <= LONG_QUOTE_TITLE["titleGrowMaxHeight"]:
        return template_json
    text.update(LONG_QUOTE_TITLE)
    if scrim is not None and isinstance(scrim.get("scrimPad"), (int, float)):
        scrim["scrimPad"] = min(scrim["scrimPad"], LONG_QUOTE_SCRIM_PAD)
    return compact
