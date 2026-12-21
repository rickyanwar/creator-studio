"""Orchestrate candidate checking, side selection, compositing, and close-up sheets."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Sequence

import cv2
import numpy as np

from app.services.local_layout import checks, closeups, geometry, mattes
from app.services.local_layout.mattes import Face, LoadedPhoto
from app.services.local_layout.types import (
    LayoutKind,
    LayoutRejected,
    LayoutRequest,
    LayoutResult,
    LocalLayoutError,
    Side,
    SourcePhoto,
    VehicleKind,
    is_source_circle,
    source_circle_side,
)

if TYPE_CHECKING:
    from app.services.local_layout.formats import ImageFormat

MAX_MAIN_CANDIDATES = 6
MAX_SECOND_CANDIDATES = 3
MAX_VEHICLE_CANDIDATES = 3


@dataclass(frozen=True)
class _PersonPrep:
    photo: LoadedPhoto
    alpha: np.ndarray
    face: Face


class _PhotoCache:
    """Compute each candidate photo's load, faces, and matte at most once per build_layout call."""

    def __init__(self, kind: LayoutKind, vehicle_kind: VehicleKind | None, fmt: ImageFormat) -> None:
        self._kind = kind
        self._vehicle_kind = vehicle_kind
        self._fmt = fmt
        self._photos: dict[str, LoadedPhoto] = {}
        self._faces: dict[str, tuple[Face, ...]] = {}
        self._person: dict[str, _PersonPrep] = {}
        self._vehicle: dict[str, tuple[LoadedPhoto, np.ndarray]] = {}

    def photo(self, path: str) -> LoadedPhoto:
        if path not in self._photos:
            try:
                self._photos[path] = mattes.load_photo(path)
            except LocalLayoutError as exc:
                raise LayoutRejected("unreadable_photo") from exc
        return self._photos[path]

    def faces(self, path: str) -> tuple[Face, ...]:
        if path not in self._faces:
            loaded = self.photo(path)
            self._faces[path] = mattes.faces_of(loaded.bgr)
        return self._faces[path]

    def release(self, path: str) -> None:
        """Free the pixels and matte of a photo; the detected faces stay."""
        self._photos.pop(path, None)
        self._person.pop(path, None)

    def has_body_room(self, path: str) -> bool:
        """Body below the main face, from face detection only; unreadable photos are rejected later, on use."""
        try:
            return checks.has_body_room(self.faces(path), self.photo(path).bgr.shape[0])
        except LayoutRejected:
            return False

    def person(self, path: str) -> _PersonPrep:
        if path not in self._person:
            try:
                self._person[path] = self._prepare_person(path)
            except LayoutRejected:
                self.release(path)  # a rejected photo is never used again
                raise
        return self._person[path]

    def _prepare_person(self, path: str) -> _PersonPrep:
        loaded = self.photo(path)
        faces = self.faces(path)
        pre_reason = checks.check_main_faces(faces, photo_scale=loaded.scale, photo_bgr=loaded.bgr)
        if pre_reason is not None:
            raise LayoutRejected(pre_reason)
        raw_alpha = mattes.person_alpha(loaded.bgr)
        cleaned, main_face = mattes.main_person(loaded.bgr, alpha=raw_alpha, faces=faces)
        reason = checks.check_person(faces, cleaned, photo_scale=loaded.scale)
        if reason is None:
            reason = self._enlargement_reason(cleaned, main_face, loaded)
        if reason is not None:
            raise LayoutRejected(reason)
        return _PersonPrep(photo=loaded, alpha=cleaned, face=main_face)

    def _enlargement_reason(self, alpha: np.ndarray, face: Face, loaded: LoadedPhoto) -> str | None:
        scale = geometry.person_scale(self._kind, alpha, face, loaded.bgr.shape[0], self._fmt, self._vehicle_kind)
        if scale is None:
            return None
        if checks.is_face_small_in_layout(face, scale, self._fmt.canvas[0], self._kind):
            return "face_small"
        return checks.check_enlargement(scale, loaded.scale, self._kind)

    def inset_second(self, path: str) -> tuple[LoadedPhoto, Face | None]:
        """Load the circle photo; source circles skip face checks because they may show objects, crowds, or small faces."""
        loaded = self.photo(path)
        faces = self.faces(path)
        if is_source_circle(path):
            return loaded, (faces[0] if faces else None)
        reason = checks.check_inset_second(
            faces,
            photo_scale=loaded.scale,
            min_face_px=checks.circle_min_face_px(self._fmt.geometry),
            photo_bgr=loaded.bgr,
        )
        if reason is not None:
            raise LayoutRejected(reason)
        return loaded, faces[0]

    def vehicle(self, path: str) -> tuple[LoadedPhoto, np.ndarray]:
        if path not in self._vehicle:
            loaded = self.photo(path)
            va = mattes.largest_component(mattes.subject_alpha(loaded.bgr))
            reason = checks.check_vehicle(va)
            if reason is not None:
                raise LayoutRejected(reason)
            self._vehicle[path] = (loaded, va)
        return self._vehicle[path]


