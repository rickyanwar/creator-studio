"""Offline ONNX mattes and YuNet face detections for local layout."""
from __future__ import annotations

from dataclasses import dataclass
import gc
from typing import Sequence

import cv2
import numpy as np
import onnxruntime as ort

from app.services.local_layout.model_files import model_path
from app.services.local_layout.types import LayoutRejected, LocalLayoutError

MAX_PHOTO_SIDE = 2000
MAIN_FACE_MIN_SCORE = 0.6
OTHER_FACE_MIN_SCORE = 0.5
DETECT_SIDE = 640
SMALL_FACE_SIDE = 1280
SMALL_FACE_MAX_WIDTH = 120.0
SMALL_FACE_MIN_SCORE = 0.6
SMALL_FACE_IOU = 0.3
BYSTANDER_IN_MATTE = 0.5
COMPONENT_DILATE = 9


@dataclass(frozen=True)
class Face:
    """Detected face box (x, y, w, h) plus 5 YuNet landmarks and confidence score."""

    box: tuple[float, float, float, float]
    landmarks: tuple[tuple[float, float], ...]
    score: float = 1.0


@dataclass(frozen=True)
class LoadedPhoto:
    """Decoded BGR photo downscaled to fit MAX_PHOTO_SIDE, plus applied scale factor."""

    bgr: np.ndarray
    scale: float = 1.0


def load_photo(path: str, *, max_side: int = MAX_PHOTO_SIDE) -> LoadedPhoto:
    """Read an image from disk and uniformly downscale if its longest side exceeds max_side."""
    bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if bgr is None or bgr.size == 0:
        raise LocalLayoutError(f"cannot read image: {path}")
    h, w = bgr.shape[:2]
    if max(h, w) <= max_side:
        return LoadedPhoto(bgr=bgr, scale=1.0)
    scale = max_side / float(max(h, w))
    dw = max(1, int(round(w * scale)))
    dh = max(1, int(round(h * scale)))
    resized = cv2.resize(bgr, (dw, dh), interpolation=cv2.INTER_AREA)
    return LoadedPhoto(bgr=resized, scale=dw / float(w))


def _ort_session(name: str) -> ort.InferenceSession:
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.enable_cpu_mem_arena = False
    opts.enable_mem_pattern = False
    return ort.InferenceSession(model_path(name), sess_options=opts, providers=["CPUExecutionProvider"])


def person_alpha(bgr: np.ndarray) -> np.ndarray:
    """MODNet portrait matte, 0..1 float32 at image size."""
    h, w = bgr.shape[:2]
    ref = 512
    scale = ref / max(h, w)
    rh = max(32, int(round(h * scale / 32)) * 32)
    rw = max(32, int(round(w * scale / 32)) * 32)
    rgb = cv2.resize(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), (rw, rh), interpolation=cv2.INTER_AREA)
    inp = ((rgb.astype(np.float32) / 255.0) - 0.5) / 0.5
    sess = _ort_session("modnet")
    try:
        out = sess.run(None, {"input": inp.transpose(2, 0, 1)[None]})[0][0, 0]
    finally:
        del sess
        gc.collect()
    return np.clip(cv2.resize(out, (w, h), interpolation=cv2.INTER_LINEAR), 0.0, 1.0).astype(np.float32)


def subject_alpha(bgr: np.ndarray) -> np.ndarray:
    """ISNet general-use salient-object matte (vehicle + rider), 0..1 float32 at image size."""
    h, w = bgr.shape[:2]
    rgb = cv2.resize(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB), (1024, 1024), interpolation=cv2.INTER_LINEAR)
    inp = rgb.astype(np.float32) / max(1.0, float(rgb.max()))
    inp = inp - np.array([0.485, 0.456, 0.406], np.float32)
    sess = _ort_session("isnet")
    try:
        out = sess.run(None, {"input_image": inp.transpose(2, 0, 1)[None]})[0][0, 0]
    finally:
        del sess
        gc.collect()
    lo, hi = float(out.min()), float(out.max())
    norm = (out - lo) / max(1e-6, hi - lo)
    return np.clip(cv2.resize(norm, (w, h), interpolation=cv2.INTER_LINEAR), 0.0, 1.0).astype(np.float32)


