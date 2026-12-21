"""Turn sideways and upside-down photos upright.

Many Pinterest pins are landscape photos turned 90 degrees to fill a phone screen. They carry no EXIF flag, so only
looking at the picture tells which way is up. The model sees all four rotations side by side and picks the upright one,
which is more reliable than asking for an angle.
"""
from __future__ import annotations

import io
import json
import logging
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# Panel letter -> turn (degrees counter-clockwise) that was applied to the photo in that panel.
_PANELS = {"A": 0, "B": 90, "C": 180, "D": 270}
_TRANSPOSE = {90: Image.Transpose.ROTATE_90, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_270}
_PANEL_SIDE = 512
_LABEL_HEIGHT = 48
_GAP = 16
_JPEG_QUALITY = 95

_PROMPT = (
    "The picture shows ONE photo four times, in panels A, B, C and D. Each panel is turned by a different quarter turn. "
    "Exactly one panel shows the photo the right way up.\n"
    "Use what gravity and writing tell you: road, floor or grass at the bottom, sky or stands at the top, people and "
    "heads upright, wheels standing on the ground, numbers and sponsor names readable from left to right and not "
    "mirrored or upside down.\n"
    "A car photographed from above or at a slant is normal. In that case readable writing and the driver's head decide.\n"
    'Reply with ONLY JSON: {"upright": "A"|"B"|"C"|"D"|null, "reason": "one short phrase naming what you saw"}\n'
    "Use null when nothing in the photo shows which way is up. No markdown fences."
)


def _turned(photo: Image.Image, degrees: int) -> Image.Image:
    return photo.transpose(_TRANSPOSE[degrees]) if degrees else photo


def _contact_sheet(photo: Image.Image) -> bytes:
    """The four rotations in a 2x2 grid, each under its letter."""
    small = photo.convert("RGB")
    small.thumbnail((_PANEL_SIDE, _PANEL_SIDE))
    cell_w, cell_h = _PANEL_SIDE + _GAP, _PANEL_SIDE + _LABEL_HEIGHT + _GAP
    sheet = Image.new("RGB", (2 * cell_w, 2 * cell_h), "white")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=40)
    for index, (letter, degrees) in enumerate(_PANELS.items()):
        x, y = (index % 2) * cell_w, (index // 2) * cell_h
        panel = _turned(small, degrees)
        draw.text((x + cell_w // 2, y), letter, fill="black", font=font, anchor="ma")
        sheet.paste(panel, (x + (cell_w - panel.width) // 2, y + _LABEL_HEIGHT + (_PANEL_SIDE - panel.height) // 2))
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=88)
    return out.getvalue()


def upright_turn(image_bytes: bytes) -> int | None:
    """Degrees counter-clockwise (0, 90, 180, 270) that make the photo upright; None when nobody can tell."""
    from app.services import ai_doubt
    from app.services.design_images import _vision_chat, _vision_datauri

    try:
        with Image.open(io.BytesIO(image_bytes)) as photo:
            sheet = _contact_sheet(photo)
        content = [
            {"type": "text", "text": _PROMPT},
            {"type": "image_url", "image_url": {"url": _vision_datauri(sheet, max_dim=1184)}},
        ]
        raw = _vision_chat(content, max_tokens=400, context="photo_orientation")
        match = re.search(r"\{.*\}", raw or "", re.DOTALL)
        if not match:
            ai_doubt.note_failure()
            return None
        answer = json.loads(match.group(0))
        return _PANELS.get(answer.get("upright"))
    except Exception as exc:
        ai_doubt.note_failure()
        logger.warning("Photo orientation check failed: %s", exc)
        return None


def make_upright(path: str | Path) -> tuple[int, int] | None:
    """Rewrite the photo at `path` the right way up; returns its size, or None when the check could not decide."""
    path = Path(path)
    image_bytes = path.read_bytes()
    degrees = upright_turn(image_bytes)
    if degrees is None:
        return None
    with Image.open(io.BytesIO(image_bytes)) as photo:
        if not degrees:
            return photo.size
        upright = _turned(photo.convert("RGB"), degrees)
    upright.save(path, quality=_JPEG_QUALITY)
    logger.info("Photo %s was turned %d degrees to stand upright", path.name, degrees)
    return upright.size
