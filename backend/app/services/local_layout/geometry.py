"""Deterministic photo geometry and compositing for the four local layout modes."""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, Sequence

import cv2
import numpy as np

from app.services.local_layout.mattes import Face
from app.services.local_layout.types import LayoutKind, LayoutRejected, Side, VehicleKind

if TYPE_CHECKING:
    from app.services.local_layout.formats import ImageFormat

DEFAULT_EDGE_FADE = 32.0
DEFAULT_CUT_TOLERANCE = 3.0
# Hair or a cap above the face box, in face heights. YuNet boxes start at the brows; a cap peak reaches ~0.5.
HEAD_ABOVE_FACE = 0.6
# Highest allowed face centre, as a share of the canvas height, for a person-led layout.
MAX_FACE_CENTER_Y = 0.5
# Share of the circle diameter the main head covers (narrow head, wide head) when a format sets none.
DEFAULT_CIRCLE_OVERLAP = (0.24, 0.30)
# Widest head (hair, ears, cap) measured as a multiple of the face width.
MAX_HEAD_TO_FACE_WIDTH = 1.6
# Share of the visible circle that may lie outside the second photo when the main person covers the rest of that strip.
MAX_VISIBLE_PADDING = 0.01
MAX_SINGLE_SIDE_STRIP = 0.12     # single-person card: widest strip beside the photo the AI may fill to centre the person
CAR_RETRY_GEOMETRY = {"second_top": 82, "vehicle_width": 0.70}


def vehicle_geometry(geometry: dict[str, Any], vehicle_kind: VehicleKind | None, *, retry: bool = False) -> dict[str, Any]:
    """Geometry for a vehicle layout: the base values, overridden by the manifest `car` block for cars.

    `retry` applies the smaller, higher car placement used once when the first try hides the car.
    """
    merged = {k: v for k, v in geometry.items() if k != "car"}
    if vehicle_kind == "car":
        merged.update(geometry.get("car", {}))
        if retry:
            merged.update(CAR_RETRY_GEOMETRY)
    return merged


def blend(dst: np.ndarray, src: np.ndarray, alpha: np.ndarray) -> np.ndarray:
    """Alpha-blend src onto dst using float32 0..1 matte."""
    a3 = alpha[..., None]
    return (src.astype(np.float32) * a3 + dst.astype(np.float32) * (1.0 - a3)).astype(np.uint8)


def alpha_box(alpha: np.ndarray) -> tuple[int, int, int, int]:
    """Return tight (x0, y0, x1, y1) bounding box where alpha > 0.5."""
    ys, xs = np.where(alpha > 0.5)
    if not len(xs):
        raise LayoutRejected("empty_matte")
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def person_top(alpha: np.ndarray, face: Face) -> int:
    """Top of the person used for placement: the top of the head, never a hand raised above it.

    Job 28179 (owner 2026-12-17): a raised finger was the highest point of the cut-out, so the head was
    pushed to the bottom of the card. Anything above this line may run into the top margin or off the card.
    """
    by0 = alpha_box(alpha)[1]
    _, fy, _, fh = face.box
    return max(by0, int(fy - HEAD_ABOVE_FACE * fh))


# Share of a face box taken by a hand, phone or arm beside the head before that side counts as occupied. A clear
# turn of the head is only overruled by something large.
OCCUPIED_SIDE, OCCUPIED_SIDE_TURNED = 0.10, 0.30


def _beside_head(alpha: np.ndarray, face: Face) -> tuple[float, float]:
    """Person pixels left and right of the face between eyes and chin, each as a share of the face box."""
    fx, fy, fw, fh = face.box
    h, w = alpha.shape[:2]
    band = alpha[int(np.clip(fy + 0.3 * fh, 0, h)):int(np.clip(fy + 0.95 * fh, 0, h))] > 0.5
    x0, x1 = int(np.clip(fx, 0, w)), int(np.clip(fx + fw, 0, w))
    reach, area = min(int(fw), x0, w - x1), max(1.0, fw * fh)  # same reach on both sides near a photo edge
    return float(band[:, x0 - reach:x0].sum()) / area, float(band[:, x1:x1 + reach].sum()) / area


