"""Use a person of the source picture when our gallery has no photo of that person.

Owner 2026-12-18 (gpfans): the source card already holds a real photo of Luke Browning. The main person is only
taken from a card with one person; the second person of the story also from a photo of two (Gianpiero Lambiase
beside Max Verstappen). The face is always confirmed on a crop WITHOUT the printed text: gpfans shows Christian
Horner above a quote signed "Johnny Herbert", so the name on the card proves nothing. Every doubt or error means
no photo (fail closed).
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Sequence

from celery.exceptions import SoftTimeLimitExceeded

logger = logging.getLogger(__name__)

_BOX_CACHE_KIND = "source_person_box"
_IDENTITY_CACHE_KIND = "source_person_identity"
MIN_TEXT_TOP = 0.35          # a photo area lower than this holds no usable portrait
TEXT_MARGIN = 0.01           # kept free above the overlaid design
MIN_FACE_PX = 120            # same floor as the gallery portraits
OTHER_FACE_SHARE = 0.5       # a second face this large (of the main one) makes it a two-person photo
MAX_LOGO_AREA = 0.06         # a page logo; anything larger is part of the design
LOGO_PAD = 0.008
IDENTITY_CONF_MIN = 0.8
MIN_COMPANION_FACE_PX = 90   # shown small, in the circle
MAX_COMPANION_FACES = 3
PORTRAIT_FACES = 3.0         # width and height of a companion portrait in face widths
MIN_SIDE_ROOM = 0.15         # of the face width, kept free on both sides
MAX_TOKENS = 3000

_BOX_PROMPT = (
    "This is a social media card: one press photo with a headline or quote, and maybe emblems and page logos, "
    "laid over it by a designer.\n"
    "Reply with JSON only: {\"text_top\": 0.0, \"logos\": [{\"x0\": 0.0, \"y0\": 0.0, \"x1\": 0.0, \"y1\": 0.0}]}.\n"
    "text_top: the height, as a fraction of the picture height from the top, where the overlaid design in the lower "
    "part starts: the first emblem, divider line or line of text above the headline. Use 1.0 when there is none.\n"
    "logos: every small page logo or watermark the designer laid over the photo ABOVE text_top, as fractions of the "
    "picture width and height. Logos that belong to the photo (clothing, walls, cars) are not listed. Use [] when there is none."
)
_IDENTITY_PROMPT = (
    "This press photo comes from a sports story. Is the main person in the photo {person}?\n"
    "{others}"
    "Judge only by the face, hair, age and clothing you see. The story text proves nothing: such stories often show "
    "somebody else than the person they name.\n"
    "Reply with JSON only: {{\"answer\": \"yes\" | \"no\" | \"unsure\", \"confidence\": 0.0}}.\n"
    "Answer yes only when you recognise the person. When you do not know the face, answer unsure."
)


def _ask(kind: str, image: bytes, prompt: str) -> dict:
    from app.services import design_images, vision_cache

    digest, key = vision_cache.image_digest(image), hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    cached = vision_cache.get_cached(kind, digest, key)
    if cached is not None:
        return cached
    raw = design_images._vision_chat(
        [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": design_images._vision_datauri(image, max_dim=1024)}},
        ],
        max_tokens=MAX_TOKENS, temperature=0, context=kind, preferred_models=design_images.STRONG_VISION_MODELS,
    ) or ""
    answer = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    vision_cache.put_cached(kind, digest, key, answer)
    return answer


def _logo_boxes(raw: object, width: int, height: int) -> list[tuple[int, int, int, int]]:
    """Pixel boxes of the page logos; a malformed or implausibly large box raises ValueError."""
    boxes = []
    for item in raw if isinstance(raw, list) else []:
        try:
            x0, y0, x1, y1 = (min(1.0, max(0.0, float(item[k]))) for k in ("x0", "y0", "x1", "y1"))
        except (KeyError, TypeError) as exc:
            raise ValueError("malformed logo box") from exc
        if x1 <= x0 or y1 <= y0 or (x1 - x0) * (y1 - y0) > MAX_LOGO_AREA:
            raise ValueError("implausible logo box")
        boxes.append((
            int(max(0.0, x0 - LOGO_PAD) * width), int(max(0.0, y0 - LOGO_PAD) * height),
            int(min(1.0, x1 + LOGO_PAD) * width), int(min(1.0, y1 + LOGO_PAD) * height),
        ))
    return boxes


def _overlaps(box: tuple[int, int, int, int], face: tuple[float, float, float, float]) -> bool:
    (x0, y0, x1, y1), (fx, fy, fw, fh) = box, face
    return x0 < fx + fw and x1 > fx and y0 < fy + fh and y1 > fy


def _read_photo_area(image: bytes):
    """(pixels above the overlaid design, logo boxes, face boxes largest first), or None when the area is too low."""
    import numpy as np
    from PIL import Image

    from app.services.speaker_design import _detect_faces

    layout = _ask(_BOX_CACHE_KIND, image, _BOX_PROMPT)
    text_top = float(layout["text_top"])
    if not MIN_TEXT_TOP <= text_top <= 1.0:
        logger.info("source person skipped: photo area too low (%.2f)", text_top)
        return None
    img = Image.open(io.BytesIO(image)).convert("RGB")
    width, height = img.size
    logos = _logo_boxes(layout.get("logos"), width, height)
    bottom = height if text_top >= 1.0 else int((text_top - TEXT_MARGIN) * height)
    pixels = np.array(img)[:bottom]
    faces = sorted((tuple(f["box"]) for f in _detect_faces(_jpeg(pixels))), key=lambda b: b[2], reverse=True)
    return pixels, logos, faces


def _jpeg(pixels) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.fromarray(pixels).save(out, "JPEG", quality=95)
    return out.getvalue()


def _without_logos(pixels, logos: list[tuple[int, int, int, int]]):
    """The photo with the designer's page logos painted out."""
    if not logos:
        return pixels
    import cv2
    import numpy as np

    mask = np.zeros(pixels.shape[:2], np.uint8)
    for x0, y0, x1, y1 in logos:
        mask[y0:y1, x0:x1] = 255
    return cv2.inpaint(pixels, mask, 5, cv2.INPAINT_TELEA)