def _detect_at(bgr: np.ndarray, longest: int, threshold: float) -> list[tuple[Face, float]]:
    """YuNet on a copy whose longest side is at most `longest` (never upscaled).

    Returns (face mapped back to the input size, face width in the scaled copy).
    """
    h, w = bgr.shape[:2]
    scale = min(1.0, longest / float(max(h, w)))
    img = bgr
    if scale < 1.0:
        img = cv2.resize(bgr, (max(1, int(round(w * scale))), max(1, int(round(h * scale)))), interpolation=cv2.INTER_AREA)
    sx, sy = img.shape[1] / float(w), img.shape[0] / float(h)
    det = cv2.FaceDetectorYN_create(model_path("yunet"), "", (img.shape[1], img.shape[0]), threshold)
    try:
        _, found = det.detect(img)
    finally:
        del det
    if found is None or len(found) == 0:
        return []
    return [
        (
            Face(
                box=(float(r[0]) / sx, float(r[1]) / sy, float(r[2]) / sx, float(r[3]) / sy),
                landmarks=tuple((float(r[i]) / sx, float(r[i + 1]) / sy) for i in range(4, 14, 2)),
                score=float(r[14]),
            ),
            float(r[2]),
        )
        for r in found
    ]


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix = max(0.0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    inter = ix * iy
    return inter / max(1e-9, a[2] * a[3] + b[2] * b[3] - inter)


def _center_inside(inner: tuple[float, float, float, float], outer: tuple[float, float, float, float]) -> bool:
    cx, cy = inner[0] + 0.5 * inner[2], inner[1] + 0.5 * inner[3]
    return outer[0] <= cx <= outer[0] + outer[2] and outer[1] <= cy <= outer[1] + outer[3]


def _same_face(a: Face, b: Face) -> bool:
    return _iou(a.box, b.box) > SMALL_FACE_IOU or _center_inside(a.box, b.box) or _center_inside(b.box, a.box)


def faces_of(bgr: np.ndarray, *, score_threshold: float = OTHER_FACE_MIN_SCORE) -> tuple[Face, ...]:
    """Detect faces with YuNet; faces[0] is the main face (largest with score >= 0.6) when one exists.

    Pass 1 runs on a 640 px copy (large photos produce false faces in microphones and caps).
    Pass 2 runs on a 1280 px copy only to add real small faces: score >= 0.6, width <= 120 px there,
    and not the same face as one of pass 1.
    """
    first = [f for f, _ in _detect_at(bgr, DETECT_SIDE, score_threshold)]
    found = list(first)
    if max(bgr.shape[:2]) > DETECT_SIDE:
        for face, width in _detect_at(bgr, SMALL_FACE_SIDE, SMALL_FACE_MIN_SCORE):
            if width <= SMALL_FACE_MAX_WIDTH and not any(_same_face(face, f) for f in first):
                found.append(face)
    found.sort(key=lambda f: (f.score >= MAIN_FACE_MIN_SCORE, f.box[2] * f.box[3]), reverse=True)
    return tuple(found)


def largest_component(alpha: np.ndarray) -> np.ndarray:
    """Keep only the largest connected region of alpha > 0.5 (dilated 9x9); unchanged when it is the only one."""
    count, labels, stats, _ = cv2.connectedComponentsWithStats((alpha > 0.5).astype(np.uint8))
    if count <= 2:
        return alpha
    keep = 1 + int(stats[1:, cv2.CC_STAT_AREA].argmax())
    near = cv2.dilate((labels == keep).astype(np.uint8), np.ones((COMPONENT_DILATE, COMPONENT_DILATE), np.uint8))
    return alpha * near


def main_person(
    bgr: np.ndarray,
    *,
    alpha: np.ndarray | None = None,
    faces: Sequence[Face] | None = None,
) -> tuple[np.ndarray, Face]:
    """Isolate the largest person's matte by removing adjacent bystanders and disconnected regions."""
    face_list = faces_of(bgr) if faces is None else tuple(faces)
    if not face_list:
        raise LayoutRejected("no_face")
    cleaned = person_alpha(bgr) if alpha is None else alpha.copy()
    main = face_list[0]
    fx, fy, fw, fh = main.box
    h_img, w_img = cleaned.shape[:2]
    for other in face_list[1:]:
        ox, oy, ow, oh = other.box
        if oy > fy + fh:
            continue
        y0 = max(0, int(oy + 0.25 * oh))
        y1 = min(h_img, int(oy + 0.75 * oh))
        x0 = max(0, int(ox + 0.25 * ow))
        x1 = min(w_img, int(ox + 0.75 * ow))
        patch = cleaned[y0:y1, x0:x1]
        if not patch.size or float(patch.mean()) < BYSTANDER_IN_MATTE:
            continue
        cut_y0 = max(0, int(oy - 0.1 * oh))
        if ox > fx:
            cut_x0 = max(0, max(int(fx + fw), int(ox - 0.15 * ow)))
            cleaned[cut_y0:, cut_x0:] = 0
        else:
            cut_x1 = max(0, min(w_img, min(int(fx), int(ox + 1.15 * ow))))
            cleaned[cut_y0:, :cut_x1] = 0
    solid = (cleaned > 0.5).astype(np.uint8)
    n_comp, labels, _, _ = cv2.connectedComponentsWithStats(solid)
    cy = int(np.clip(fy + fh / 2.0, 0, h_img - 1))
    cx = int(np.clip(fx + fw / 2.0, 0, w_img - 1))
    keep = int(labels[cy, cx])
    if n_comp > 1 and keep:
        near = cv2.dilate((labels == keep).astype(np.uint8), np.ones((9, 9), np.uint8))
        cleaned = cleaned * near
    return cleaned, main
