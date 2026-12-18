"""Make an old photo clearer with one AI edit that keeps its frame, its content and its vintage look.

Codex only: the ChatGPT image route has one fixed 4:5 size and would crop landscape photos. Any doubt keeps the
original photo.
"""
from __future__ import annotations

import io
import logging
import uuid
from pathlib import Path

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

RESTORE_PROMPT = """Restore this exact photo. It is a real historic photograph; the result must look like a better scan of the same print, not like a new picture.

DO
- Show the same frame, edge to edge, in the same shape and proportions as the input photo: nothing cropped off, nothing added at the sides, nothing moved, resized or turned.
- Make it clearer: bring back real sharpness in the car, the wheels, the helmet and the writing, lift muddy shadows a little, remove scan dust, scratches, blotches and compression blocks.
- Keep it vintage: the same colours, colour cast and slightly faded tones as the input (a black-and-white photo stays black-and-white), the period film look, natural film grain, the original motion blur and the original out-of-focus background.

DO NOT
- Do not change, add or remove any person, car, part, number, sponsor name, sign or object. Faces, helmets and liveries stay exactly as they are.
- Writing that cannot be read in the input stays soft; never guess letters or invent logos.
- No modern look: no HDR, no glow, no plastic or painted surfaces, no strong contrast, no added light effects.
- No border, caption, watermark or text."""

_SHORT_SIDE = 1024
_LONG_SIDE = 1536
_SIZE_STEP = 16
_MAX_SHAPE_CHANGE = 0.04
MIN_SAME_PICTURE = 0.80
_COMPARE_SIDE = 96
_EDIT_TIMEOUT_S = 300


def edit_size(width: int, height: int) -> str:
    """Generation size with the shape of the photo, as "WxH"."""
    scale = min(_SHORT_SIDE / min(width, height), _LONG_SIDE / max(width, height))
    return "x".join(str(round(side * scale / _SIZE_STEP) * _SIZE_STEP) for side in (width, height))


def same_picture(original: Image.Image, edited: Image.Image) -> float:
    """How well the coarse light pattern of both pictures matches (1 = same); a moved or redrawn frame scores low."""
    first, second = (
        np.asarray(image.convert("L").resize((_COMPARE_SIDE, _COMPARE_SIDE), Image.Resampling.BOX), dtype=float)
        for image in (original, edited)
    )
    first, second = first - first.mean(), second - second.mean()
    norm = float(np.sqrt((first**2).sum() * (second**2).sum()))
    return float((first * second).sum() / norm) if norm else 0.0


def _problem(original_bytes: bytes, original: Image.Image, edited_bytes: bytes, edited: Image.Image, fanpage_id: int) -> str | None:
    shape_change = abs((edited.width / edited.height) / (original.width / original.height) - 1)
    if shape_change > _MAX_SHAPE_CHANGE:
        return f"the shape changed by {shape_change:.0%}"
    score = same_picture(original, edited)
    if score < MIN_SAME_PICTURE:
        return f"the picture changed (match {score:.2f})"
    from app.services.identity_check import check_identity
    from app.services.speaker_design import face_info

    if face_info(original_bytes) is not None:
        identity = check_identity(
            original_bytes, edited_bytes, subject="the people in the original photo", context="photo_restore",
            fanpage_id=fanpage_id,
        )
        if not identity.passed:
            return f"the face changed ({identity.reason})"
    return None


def restore_photo(db, photo_path: str, *, fanpage_id: int, out_dir: Path) -> tuple[str | None, str]:
    """(path of the clearer photo, "") or (None, why the original stays)."""
    from app.services.visual_engine import GenerationRequest, generate_ex

    try:
        original_bytes = Path(photo_path).read_bytes()
        with Image.open(io.BytesIO(original_bytes)) as source:
            original = source.convert("RGB")
        request = GenerationRequest(
            layout="solo", refs=(str(photo_path),), prompt=RESTORE_PROMPT, size=edit_size(*original.size),
        )
        result = generate_ex(db, request, timeout=_EDIT_TIMEOUT_S, fanpage_id=fanpage_id, engines=("9router",))
        with Image.open(io.BytesIO(result.image)) as generated:
            edited = generated.convert("RGB")
        problem = _problem(original_bytes, original, result.image, edited, fanpage_id)
        if problem:
            return None, problem
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"restored_{uuid.uuid4().hex[:12]}.jpg"
        edited.save(path, "JPEG", quality=95, optimize=True)
        return str(path), ""
    except Exception as exc:
        logger.warning("Photo restore failed for %s: %s", photo_path, exc)
        return None, str(exc) or type(exc).__name__