def choose_side(alpha: np.ndarray, face: Face) -> Side:
    """Choose 'left' or 'right' for the main person; the circle or vehicle goes to the other side.

    The free side of the head decides first: a hand or a phone beside the head must not cover the circle (owner
    2026-12-18, Toto Wolff on the phone). Then the turn of the head, then edge contact.
    """
    _, _, fw, _ = face.box
    turn = 0.0
    if fw > 0.0 and len(face.landmarks) >= 3:
        mean_eye_x = 0.5 * (face.landmarks[0][0] + face.landmarks[1][0])
        turn = (face.landmarks[2][0] - mean_eye_x) / fw
    if fw > 0.0:
        left, right = _beside_head(alpha, face)
        if abs(left - right) > (OCCUPIED_SIDE_TURNED if abs(turn) > 0.06 else OCCUPIED_SIDE):
            return "left" if left > right else "right"
    if turn > 0.06:
        return "left"
    if turn < -0.06:
        return "right"
    touches_left = bool((alpha[:, 0] > 0.5).any())
    touches_right = bool((alpha[:, -1] > 0.5).any())
    if touches_left and not touches_right:
        return "left"
    if touches_right and not touches_left:
        return "right"
    return "left"


def check_face_height(face_center_y: float, canvas_h: int) -> None:
    """Reject a person-led layout whose face sits in the lower half of the card."""
    if face_center_y > MAX_FACE_CENTER_Y * canvas_h:
        raise LayoutRejected("face_too_low")


def _scale_for_body(low: float, high: float, photo_h: int, head_y: float, text_top: float, head_top: float) -> float:
    span = max(1.0, float(photo_h - head_y))
    return float(np.clip((text_top - head_top) / span, low, max(low, high)))


def _warp(im: np.ndarray, s: float, ox: float, oy: float, w: int, h: int, border: int = cv2.BORDER_CONSTANT) -> np.ndarray:
    mat = np.array([[s, 0.0, ox], [0.0, s, oy]], np.float32)
    flags = cv2.INTER_LINEAR if im.ndim == 2 else cv2.INTER_CUBIC
    hi = 1.0 if im.ndim == 2 else 255.0
    return np.clip(cv2.warpAffine(im, mat, (w, h), flags=flags, borderMode=border), 0, hi)