def _photo_area(image: bytes) -> bytes | None:
    """The photo above the overlaid design without page logos, when it shows one clear large face."""
    if (area := _read_photo_area(image)) is None:
        return None
    pixels, logos, faces = area
    if not faces or faces[0][2] < MIN_FACE_PX:
        logger.info("source person skipped: no large face above the text")
        return None
    if len(faces) > 1 and faces[1][2] >= OTHER_FACE_SHARE * faces[0][2]:
        logger.info("source person skipped: more than one person")
        return None
    if any(_overlaps(box, faces[0]) for box in logos):
        logger.info("source person skipped: a page logo covers the face")
        return None
    return _jpeg(_without_logos(pixels, logos))


def _portrait_box(faces: Sequence[tuple[float, ...]], index: int, width: int, height: int) -> tuple[int, int, int, int] | None:
    """Head-and-shoulders box around one face that holds no other large face; None when they stand too close."""
    fx, fy, fw, fh = faces[index]
    left, right = fx + fw / 2.0 - PORTRAIT_FACES / 2.0 * fw, fx + fw / 2.0 + PORTRAIT_FACES / 2.0 * fw
    for other, (ox, _, ow, _) in enumerate(faces):
        if other == index or ow < OTHER_FACE_SHARE * fw:
            continue
        if ox >= fx + fw:
            right = min(right, ox)
        elif ox + ow <= fx:
            left = max(left, ox + ow)
        else:
            return None
    left, right = max(0.0, left), min(float(width), right)
    if left > fx - MIN_SIDE_ROOM * fw or right < fx + fw + MIN_SIDE_ROOM * fw:
        return None
    top = max(0.0, fy - 0.8 * fh)
    return int(left), int(top), int(right), int(min(float(height), top + PORTRAIT_FACES * fw))


def crop_source_companion(image: bytes, person: str, out_dir: Path, *, others: Sequence[str] = ()) -> str | None:
    """Path of a portrait of `person` cut from a source photo that shows him beside somebody else, or None.

    Owner 2026-12-18 (gpfans, Gianpiero Lambiase on Max Verstappen): both people belong on the card, and only the
    source has a photo of the engineer. Every large face is checked; exactly one has to be confirmed as `person`.
    """
    try:
        if (area := _read_photo_area(image)) is None:
            return None
        pixels, logos, faces = area
        height, width = pixels.shape[:2]
        clean, portraits = _without_logos(pixels, logos), []
        for index, face in enumerate(faces[:MAX_COMPANION_FACES]):
            if face[2] < MIN_COMPANION_FACE_PX or any(_overlaps(box, face) for box in logos):
                continue
            if (box := _portrait_box(faces, index, width, height)) is not None:
                portraits.append(_jpeg(clean[box[1]:box[3], box[0]:box[2]]))
        if not portraits:
            logger.info("source companion skipped: no clean portrait beside the main person")
            return None
        with ThreadPoolExecutor(max_workers=len(portraits)) as pool:
            answers = list(pool.map(lambda p: _is_person(p, person, others), portraits))
        confirmed = [p for p, ok in zip(portraits, answers) if ok]
        if len(confirmed) != 1:
            logger.info("source companion skipped: %d of %d faces confirmed as %s", len(confirmed), len(portraits), person)
            return None
        return _save(confirmed[0], image, person, out_dir, "companion")
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("source companion crop failed: %s", exc)
        return None


def _save(photo: bytes, image: bytes, person: str, out_dir: Path, prefix: str) -> str:
    out_dir.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(image).hexdigest()[:16] + "_" + hashlib.sha256(person.encode()).hexdigest()[:8]
    path = out_dir / f"{prefix}_{name}.jpg"
    path.write_bytes(photo)
    return str(path)


def _is_person(photo: bytes, person: str, others: Sequence[str]) -> bool:
    names = ", ".join(o for o in others if o)
    prompt = _IDENTITY_PROMPT.format(person=person, others=f"Other people of the story: {names}.\n" if names else "")
    answer = _ask(_IDENTITY_CACHE_KIND, photo, prompt)
    ok = str(answer.get("answer", "")).strip().lower() == "yes" and float(answer.get("confidence") or 0.0) >= IDENTITY_CONF_MIN
    logger.info("source person check: person=%s answer=%s confidence=%s", person, answer.get("answer"), answer.get("confidence"))
    return ok


def crop_source_person(image: bytes, person: str, out_dir: Path, *, others: Sequence[str] = ()) -> str | None:
    """Path of a JPEG with the source's own photo of `person`, or None when anything is in doubt."""
    try:
        photo = _photo_area(image)
        if photo is None or not _is_person(photo, person, others):
            return None
        return _save(photo, image, person, out_dir, "person")
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("source person crop failed: %s", exc)
        return None
