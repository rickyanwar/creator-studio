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
LOGO_MIN_PCT, LOGO_MAX_PCT = 8, 30  # range of the brand's own logo size
# A detected face box leaves out hair, cap and ears.
HEAD_SIDE, HEAD_TOP = 0.25, 0.60
FULL_FRAME_TOLERANCE = 0.02
CARD_WIDTH = 1080

# Text size (owner 2026-12-18: the words were hard to read). The template's text area (titleGrowMaxHeight, the 37%
# zone) stays the limit for headlines; the renderer shrinks the letters until they fit it. Older templates start from
# a size made for four lines, so a normal two-line headline left half of the area empty: they start larger now.
SMALL_FONT_SIZE, HEADLINE_GROWTH = 62, 1.3
# Long quotes also get nearly the full card width, and very long ones more height.
LONG_QUOTE_CHARS, VERY_LONG_QUOTE_CHARS = 180, 230
LONG_QUOTE_WIDTH = 0.907                  # of the canvas width
VERY_LONG_QUOTE_TOP = 846                 # px on the 1080x1350 card: the highest line such a quote may start on


def _decode(datauri: str) -> bytes:
    return base64.b64decode(datauri.split(",", 1)[1])


def _size(raw: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(raw)) as image:
        return image.size


def _overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def logo_width(fanpage: Any) -> float:
    """Logo width as a share of the card width: the brand's own setting, else the standard size."""
    pct = getattr(fanpage, "card_logo_width_pct", None)
    return pct / 100 if isinstance(pct, int) and LOGO_MIN_PCT <= pct <= LOGO_MAX_PCT else LOGO_WIDTH


def logo_fields(fanpage: Any, image_srcs: Sequence[str | None], canvas_w: int, canvas_h: int, logo: str | None, *, avoid_heads: bool = True) -> dict[str, Any]:
    """Renderer fields that place the logo: the brand's corner and size, away from a head on an AI picture."""
    preferred = "right" if getattr(fanpage, "card_logo_side", None) == "right" else "left"
    width = logo_width(fanpage)
    side = logo_side(image_srcs, canvas_w, canvas_h, logo, preferred=preferred, width_share=width) if avoid_heads else preferred
    return {"watermark_side": side, "watermark_width": width}


def logo_side(
    image_srcs: Sequence[str | None], canvas_w: int, canvas_h: int, logo: str | None,
    *, preferred: str = "left", width_share: float = LOGO_WIDTH,
) -> str:
    """Top corner for the logo: `preferred`, or the other one when only the preferred corner would cover a head.

    Only for a full-frame picture, where a place in the picture is the same place on the card.
    """
    if not logo or len(image_srcs) != 1 or not image_srcs[0]:
        return preferred
    try:
        from app.services.speaker_design import _detect_faces

        raw = _decode(image_srcs[0])
        width, height = _size(raw)
        if abs(width / height - canvas_w / canvas_h) > FULL_FRAME_TOLERANCE:
            return preferred
        logo_w, logo_h = _size(_decode(logo))
        faces = _detect_faces(raw)
    except Exception as exc:
        logger.warning("logo side check failed: %s", exc)
        return preferred
    top, box_h = LOGO_TOP * width, width_share * width * logo_h / max(1, logo_w)
    boxes = {
        "left": (LOGO_MARGIN * width, top, (LOGO_MARGIN + width_share) * width, top + box_h),
        "right": ((1 - LOGO_MARGIN - width_share) * width, top, (1 - LOGO_MARGIN) * width, top + box_h),
    }
    heads = [
        (x - HEAD_SIDE * w, y - HEAD_TOP * h, x + (1 + HEAD_SIDE) * w, y + h)
        for x, y, w, h in (face["box"] for face in faces)
    ]
    covered = {side: sum(_overlap(box, head) for head in heads) for side, box in boxes.items()}
    other = "left" if preferred == "right" else "right"
    return other if covered[preferred] > 0 and covered[other] < covered[preferred] else preferred


def _with_larger_headline(text: dict[str, Any]) -> dict[str, Any]:
    size = text.get("fontSize")
    if (
        not isinstance(size, (int, float)) or size >= SMALL_FONT_SIZE or text.get("titlePreferMaxLines")
        or not isinstance(text.get("titleGrowMaxHeight"), (int, float))
    ):
        return {}
    return {"fontSize": round(size * HEADLINE_GROWTH)}


def _with_long_quote_area(text: dict[str, Any], length: int) -> dict[str, Any]:
    if not all(isinstance(text.get(k), (int, float)) for k in ("titleGrowMaxHeight", "left", "width")):
        return {}
    height = text["titleGrowMaxHeight"]
    if length > VERY_LONG_QUOTE_CHARS and isinstance(text.get("titleAnchorBottom"), (int, float)):
        height = max(height, text["titleAnchorBottom"] - VERY_LONG_QUOTE_TOP)
    changes: dict[str, Any] = {"titleGrowMaxHeight": height}
    extra = LONG_QUOTE_WIDTH * CARD_WIDTH - text["width"]
    if extra > 0:
        origin = text.get("originX", "left")
        left = text["left"] - extra / 2.0 if origin == "left" else text["left"]
        changes.update(left=left, width=text["width"] + extra)
    return changes


def fit_text(template_json: dict[str, Any], title: str | None) -> dict[str, Any]:
    """A copy of the template with the largest readable text for this title.

    The words never change. The renderer still shrinks the letters until the text fits the area.
    """
    text = find_role_object(template_json, "title")
    if text is None:
        return template_json
    changes = _with_larger_headline(text)
    length = len((title or "").replace("**", ""))
    if length > LONG_QUOTE_CHARS and find_role_object(template_json, "quoteIcon") is not None:
        changes = {**changes, **_with_long_quote_area(text, length)}
    if not changes:
        return template_json
    fitted = copy.deepcopy(template_json)
    find_role_object(fitted, "title").update(changes)
    return fitted
