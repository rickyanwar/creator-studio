"""Hard-photo checks that reject unusable layout candidates with short reason codes."""
from __future__ import annotations

import math
from typing import Sequence

import numpy as np

from app.services.local_layout.mattes import MAIN_FACE_MIN_SCORE, OTHER_FACE_MIN_SCORE, Face
from app.services.local_layout.types import LayoutKind

MIN_MAIN_FACE_PX = 60.0
# Measured neighbours: Alex photo (set5, must stay rejected) 0.593, approved set7 sample 0.541.
MAX_HIDDEN_SECOND_FACE = 0.15  # a microphone, hand or shoulder of the main person over the face in the circle
# Whole source circle (owner 2026-12-21, job 28367): keep the less-covered side unless most of a scene face is hidden.
MAX_HIDDEN_SCENE_FACE = 0.6
SEVERAL_PEOPLE_RATIO = 0.57
# The circle photo of an approved sample (set8) holds a second person at 0.81 of the main face; a group
# portrait (face_nor3) has others at 0.74-0.87, so the circle limit sits between the two.
SECOND_SEVERAL_PEOPLE_RATIO = 0.84
MAX_FACE_UPSCALE = 3.2
# Approved inset sample set8 enlarges its main face 3.8x, so insets get a wider limit.
INSET_MAX_FACE_UPSCALE = 3.9
# Measured: approved mattes are at most 3.85 face widths wide, a matte that swallowed a sofa is 5.37.
MAX_MATTE_FACE_WIDTHS = 4.6
OTHER_FACE_MIN_WIDTH_RATIO = 0.35
OTHER_FACE_WIDEN = 0.15
OTHER_FACE_IN_MATTE = 0.25
MIN_CHIN_WIDTH_RATIO = 0.8
# Photo left below the chin, in face heights. Measured on 31 gallery photos: head-and-neck photos reach 0.11-0.28
# and end above the text area, photos with a chest start at 0.56 and fill the whole picture.
MIN_BODY_ROOM = 0.45
# Face width as a share of the picture width. Measured: waving driver 0.12, normal half-body photos 0.17-0.33.
MIN_FACE_SHARE = 0.15
# Luminance (0-255) of the brightest tenth of the face. Measured: an almost black face 31, the darkest usable
# face 119. A lit highlight exists on every skin tone, so this does not judge the skin itself.
MIN_FACE_LIGHT = 60.0
FACE_LIGHT_PERCENTILE = 90
FACE_LIGHT_INNER = 0.70
LUMA_BGR = (0.114, 0.587, 0.299)
MIN_VEHICLE_SHARE = 0.04
MAX_VEHICLE_HIDDEN = 0.45


def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (ax + aw <= bx or bx + bw <= ax or ay + ah <= by or by + bh <= ay)


def _touches_other_person(main: Face, other: Face, cleaned_alpha: np.ndarray) -> bool:
    if other.score < OTHER_FACE_MIN_SCORE:
        return False
    fx, fy, fw, fh = main.box
    ox, oy, ow, oh = other.box
    if oy > fy + fh or ow < OTHER_FACE_MIN_WIDTH_RATIO * fw:
        return False
    widened = (
        ox - OTHER_FACE_WIDEN * ow,
        oy - OTHER_FACE_WIDEN * oh,
        ow * (1.0 + 2.0 * OTHER_FACE_WIDEN),
        oh * (1.0 + 2.0 * OTHER_FACE_WIDEN),
    )
    if _boxes_overlap(widened, main.box):
        return True
    h_img, w_img = cleaned_alpha.shape[:2]
    y0 = max(0, int(oy + 0.25 * oh))
    y1 = min(h_img, int(oy + 0.75 * oh))
    x0 = max(0, int(ox + 0.25 * ow))
    x1 = min(w_img, int(ox + 0.75 * ow))
    patch = cleaned_alpha[y0:y1, x0:x1]
    return bool(patch.size and float(patch.mean()) >= OTHER_FACE_IN_MATTE)


def _other_big_face(faces: Sequence[Face], ratio: float) -> bool:
    main_w = faces[0].box[2]
    return any(f.score >= MAIN_FACE_MIN_SCORE and f.box[2] >= ratio * main_w for f in faces[1:])


def _matte_width_in_faces(alpha: np.ndarray, face_w: float) -> float:
    cols = np.where((alpha > 0.5).any(axis=0))[0]
    return float(cols.max() - cols.min() + 1) / max(1e-6, face_w) if len(cols) else 0.0


def body_room(face: Face, photo_h: int) -> float:
    """Height of the photo below the face box, in face heights (negative when the photo cuts the chin)."""
    _, fy, _, fh = face.box
    return (photo_h - (fy + fh)) / max(1e-6, fh)


def has_body_room(faces: Sequence[Face], photo_h: int) -> bool:
    """True when the main face has enough body below it. Only for ordering candidates, never a rejection."""
    if not faces or faces[0].score < MAIN_FACE_MIN_SCORE:
        return False
    return body_room(faces[0], photo_h) >= MIN_BODY_ROOM