def _write_outputs(out_dir: str, layout_bgr: np.ndarray, closeups_bgr: np.ndarray) -> tuple[str, str]:
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    layout_path = target / "layout.png"
    closeups_path = target / "closeups.png"
    if not cv2.imwrite(str(layout_path), layout_bgr):
        raise LocalLayoutError(f"failed to write {layout_path}")
    if not cv2.imwrite(str(closeups_path), closeups_bgr):
        raise LocalLayoutError(f"failed to write {closeups_path}")
    return str(layout_path), str(closeups_path)


def _mains_by_body_room(req: LayoutRequest, cache: _PhotoCache) -> Iterator[SourcePhoto]:
    """Main candidates with a body below the face first, then the rest; both in the caller's quality order.

    Lazy: later photos are not even decoded when an earlier one is used, and deferred photos hold no pixels.
    """
    deferred: list[SourcePhoto] = []
    for cand in req.main[:MAX_MAIN_CANDIDATES]:
        if cache.has_body_room(cand.path):
            yield cand
        else:
            cache.release(cand.path)
            deferred.append(cand)
    yield from deferred


def _build_single_person(req: LayoutRequest, fmt: ImageFormat, cache: _PhotoCache, skipped: list[str]) -> LayoutResult:
    for cand in _mains_by_body_room(req, cache):
        try:
            prep = cache.person(cand.path)
            out_bgr, info = geometry.layout_single_person(prep.photo.bgr, prep.alpha, prep.face, fmt)
            sheet = closeups.build_closeups("single_person", prep.photo.bgr, main_face=prep.face)
        except LayoutRejected as exc:
            skipped.append(exc.reason)
            continue
        lp, cp = _write_outputs(req.out_dir, out_bgr, sheet)
        return LayoutResult("single_person", lp, cp, cand, None, None, info, tuple(skipped))
    raise LayoutRejected(skipped[0] if skipped else "no_candidates")


def _build_single_vehicle(req: LayoutRequest, fmt: ImageFormat, cache: _PhotoCache, skipped: list[str]) -> LayoutResult:
    for cand in req.main[:MAX_VEHICLE_CANDIDATES]:
        try:
            loaded, va = cache.vehicle(cand.path)
            out_bgr, info = geometry.layout_single_vehicle(loaded.bgr, va, fmt)
            sheet = closeups.build_closeups("single_vehicle", loaded.bgr, vehicle_alpha=va)
        except LayoutRejected as exc:
            skipped.append(exc.reason)
            continue
        lp, cp = _write_outputs(req.out_dir, out_bgr, sheet)
        return LayoutResult("single_vehicle", lp, cp, cand, None, None, info, tuple(skipped))
    raise LayoutRejected(skipped[0] if skipped else "no_candidates")


def _inset_on_free_side(
    prep: _PersonPrep,
    second: LoadedPhoto,
    second_face: Face | None,
    side: Side,
    fmt: ImageFormat,
    *,
    is_whole_circle: bool = False,
    scene_faces: Sequence[Face] = (),
    circle_side: Side | None = None,
) -> tuple[np.ndarray, dict, Side]:
    """Inset layout on the preferred side; when the main person hides the circle face there, try the other side.

    For a whole source circle with a known side, first place the main person on the opposite side so the circle stays
    where the source had it; when both sides cover more than MAX_HIDDEN_SECOND_FACE, keep the less-hidden side up to
    MAX_HIDDEN_SCENE_FACE (owner 2026-12-21, job 28367).
    """
    first: Side = ("right" if circle_side == "left" else "left") if is_whole_circle and circle_side is not None else side
    other: Side = "right" if first == "left" else "left"
    faces_to_check = scene_faces or ((second_face,) if is_whole_circle and second_face is not None else ())
    attempts: list[tuple[np.ndarray, dict, Side]] = []
    for used in (first, other):
        out_bgr, info = geometry.layout_inset(
            prep.photo.bgr,
            prep.alpha,
            prep.face,
            second.bgr,
            second_face,
            used,
            fmt,
            is_whole_circle=is_whole_circle,
            scene_faces=faces_to_check,
        )
        if info["second_face_hidden"] <= checks.MAX_HIDDEN_SECOND_FACE:
            return out_bgr, info, used
        attempts.append((out_bgr, info, used))
    if is_whole_circle:
        best = min(attempts, key=lambda item: item[1]["second_face_hidden"])
        if best[1]["second_face_hidden"] <= checks.MAX_HIDDEN_SCENE_FACE:
            return best
    raise LayoutRejected("second_face_hidden")


