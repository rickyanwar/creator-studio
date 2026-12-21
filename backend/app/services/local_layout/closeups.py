"""Close-up reference sheets: 900x900 enlarged squares stacked horizontally."""
from __future__ import annotations

import cv2
import numpy as np

from app.services.local_layout.geometry import alpha_box
from app.services.local_layout.mattes import Face
from app.services.local_layout.types import LayoutKind, LocalLayoutError

CLOSEUP_SIDE = 900


def square_crop(photo: np.ndarray, cx: float, cy: float, size: float, *, side: int = CLOSEUP_SIDE) -> np.ndarray:
    """Extract a clamped square crop around (cx, cy) and resize to side x side."""
    h, w = photo.shape[:2]
    crop_size = max(1, int(min(size, h, w)))
    x = int(np.clip(cx - crop_size / 2.0, 0, w - crop_size))
    y = int(np.clip(cy - crop_size / 2.0, 0, h - crop_size))
    return cv2.resize(photo[y:y + crop_size, x:x + crop_size], (side, side), interpolation=cv2.INTER_LANCZOS4)


def _face_square(photo: np.ndarray, face: Face) -> np.ndarray:
    fx, fy, fw, fh = face.box
    return square_crop(photo, fx + fw / 2.0, fy + 0.42 * fh, 1.75 * fh)


def _chest_square(photo: np.ndarray, face: Face) -> np.ndarray:
    fx, fy, fw, fh = face.box
    face_cx = fx + fw / 2.0
    face_cy = fy + fh / 2.0
    return square_crop(photo, face_cx, face_cy + 2.1 * fh, 2.2 * fh)


def _vehicle_squares(photo: np.ndarray, vehicle_alpha: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    x0, y0, x1, y1 = alpha_box(vehicle_alpha)
    cx = (x0 + x1) / 2.0
    high = y1 - y0
    size = 0.66 * max(high, x1 - x0)
    upper = square_crop(photo, cx, y0 + 0.36 * high, size)
    lower = square_crop(photo, cx, y1 - 0.32 * high, size)
    return upper, lower


def _whole_square(photo: np.ndarray) -> np.ndarray:
    """Return the centred full square of a whole circle photo at CLOSEUP_SIDE x CLOSEUP_SIDE."""
    h, w = photo.shape[:2]
    return square_crop(photo, w / 2.0, h / 2.0, float(min(h, w)))


def build_closeups(
    kind: LayoutKind,
    main_bgr: np.ndarray,
    *,
    main_face: Face | None = None,
    second_bgr: np.ndarray | None = None,
    second_face: Face | None = None,
    vehicle_alpha: np.ndarray | None = None,
    is_whole_circle: bool = False,
) -> np.ndarray:
    """Build the close-up sheet matching the prompt's panel order for each layout kind.

    When `is_whole_circle` is true on an inset layout, the third panel shows the whole circle photo instead of a face
    crop and does not require `second_face` (owner 2026-12-21, job 28367).
    """
    if kind == "vehicle":
        if main_face is None or second_bgr is None or vehicle_alpha is None:
            raise LocalLayoutError("vehicle closeups require main_face, second_bgr, and vehicle_alpha")
        upper, lower = _vehicle_squares(second_bgr, vehicle_alpha)
        return np.hstack([_face_square(main_bgr, main_face), upper, lower])
    if kind == "inset":
        if main_face is None or second_bgr is None or (not is_whole_circle and second_face is None):
            raise LocalLayoutError("inset closeups require main_face, second_bgr, and second_face")
        third = _whole_square(second_bgr) if is_whole_circle else _face_square(second_bgr, second_face)  # type: ignore[arg-type]
        return np.hstack([_face_square(main_bgr, main_face), _chest_square(main_bgr, main_face), third])
    if kind == "single_person":
        if main_face is None:
            raise LocalLayoutError("single_person closeups require main_face")
        return np.hstack([_face_square(main_bgr, main_face), _chest_square(main_bgr, main_face)])
    if kind == "single_vehicle":
        if vehicle_alpha is None:
            raise LocalLayoutError("single_vehicle closeups require vehicle_alpha")
        upper, lower = _vehicle_squares(main_bgr, vehicle_alpha)
        return np.hstack([upper, lower])
    raise LocalLayoutError(f"unsupported layout kind: {kind}")