def face_light(photo_bgr: np.ndarray, face: Face) -> float:
    """90th percentile of the luminance (0-255) in the central part of the face box."""
    h_img, w_img = photo_bgr.shape[:2]
    fx, fy, fw, fh = face.box
    edge = (1.0 - FACE_LIGHT_INNER) / 2.0
    y0, y1 = max(0, int(fy + edge * fh)), min(h_img, int(fy + (1.0 - edge) * fh))
    x0, x1 = max(0, int(fx + edge * fw)), min(w_img, int(fx + (1.0 - edge) * fw))
    patch = photo_bgr[y0:y1, x0:x1]
    if not patch.size:
        return 0.0
    return float(np.percentile(patch @ np.array(LUMA_BGR, np.float32), FACE_LIGHT_PERCENTILE))


def _is_face_dark(photo_bgr: np.ndarray | None, face: Face) -> bool:
    return photo_bgr is not None and face_light(photo_bgr, face) < MIN_FACE_LIGHT


def check_main_faces(
    faces: Sequence[Face],
    *,
    photo_scale: float = 1.0,
    photo_bgr: np.ndarray | None = None,
) -> str | None:
    """Return 'no_face', 'face_too_small' or 'face_dark' (needs `photo_bgr`) before portrait segmentation."""
    if not faces or faces[0].score < MAIN_FACE_MIN_SCORE:
        return "no_face"
    fw = faces[0].box[2]
    orig_fw = fw / max(1e-6, float(photo_scale))
    if orig_fw < MIN_MAIN_FACE_PX:
        return "face_too_small"
    if _is_face_dark(photo_bgr, faces[0]):
        return "face_dark"
    return None


def check_person(
    faces: Sequence[Face],
    cleaned_alpha: np.ndarray,
    *,
    photo_scale: float = 1.0,
) -> str | None:
    """Return a short rejection reason if the main person photo is unusable, else None."""
    face_reason = check_main_faces(faces, photo_scale=photo_scale)
    if face_reason is not None:
        return face_reason
    main = faces[0]
    _, fy, fw, fh = main.box
    for other in faces[1:]:
        if _touches_other_person(main, other, cleaned_alpha):
            return "face_touches_other_person"
    if _other_big_face(faces, SEVERAL_PEOPLE_RATIO):
        return "several_people"
    chin_row = int(math.ceil(fy + fh))
    if chin_row < 0 or chin_row >= cleaned_alpha.shape[0]:
        return "body_cut"
    row_width = float((cleaned_alpha[chin_row] > 0.5).sum())
    if row_width < MIN_CHIN_WIDTH_RATIO * fw:
        return "body_cut"
    if _matte_width_in_faces(cleaned_alpha, fw) > MAX_MATTE_FACE_WIDTHS:
        return "matte_unclean"
    return None


def circle_min_face_px(geometry: dict) -> float:
    """Smallest face width in the original file that the circle enlarges at most MAX_FACE_UPSCALE times."""
    return float(geometry["face_in_circle"]) * float(geometry["circle_diameter"]) / MAX_FACE_UPSCALE


def is_face_small_in_layout(face: Face, scale: float, canvas_w: int, kind: LayoutKind) -> bool:
    """True when a person-led layout shows the face too small, e.g. a raised arm taken as the top of the head."""
    return kind in ("inset", "single_person") and face.box[2] * scale < MIN_FACE_SHARE * canvas_w


def check_enlargement(scale: float, photo_scale: float, kind: LayoutKind) -> str | None:
    """Return 'face_too_small' when the layout enlarges the main face too far beyond the original file.

    `scale` is the layout scale of the loaded photo; the loaded photo is `photo_scale` of the original.
    """
    limit = INSET_MAX_FACE_UPSCALE if kind == "inset" else MAX_FACE_UPSCALE
    return "face_too_small" if scale * photo_scale > limit else None


def check_inset_second(
    faces: Sequence[Face],
    *,
    photo_scale: float = 1.0,
    min_face_px: float = 0.0,
    photo_bgr: np.ndarray | None = None,
) -> str | None:
    """Return a short rejection reason for the circle person photo, else None.

    `min_face_px` is the smallest face width in the ORIGINAL file the circle may enlarge to its size.
    `photo_bgr` (the loaded photo) enables the 'face_dark' check.
    """
    if not faces or faces[0].score < MAIN_FACE_MIN_SCORE:
        return "no_face"
    if faces[0].box[2] / max(1e-6, float(photo_scale)) < min_face_px:
        return "face_too_small"
    if _is_face_dark(photo_bgr, faces[0]):
        return "face_dark"
    if _other_big_face(faces, SECOND_SEVERAL_PEOPLE_RATIO):
        return "several_people"
    return None


def check_vehicle(alpha: np.ndarray) -> str | None:
    """Return 'vehicle_not_found' if the vehicle matte covers under 4% of the photo, else None."""
    if not alpha.size or float((alpha > 0.5).mean()) < MIN_VEHICLE_SHARE:
        return "vehicle_not_found"
    return None


def check_vehicle_hidden(vehicle_canvas_alpha: np.ndarray, person_canvas_alpha: np.ndarray) -> str | None:
    """Return 'vehicle_hidden' if over 45% of the vehicle is covered by the person in the layout."""
    total = float(vehicle_canvas_alpha.sum())
    if total <= 0.0:
        return "vehicle_not_found"
    covered = float((vehicle_canvas_alpha * person_canvas_alpha).sum() / total)
    if covered > MAX_VEHICLE_HIDDEN:
        return "vehicle_hidden"
    return None