def _build_inset(req: LayoutRequest, fmt: ImageFormat, cache: _PhotoCache, skipped: list[str]) -> LayoutResult:
    for main_c in _mains_by_body_room(req, cache):
        try:
            prep = cache.person(main_c.path)
        except LayoutRejected as exc:
            skipped.append(exc.reason)
            continue
        side = geometry.choose_side(prep.alpha, prep.face)
        for sec_c in req.second[:MAX_SECOND_CANDIDATES]:
            try:
                sec_loaded, sec_face = cache.inset_second(sec_c.path)
                whole_circle = is_source_circle(sec_c.path)
                sec_faces = cache.faces(sec_c.path) if whole_circle else ()
                circle_side = source_circle_side(sec_c.path) if whole_circle else None
                out_bgr, info, used_side = _inset_on_free_side(
                    prep,
                    sec_loaded,
                    sec_face,
                    side,
                    fmt,
                    is_whole_circle=whole_circle,
                    scene_faces=sec_faces,
                    circle_side=circle_side,
                )
                sheet = closeups.build_closeups(
                    "inset",
                    prep.photo.bgr,
                    main_face=prep.face,
                    second_bgr=sec_loaded.bgr,
                    second_face=sec_face,
                    is_whole_circle=whole_circle,
                )
            except LayoutRejected as exc:
                skipped.append(exc.reason)
                continue
            lp, cp = _write_outputs(req.out_dir, out_bgr, sheet)
            return LayoutResult("inset", lp, cp, main_c, sec_c, used_side, info, tuple(skipped))
        del prep  # no second photo fits: this main is never used again
        cache.release(main_c.path)
    raise LayoutRejected(skipped[0] if skipped else "no_candidates")


def _vehicle_layout(
    req: LayoutRequest, prep: _PersonPrep, sec_loaded: LoadedPhoto, va: np.ndarray, side: Side, fmt: ImageFormat
) -> tuple[np.ndarray, dict]:
    """Person + vehicle layout; a car hidden by the person gets one smaller, higher second try."""
    for retry in (False, True):
        out_bgr, info, va_c, pa = geometry.layout_vehicle(
            prep.photo.bgr, prep.alpha, prep.face, sec_loaded.bgr, va, side, fmt, req.vehicle_kind, retry=retry
        )
        hidden_reason = checks.check_vehicle_hidden(va_c, pa)
        if hidden_reason is None:
            return out_bgr, {**info, "car_retry": retry}
        if hidden_reason != "vehicle_hidden" or req.vehicle_kind != "car" or retry:
            raise LayoutRejected(hidden_reason)
    raise LayoutRejected("vehicle_hidden")


def _build_vehicle(req: LayoutRequest, fmt: ImageFormat, cache: _PhotoCache, skipped: list[str]) -> LayoutResult:
    for main_c in _mains_by_body_room(req, cache):
        try:
            prep = cache.person(main_c.path)
        except LayoutRejected as exc:
            skipped.append(exc.reason)
            continue
        side = geometry.choose_side(prep.alpha, prep.face)
        for sec_c in req.second[:MAX_SECOND_CANDIDATES]:
            try:
                sec_loaded, va = cache.vehicle(sec_c.path)
                out_bgr, info = _vehicle_layout(req, prep, sec_loaded, va, side, fmt)
                sheet = closeups.build_closeups("vehicle", prep.photo.bgr, main_face=prep.face, second_bgr=sec_loaded.bgr, vehicle_alpha=va)
            except LayoutRejected as exc:
                skipped.append(exc.reason)
                continue
            lp, cp = _write_outputs(req.out_dir, out_bgr, sheet)
            return LayoutResult("vehicle", lp, cp, main_c, sec_c, side, info, tuple(skipped))
        del prep  # no second photo fits: this main is never used again
        cache.release(main_c.path)
    raise LayoutRejected(skipped[0] if skipped else "no_candidates")


def build_layout(req: LayoutRequest, fmt: ImageFormat) -> LayoutResult:
    """Build layout.png and closeups.png for the first accepted candidate(s), else raise LayoutRejected."""
    if not req.main or (req.kind in ("inset", "vehicle") and not req.second):
        raise LayoutRejected("no_candidates")
    cache = _PhotoCache(req.kind, req.vehicle_kind, fmt)
    skipped: list[str] = []
    if req.kind == "single_person":
        return _build_single_person(req, fmt, cache, skipped)
    if req.kind == "single_vehicle":
        return _build_single_vehicle(req, fmt, cache, skipped)
    if req.kind == "inset":
        return _build_inset(req, fmt, cache, skipped)
    if req.kind == "vehicle":
        return _build_vehicle(req, fmt, cache, skipped)
    raise LocalLayoutError(f"unsupported layout kind: {req.kind}")