def _scene(photo: np.ndarray, s: float, ox: float, oy: float, w: int, h: int) -> np.ndarray:
    inside = _warp(np.ones(photo.shape[:2], np.float32), s, ox, oy, w, h)
    full = _warp(photo, s, ox, oy, w, h, cv2.BORDER_REPLICATE)
    small = cv2.resize(full, (max(1, w // 20), max(1, h // 20)), interpolation=cv2.INTER_AREA)
    soft = cv2.resize(cv2.GaussianBlur(small, (0, 0), 8), (w, h), interpolation=cv2.INTER_CUBIC)
    edge = cv2.GaussianBlur(cv2.erode(inside, np.ones((25, 25), np.uint8)), (0, 0), 8)
    return blend(soft, full, edge)


def _body_to_bottom(layer: np.ndarray, alpha: np.ndarray, photo_bottom: float, h: int) -> tuple[np.ndarray, np.ndarray]:
    row = int(photo_bottom) - 4
    if row < 0 or row >= h - 1:
        return layer, alpha
    out_layer, out_alpha = layer.copy(), alpha.copy()
    strip = cv2.GaussianBlur(out_layer[max(0, row - 24):row + 1], (0, 0), 10).mean(axis=0)
    out_layer[row:] = strip.astype(np.uint8)[None]
    out_alpha[row:] = out_alpha[row][None]
    return out_layer, out_alpha


def _ring_mask(circle_d: int, radius: float, ss: int = 4) -> np.ndarray:
    big = np.zeros((circle_d * ss, circle_d * ss), np.uint8)
    cv2.circle(big, (circle_d * ss // 2, circle_d * ss // 2), max(1, int(radius * ss)), 255, -1)
    return cv2.resize(big, (circle_d, circle_d), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0


def _whole_circle_crop(second_shape: tuple[int, ...]) -> tuple[int, int, int]:
    """Return the centred full square (min(h, w)) of a source circle without zooming."""
    sh, sw = second_shape[:2]
    side = max(1, min(sh, sw))
    return (sw - side) // 2, (sh - side) // 2, side


def _circle_crop(
    second_shape: tuple[int, ...], face: Face, face_in_circle: float, visible: np.ndarray | None = None,
) -> tuple[int, int, int]:
    """(left, top, side) of the square of the second photo that is shown inside the circle.

    `visible` (circle sized, 0..1) is the part of the circle the main person does not cover. The face then stands in the
    middle of that part, not of the whole circle (owner 2026-12-19). The square may leave the photo on a side where the
    main person covers the missing strip, so `left` can be negative or end beyond the photo.
    """
    fx, fy, fw, fh = face.box
    sh, sw = second_shape[:2]
    side = max(1, min(int(fw / face_in_circle), sw, sh))
    top = int(np.clip(fy - 0.45 * fh - 0.08 * side, 0, sh - side))
    face_x = fx + fw / 2.0
    centred = int(np.clip(face_x - side / 2.0, 0, sw - side))
    if visible is None:
        return centred, top, side
    circle_d = visible.shape[0]
    zoom = circle_d / side
    y0, y1 = (int(np.clip((v - top) * zoom, 0, circle_d)) for v in (fy, fy + fh))
    columns = visible[y0:y1].sum(axis=0)
    if float(columns.sum()) <= 0.0:
        return centred, top, side
    middle = float((columns * (np.arange(circle_d) + 0.5)).sum() / columns.sum())
    covered_left, covered_right = (_covered_columns(visible, from_right=right) / zoom for right in (False, True))
    return int(np.clip(face_x - middle / zoom, -covered_left, sw - side + covered_right)), top, side


def _covered_columns(visible: np.ndarray, *, from_right: bool) -> int:
    """Columns at one edge of the circle that together show next to nothing of the second photo."""
    columns = visible.sum(axis=0)
    total = np.cumsum(columns[::-1] if from_right else columns)
    return int((total <= MAX_VISIBLE_PADDING * float(visible.sum())).sum())


def _hidden_face_share(person: np.ndarray, crop: tuple[int, int, int], face: Face, x0: int, y0: int, fmt: ImageFormat) -> float:
    """Share (0..1) of the face in the circle that the main person, or what they hold, covers."""
    left, top, side = crop
    fx, fy, fw, fh = face.box
    zoom = float(fmt.geometry["circle_diameter"]) / side
    h, w = person.shape[:2]
    ax, bx = (int(np.clip(x0 + (v - left) * zoom, 0, w)) for v in (fx, fx + fw))
    ay, by = (int(np.clip(y0 + (v - top) * zoom, 0, h)) for v in (fy, fy + fh))
    patch = person[ay:by, ax:bx]
    return float(patch.mean()) if patch.size else 1.0


def _circle_layer(canvas: np.ndarray, second: np.ndarray, crop: tuple[int, int, int], x0: int, y0: int, fmt: ImageFormat) -> np.ndarray:
    circle_d = int(fmt.geometry["circle_diameter"])
    rim = float(fmt.geometry["circle_rim"])
    left, top, side = crop
    pad_left, pad_right = max(0, -left), max(0, left + side - second.shape[1])
    square = second[top:top + side, max(0, left):left + side]
    if pad_left or pad_right:
        square = cv2.copyMakeBorder(square, 0, 0, pad_left, pad_right, cv2.BORDER_REPLICATE)
    disc = cv2.resize(square, (circle_d, circle_d), interpolation=cv2.INTER_CUBIC)

    out = canvas.copy()
    roi = out[y0:y0 + circle_d, x0:x0 + circle_d]
    roi = blend(roi, np.full_like(roi, 255), _ring_mask(circle_d, circle_d / 2.0))
    out[y0:y0 + circle_d, x0:x0 + circle_d] = blend(roi, disc, _ring_mask(circle_d, circle_d / 2.0 - rim))
    return out


def _inset_scale(alpha: np.ndarray, main_face: Face, photo_h: int, fmt: ImageFormat) -> tuple[float, tuple[int, int], int]:
    w, _ = fmt.canvas
    g = fmt.geometry
    head_w_inset = [float(v) * w for v in g["head_width_inset"]]
    _, fy, _, fh = main_face.box
    bx0, _, bx1, _ = alpha_box(alpha)
    by0 = person_top(alpha, main_face)
    head_end = max(by0 + 1, int(fy + fh * 0.6))
    cols = np.where((alpha[by0:head_end] > 0.5).any(axis=0))[0]
    head_x0, head_x1 = (int(cols.min()), int(cols.max()) + 1) if len(cols) else (bx0, bx1)
    # A raised arm or hand beside the head is not head (job 28146): never wider than the face allows.
    fx, _, fw, _ = main_face.box
    widest = int(fw * MAX_HEAD_TO_FACE_WIDTH)
    if head_x1 - head_x0 > widest:
        centre = fx + fw / 2.0
        head_x0, head_x1 = max(head_x0, int(centre - widest / 2.0)), min(head_x1, int(centre + widest / 2.0))
    head_span = max(1, head_x1 - head_x0)
    s = _scale_for_body(
        head_w_inset[0] / head_span, head_w_inset[1] / head_span, photo_h, by0, float(g["text_top"]), float(g["head_top"])
    )
    return s, (head_x0, head_x1), by0


def layout_inset(
    main: np.ndarray,
    alpha: np.ndarray,
    main_face: Face,
    second: np.ndarray,
    second_face: Face | None,
    side: Side,
    fmt: ImageFormat,
    *,
    is_whole_circle: bool = False,
    scene_faces: Sequence[Face] = (),
) -> tuple[np.ndarray, dict[str, Any]]:
    """Build the two-person inset composite (main person in front + second photo in circle).

    For a normal circle, centres the face in the part the main person leaves free. For a whole source circle
    (owner 2026-12-21, job 28367), keeps the full centred square without zoom, uses `source_circle_margin` and
    `source_circle_overlap` when present, and checks hidden share across `scene_faces`.
    """
    w, h = fmt.canvas
    g = fmt.geometry
    head_top = float(g["head_top"])
    # The logo stands in the top corner away from the main head, so above the circle on either side.
    circle_top = int(g.get("inset_top", g["second_top"]))
    circle_d = int(g["circle_diameter"])
    raw_margin = g.get("source_circle_margin") if is_whole_circle else None
    circle_margin = int(g["circle_margin"] if raw_margin is None else raw_margin)

    s, (head_x0, head_x1), by0 = _inset_scale(alpha, main_face, main.shape[0], fmt)
    head_span = max(1, head_x1 - head_x0)
    cx = w - circle_margin - circle_d if side == "left" else circle_margin
    raw_overlap = g.get("source_circle_overlap") if is_whole_circle else None
    overlap_cfg = g.get("circle_overlap", DEFAULT_CIRCLE_OVERLAP) if raw_overlap is None else raw_overlap
    small_overlap, big_overlap = (float(v) for v in overlap_cfg)
    overlap = (small_overlap if head_span * s <= 0.46 * w else big_overlap) * circle_d
    # The whole head stays on the card: between the circle it overlaps and the far edge (job 28146, a large profile).
    room = w - circle_margin - circle_d + overlap - float(g.get("head_side_margin", 0.03)) * w
    s = min(s, room / head_span)
    ox = cx + overlap - head_x1 * s if side == "left" else cx + circle_d - overlap - head_x0 * s
    oy = head_top - by0 * s
    check_face_height((main_face.box[1] + main_face.box[3] / 2.0) * s + oy, h)

    base = _scene(main, s, ox, oy, w, h)
    photo_bottom = main.shape[0] * s + oy
    layer, pa = _body_to_bottom(_warp(main, s, ox, oy, w, h, cv2.BORDER_REPLICATE), _warp(alpha, s, ox, oy, w, h), photo_bottom, h)

    if is_whole_circle:
        crop = _whole_circle_crop(second.shape)
    else:
        if second_face is None:
            raise LayoutRejected("no_face")
        free = _ring_mask(circle_d, circle_d / 2.0) * (1.0 - pa[circle_top:circle_top + circle_d, cx:cx + circle_d])
        crop = _circle_crop(second.shape, second_face, float(g["face_in_circle"]), free)
    out = _circle_layer(base, second, crop, cx, circle_top, fmt)

    if is_whole_circle:
        second_hidden = max((_hidden_face_share(pa, crop, f, cx, circle_top, fmt) for f in scene_faces), default=0.0)
    else:
        assert second_face is not None
        second_hidden = _hidden_face_share(pa, crop, second_face, cx, circle_top, fmt)

    disc = np.zeros((h, w), np.float32)
    cv2.circle(disc, (cx + circle_d // 2, circle_top + circle_d // 2), circle_d // 2, 1, -1)
    info: dict[str, Any] = {
        "scale": float(s),
        "head_x": [float(head_x0 * s + ox), float(head_x1 * s + ox)],
        "photo_bottom": float(photo_bottom),
        "circle_covered_pct": 100.0 * float((disc * pa).sum() / max(1.0, float(disc.sum()))),
        "second_face_hidden": second_hidden,
    }
    return blend(out, layer, pa), info


def _outward_shift(
    person: np.ndarray,
    vehicle: np.ndarray,
    chin: int,
    side: Side,
    w: int,
    head_over_vehicle: float,
    head_side_margin: float,
) -> float:
    chin_clamped = max(1, chin)
    head = np.where((person[:chin_clamped] > 0.5).any(axis=0))[0]
    racer = np.where((vehicle[:chin_clamped] > 0.5).any(axis=0))[0]
    if not len(head) or not len(racer):
        return 0.0
    if side == "left":
        hidden, room = float(head.max() - racer.min()), float(head.min())
    else:
        hidden, room = float(racer.max() - head.min()), float(w - 1 - head.max())
    return float(np.clip(hidden - head_over_vehicle, 0.0, max(0.0, room - head_side_margin)))


def _place_vehicle(
    racing: np.ndarray,
    vehicle_alpha: np.ndarray,
    side: Side,
    fmt: ImageFormat,
) -> tuple[np.ndarray, np.ndarray, float, tuple[int, int, int, int]]:
    w, h = fmt.canvas
    g = fmt.geometry
    second_top = float(g["second_top"])
    vehicle_w = float(g["vehicle_width"]) * w
    vehicle_h = float(g["vehicle_height"])
    vehicle_edge = float(g["vehicle_edge"]) * w

    vx0, vy0, vx1, vy1 = alpha_box(vehicle_alpha)
    vs = min(vehicle_w / max(1, vx1 - vx0), vehicle_h / max(1, vy1 - vy0))
    vox = vehicle_edge - vx0 * vs if side == "right" else w - vehicle_edge - vx1 * vs
    voy = second_top - vy0 * vs
    bg = _scene(racing, vs, vox, voy, w, h)
    va_c = _warp(vehicle_alpha, vs, vox, voy, w, h)
    return bg, va_c, vs, (vx0, vy0, vx1, vy1)


def _vehicle_person_scale(alpha: np.ndarray, main_face: Face, photo_h: int, fmt: ImageFormat) -> float:
    w, _ = fmt.canvas
    g = fmt.geometry
    face_w_vehicle = [float(v) * w for v in g["face_width_vehicle"]]
    person_w = [float(v) * w for v in g["person_width"]]
    fw = main_face.box[2]
    bx0, _, bx1, _ = alpha_box(alpha)
    by0 = person_top(alpha, main_face)
    low, high = (min(f / max(1.0, fw), pw / max(1, bx1 - bx0)) for f, pw in zip(face_w_vehicle, person_w))
    return _scale_for_body(low, high, photo_h, by0, float(g["text_top"]), float(g["head_top"]))


def _place_person_for_vehicle(
    main: np.ndarray,
    alpha: np.ndarray,
    main_face: Face,
    va_c: np.ndarray,
    side: Side,
    fmt: ImageFormat,
) -> tuple[np.ndarray, np.ndarray, float, float, float, int]:
    w, h = fmt.canvas
    g = fmt.geometry
    head_top = float(g["head_top"])
    person_w = [float(v) * w for v in g["person_width"]]
    head_over_vehicle = float(g["head_over_vehicle"]) * w
    head_side_margin = float(g["head_side_margin"]) * w

    _, fy, _, fh = main_face.box
    bx0, _, bx1, _ = alpha_box(alpha)
    by0 = person_top(alpha, main_face)
    s = _vehicle_person_scale(alpha, main_face, main.shape[0], fmt)
    off = max(0.0, (bx1 - bx0) * s - person_w[0])
    ox = w - bx1 * s + off if side == "right" else -bx0 * s - off
    oy = head_top - by0 * s

    shift = _outward_shift(
        _warp(alpha, s, ox, oy, w, h),
        va_c,
        int((fy + 0.75 * fh) * s + oy),
        side,
        w,
        head_over_vehicle,
        head_side_margin,
    )
    ox += shift if side == "right" else -shift
    photo_bottom = main.shape[0] * s + oy
    person, pa = _body_to_bottom(_warp(main, s, ox, oy, w, h, cv2.BORDER_REPLICATE), _warp(alpha, s, ox, oy, w, h), photo_bottom, h)
    return person, pa, s, shift, photo_bottom, bx1 - bx0


def layout_vehicle(
    main: np.ndarray,
    alpha: np.ndarray,
    main_face: Face,
    racing: np.ndarray,
    vehicle_alpha: np.ndarray,
    side: Side,
    fmt: ImageFormat,
    vehicle_kind: VehicleKind | None = None,
    *,
    retry: bool = False,
) -> tuple[np.ndarray, dict[str, Any], np.ndarray, np.ndarray]:
    """Build the person + vehicle composite and return canvas mattes for coverage check.

    Cars use the manifest `car` geometry block; `retry` is the smaller placement tried once for hidden cars.
    """
    fmt = replace(fmt, geometry=vehicle_geometry(fmt.geometry, vehicle_kind, retry=retry))
    w, h = fmt.canvas
    second_top = float(fmt.geometry["second_top"])
    out, va_c, vs, (vx0, vy0, vx1, vy1) = _place_vehicle(racing, vehicle_alpha, side, fmt)
    person, pa, s, shift, photo_bottom, body_w = _place_person_for_vehicle(main, alpha, main_face, va_c, side, fmt)

    info: dict[str, Any] = {
        "vehicle_scale": float(vs),
        "vehicle_wh_pct": [100.0 * (vx1 - vx0) * vs / w, 100.0 * (vy1 - vy0) * vs / h],
        "vehicle_bottom": float(second_top + (vy1 - vy0) * vs),
        "vehicle_cut_by_photo": bool(vy1 >= racing.shape[0] - 3),
        "vehicle_covered_pct": 100.0 * float((va_c * pa).sum() / max(1e-6, float(va_c.sum()))),
        "person_scale": float(s),
        "person_shift": float(shift),
        "person_w_pct": 100.0 * body_w * s / w,
        "photo_bottom": float(photo_bottom),
    }
    return blend(out, person, pa), info, va_c, pa


def layout_single_vehicle(photo: np.ndarray, vehicle_alpha: np.ndarray, fmt: ImageFormat) -> tuple[np.ndarray, dict[str, Any]]:
    """Build the single-vehicle layout."""
    w, h = fmt.canvas
    g = fmt.geometry
    head_top = float(g["head_top"])
    text_top = float(g["text_top"])
    side_clear = float(g["single_side_clear"])
    edge_fade = float(g.get("single_edge_fade", DEFAULT_EDGE_FADE))
    cut_tol = float(g.get("single_cut_tolerance", DEFAULT_CUT_TOLERANCE))
    title_start = float(g.get("single_title_start", 0.75)) * h
    short_subject = float(g.get("single_short_subject", 0.60)) * h
    base_gap = float(g.get("single_base_gap", 0.10)) * h
    min_top = float(g.get("single_min_top", 0.03)) * h

    x0, y0, x1, y1 = alpha_box(vehicle_alpha)
    is_cut = y1 >= photo.shape[0] - cut_tol
    lowest = h + edge_fade if is_cut else text_top
    denom_y = max(1.0, float((photo.shape[0] if is_cut else y1) - y0))
    s = min((w - 2.0 * side_clear) / max(1.0, float(x1 - x0)), (lowest - head_top) / denom_y)
    height = (y1 - y0) * s
    top = head_top if height > short_subject else max(min_top, title_start - base_gap - height)
    ox = w / 2.0 - (x0 + x1) / 2.0 * s
    oy = top - y0 * s
    info: dict[str, Any] = {
        "scale": float(s),
        "cut_by_photo": bool(is_cut),
        "subject_wh_pct": [100.0 * (x1 - x0) * s / w, 100.0 * height / h],
        "top": float(top),
        "bottom": float(top + height),
        "photo_bottom": float(photo.shape[0] * s + oy),
    }
    return _scene(photo, s, ox, oy, w, h), info


def _single_person_scale(alpha: np.ndarray, main_face: Face, photo_h: int, fmt: ImageFormat) -> float:
    w, h = fmt.canvas
    g = fmt.geometry
    face_w = [float(v) * w for v in g["single_face_width"]]
    edge_fade = float(g.get("single_edge_fade", DEFAULT_EDGE_FADE))
    fw = main_face.box[2]
    y0 = person_top(alpha, main_face)
    fill = (h + edge_fade - float(g["head_top"])) / max(1.0, float(photo_h - y0))
    if fill * fw > face_w[1]:
        # Even the largest face cannot make this close-up reach the lower edge. The AI has to continue
        # the body anyway, so the person is placed small: room for the text, no giant head.
        return float(g.get("single_short_face_width", g["single_face_width"][0]) * w / max(1.0, fw))
    return float(max(fill, face_w[0] / max(1.0, fw)))


def person_scale(
    kind: LayoutKind,
    alpha: np.ndarray,
    main_face: Face,
    photo_h: int,
    fmt: ImageFormat,
    vehicle_kind: VehicleKind | None = None,
) -> float | None:
    """Scale the layout will apply to the main person photo (None when the kind has no person)."""
    if kind == "inset":
        return _inset_scale(alpha, main_face, photo_h, fmt)[0]
    if kind == "vehicle":
        return _vehicle_person_scale(alpha, main_face, photo_h, replace(fmt, geometry=vehicle_geometry(fmt.geometry, vehicle_kind)))
    if kind == "single_person":
        return _single_person_scale(alpha, main_face, photo_h, fmt)
    return None


def layout_single_person(
    photo: np.ndarray,
    alpha: np.ndarray,
    main_face: Face,
    fmt: ImageFormat,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Build the single-person close-up layout."""
    w, h = fmt.canvas
    g = fmt.geometry
    head_top = float(g["head_top"])

    fx, fy, fw, fh = main_face.box
    y0 = person_top(alpha, main_face)
    s = _single_person_scale(alpha, main_face, photo.shape[0], fmt)
    # In the middle of the card, also when the photo ends a little before the edge: the AI continues that strip.
    spare = MAX_SINGLE_SIDE_STRIP * w
    ox = float(np.clip(w / 2.0 - (fx + fw / 2.0) * s, min(0.0, w - photo.shape[1] * s) - spare, spare))
    oy = head_top - y0 * s
    check_face_height((fy + fh / 2.0) * s + oy, h)
    bottom = photo.shape[0] * s + oy
    out = _scene(photo, s, ox, oy, w, h)
    if bottom < h:
        person, pa = _body_to_bottom(_warp(photo, s, ox, oy, w, h, cv2.BORDER_REPLICATE), _warp(alpha, s, ox, oy, w, h), bottom, h)
        out = blend(out, person, pa)
    info: dict[str, Any] = {
        "scale": float(s),
        "face_w_pct": 100.0 * fw * s / w,
        "face_center_x": float((fx + fw / 2.0) * s + ox),
        "photo_bottom": float(bottom),
    }
    return out, info
