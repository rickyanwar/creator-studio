"""Tests for placing the source post's whole circle in local_layout (owner 2026-12-21, job 28367)."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from app.services.local_layout import checks, engine, geometry, mattes
from app.services.local_layout.mattes import Face
from app.services.local_layout.types import LayoutRejected, LayoutRequest, SourcePhoto

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "app/assets/image_formats/real_photo_v1/manifest.json"


@dataclass(frozen=True)
class _StandinFormat:
    key: str
    canvas: tuple[int, int]
    geometry: dict
    finish: dict


def _standin_format(*, extra_geometry: dict | None = None, drop_keys: tuple[str, ...] = ()) -> _StandinFormat:
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    geom = {k: v for k, v in raw["geometry"].items() if k not in drop_keys}
    if extra_geometry:
        geom.update(extra_geometry)
    return _StandinFormat(
        key=raw["key"],
        canvas=tuple(raw["canvas"]),
        geometry=geom,
        finish=dict(raw["finish"]),
    )


def _whole_circle_format(*, extra_geometry: dict | None = None) -> _StandinFormat:
    base = {"source_circle_margin": 40, "source_circle_overlap": [0.06, 0.10]}
    if extra_geometry:
        base.update(extra_geometry)
    return _standin_format(extra_geometry=base)


def _fallback_format() -> _StandinFormat:
    return _standin_format(drop_keys=("source_circle_margin", "source_circle_overlap"))


def _stub_face(x: float = 220, y: float = 50, w: float = 150, h: float = 170, turn: float = 0.08) -> Face:
    ex = x + 0.5 * w
    return Face(
        box=(x, y, w, h),
        landmarks=((ex - 20, y + 40), (ex + 20, y + 40), (ex + turn * w, y + 75), (ex - 15, y + 110), (ex + 15, y + 110)),
        score=0.95,
    )


def _stub_person_alpha(bgr: np.ndarray) -> np.ndarray:
    a = np.zeros(bgr.shape[:2], np.float32)
    h, w = bgr.shape[:2]
    a[int(0.08 * h):int(0.95 * h), int(0.30 * w):int(0.70 * w)] = 1.0
    return a


def _write_solid_photo(path: Path, w: int, h: int, color: tuple[int, int, int] = (40, 100, 180)) -> str:
    img = np.full((h, w, 3), color, dtype=np.uint8)
    assert cv2.imwrite(str(path), img)
    return str(path)


def _circle_with_four_markers(side_px: int = 600) -> np.ndarray:
    """Square image with dark background, four colour markers near the diameter ends, and a cyan centre."""
    img = np.full((side_px, side_px, 3), 20, np.uint8)
    mid = side_px // 2
    img[mid - 10:mid + 10, 42:62] = (0, 0, 255)                 # left end: red
    img[mid - 10:mid + 10, side_px - 62:side_px - 42] = (0, 255, 0)  # right end: green
    img[42:62, mid - 10:mid + 10] = (255, 0, 0)                 # top end: blue
    img[side_px - 62:side_px - 42, mid - 10:mid + 10] = (0, 255, 255)  # bottom end: yellow
    img[mid - 30:mid - 10, mid - 10:mid + 10] = (255, 255, 0)   # near face centre: cyan
    return img


def _has_color(patch: np.ndarray, bgr_mask: tuple[bool, bool, bool]) -> bool:
    b, g, r = patch[..., 0], patch[..., 1], patch[..., 2]
    cond = np.ones(patch.shape[:2], dtype=bool)
    for chan, want in zip((b, g, r), bgr_mask):
        cond &= (chan > 200) if want else (chan < 60)
    return bool(cond.any())


@pytest.mark.parametrize("with_face", [True, False])
def test_whole_circle_keeps_all_four_diameter_markers_visible(with_face: bool) -> None:
    fmt = _whole_circle_format()
    main = np.full((800, 600, 3), 40, np.uint8)
    second = _circle_with_four_markers(600)
    second_face = _stub_face(x=240, y=220, w=120, h=140) if with_face else None

    out, info = geometry.layout_inset(
        main, _stub_person_alpha(main), _stub_face(), second, second_face, "left", fmt, is_whole_circle=True
    )

    circle_top = int(fmt.geometry.get("inset_top", fmt.geometry["second_top"]))
    circle_d = int(fmt.geometry["circle_diameter"])
    cx = fmt.canvas[0] - int(fmt.geometry["source_circle_margin"]) - circle_d
    roi = out[circle_top:circle_top + circle_d, cx:cx + circle_d]
    for mask in ((False, False, True), (False, True, False), (True, False, False), (False, True, True)):
        assert _has_color(roi, mask)
    assert info["second_face_hidden"] == 0.0


@pytest.mark.parametrize("shape, out_slices, marker_slices", [
    (
        (480, 640),
        (slice(0, 70), slice(570, 640), True),
        ((slice(230, 250), slice(118, 138)), (slice(230, 250), slice(502, 522)),
         (slice(38, 58), slice(310, 330)), (slice(422, 442), slice(310, 330))),
    ),
    (
        (640, 480),
        (slice(0, 70), slice(570, 640), False),
        ((slice(310, 330), slice(38, 58)), (slice(310, 330), slice(422, 442)),
         (slice(118, 138), slice(230, 250)), (slice(502, 522), slice(230, 250))),
    ),
])
def test_whole_circle_crops_centred_square_from_rectangular_photo(
    shape: tuple[int, int],
    out_slices: tuple[slice, slice, bool],
    marker_slices: tuple[tuple[slice, slice], ...],
) -> None:
    fmt = _whole_circle_format()
    main = np.full((800, 600, 3), 40, np.uint8)
    second = np.full((*shape, 3), 20, np.uint8)
    s0, s1, cols_outside = out_slices
    if cols_outside:
        second[:, s0] = (255, 0, 255)
        second[:, s1] = (255, 0, 255)
    else:
        second[s0, :] = (255, 0, 255)
        second[s1, :] = (255, 0, 255)
    colors = ((0, 0, 255), (0, 255, 0), (255, 0, 0), (0, 255, 255))
    for (ys, xs), color in zip(marker_slices, colors):
        second[ys, xs] = color

    out, _ = geometry.layout_inset(
        main, _stub_person_alpha(main), _stub_face(), second, None, "left", fmt, is_whole_circle=True
    )

    circle_top = int(fmt.geometry.get("inset_top", fmt.geometry["second_top"]))
    circle_d = int(fmt.geometry["circle_diameter"])
    cx = fmt.canvas[0] - int(fmt.geometry["source_circle_margin"]) - circle_d
    roi = out[circle_top:circle_top + circle_d, cx:cx + circle_d]
    for mask in ((False, False, True), (False, True, False), (True, False, False), (False, True, True)):
        assert _has_color(roi, mask)
    assert not _has_color(roi, (True, False, True))


def test_non_whole_circle_keeps_old_circle_crop_zoom(monkeypatch: pytest.MonkeyPatch) -> None:
    fmt_with = _whole_circle_format()
    fmt_plain = _fallback_format()
    main = np.full((800, 600, 3), 40, np.uint8)
    alpha = _stub_person_alpha(main)
    main_face = _stub_face()
    second = _circle_with_four_markers(600)
    second_face = _stub_face(x=240, y=220, w=120, h=140)

    recorded_crops: list[tuple[int, int, int]] = []
    real_circle_crop = geometry._circle_crop

    def _spy_circle_crop(shape, face, face_in_circle, visible=None):
        crop = real_circle_crop(shape, face, face_in_circle, visible)
        recorded_crops.append(crop)
        return crop

    monkeypatch.setattr(geometry, "_circle_crop", _spy_circle_crop)

    out_with, info_with = geometry.layout_inset(main, alpha, main_face, second, second_face, "left", fmt_with, is_whole_circle=False)
    out_plain, info_plain = geometry.layout_inset(main, alpha, main_face, second, second_face, "left", fmt_plain, is_whole_circle=False)

    assert np.array_equal(out_with, out_plain)
    assert info_with == info_plain

    s = info_plain["scale"]
    by0 = geometry.person_top(alpha, main_face)
    ox = info_plain["head_x"][0] - 180 * s
    oy = float(fmt_plain.geometry["head_top"]) - by0 * s
    pa = geometry._warp(alpha, s, ox, oy, *fmt_plain.canvas)
    circle_top = int(fmt_plain.geometry.get("inset_top", fmt_plain.geometry["second_top"]))
    circle_d = int(fmt_plain.geometry["circle_diameter"])
    cx = fmt_plain.canvas[0] - int(fmt_plain.geometry["circle_margin"]) - circle_d
    free = geometry._ring_mask(circle_d, circle_d / 2.0) * (1.0 - pa[circle_top:circle_top + circle_d, cx:cx + circle_d])
    expected_crop = real_circle_crop(second.shape, second_face, float(fmt_plain.geometry["face_in_circle"]), free)

    assert recorded_crops == [expected_crop, expected_crop]
    assert expected_crop[2] == int(120 / float(fmt_plain.geometry["face_in_circle"])) < 600

    roi = out_plain[circle_top:circle_top + circle_d, cx:cx + circle_d]
    assert _has_color(roi, (True, True, False))  # cyan face centre stays visible
    for mask in ((False, False, True), (False, True, False), (True, False, False), (False, True, True)):
        assert not _has_color(roi, mask)  # all four outer diameter markers are zoomed out


@pytest.mark.parametrize("side", ["left", "right"])
def test_whole_circle_margin_and_small_overlap_and_fallback(side: str) -> None:
    fmt_whole = _whole_circle_format()
    fmt_fallback = _fallback_format()
    main = np.full((800, 600, 3), 40, np.uint8)
    alpha = _stub_person_alpha(main)
    main_face = _stub_face()
    second = np.full((600, 600, 3), (0, 0, 250), np.uint8)
    second_face = _stub_face(x=240, y=220, w=120, h=140)
    circle_d = int(fmt_whole.geometry["circle_diameter"])
    circle_top = int(fmt_whole.geometry.get("inset_top", fmt_whole.geometry["second_top"]))
    mid_y = circle_top + circle_d // 2

    out_whole, info_whole = geometry.layout_inset(
        main, alpha, main_face, second, second_face, side, fmt_whole, is_whole_circle=True
    )
    out_fb, info_fb = geometry.layout_inset(
        main, alpha, main_face, second, second_face, side, fmt_fallback, is_whole_circle=True
    )
    out_normal, info_normal = geometry.layout_inset(
        main, alpha, main_face, second, second_face, side, fmt_whole, is_whole_circle=False
    )

    if side == "left":
        assert info_whole["head_x"][1] == pytest.approx(1080 - 40 - circle_d + 0.06 * circle_d)
        assert info_fb["head_x"][1] == pytest.approx(1080 - 85 - circle_d + 0.18 * circle_d)
        assert info_normal["head_x"][1] == pytest.approx(1080 - 85 - circle_d + 0.18 * circle_d)
        assert out_whole[mid_y, 1025, 2] > 200  # inside margin-40 circle (490..1040)
        assert out_fb[mid_y, 1025, 2] < 80      # outside margin-85 circle (445..995)
    else:
        assert info_whole["head_x"][0] == pytest.approx(40 + circle_d - 0.06 * circle_d)
        assert info_fb["head_x"][0] == pytest.approx(85 + circle_d - 0.18 * circle_d)
        assert info_normal["head_x"][0] == pytest.approx(85 + circle_d - 0.18 * circle_d)
        assert out_whole[mid_y, 55, 2] > 200    # inside margin-40 circle (40..590)
        assert out_fb[mid_y, 55, 2] < 80        # outside margin-85 circle (85..635)


def test_whole_circle_big_overlap_room_and_scale_use_chosen_margin() -> None:
    fmt_m40 = _whole_circle_format(extra_geometry={"head_width_inset": [0.50, 0.50]})
    fmt_m100 = _whole_circle_format(extra_geometry={"head_width_inset": [0.50, 0.50], "source_circle_margin": 100})
    fmt_fb = _standin_format(extra_geometry={"head_width_inset": [0.50, 0.50]}, drop_keys=("source_circle_margin", "source_circle_overlap"))

    main = np.full((800, 600, 3), 40, np.uint8)
    alpha = _stub_person_alpha(main)
    main_face = _stub_face()
    second = np.full((600, 600, 3), 120, np.uint8)
    second_face = _stub_face(x=240, y=220, w=120, h=140)
    circle_d = int(fmt_m40.geometry["circle_diameter"])
    side_margin = float(fmt_m40.geometry["head_side_margin"]) * fmt_m40.canvas[0]
    head_span = 240.0

    _, info_40 = geometry.layout_inset(main, alpha, main_face, second, second_face, "left", fmt_m40, is_whole_circle=True)
    _, info_100 = geometry.layout_inset(main, alpha, main_face, second, second_face, "left", fmt_m100, is_whole_circle=True)
    _, info_fb = geometry.layout_inset(main, alpha, main_face, second, second_face, "left", fmt_fb, is_whole_circle=True)

    room_40 = 1080 - 40 - circle_d + 0.10 * circle_d - side_margin
    room_100 = 1080 - 100 - circle_d + 0.10 * circle_d - side_margin
    room_fb = 1080 - 85 - circle_d + 0.22 * circle_d - side_margin

    assert info_40["scale"] == pytest.approx(room_40 / head_span)
    assert info_100["scale"] == pytest.approx(room_100 / head_span)
    assert info_fb["scale"] == pytest.approx(room_fb / head_span)
    assert info_40["head_x"][1] == pytest.approx(1080 - 40 - circle_d + 0.10 * circle_d)
    assert info_100["head_x"][1] == pytest.approx(1080 - 100 - circle_d + 0.10 * circle_d)


def test_whole_circle_hidden_share_is_largest_over_scene_faces_or_zero() -> None:
    fmt = _whole_circle_format()
    main = np.full((800, 600, 3), 40, np.uint8)
    alpha = _stub_person_alpha(main)
    main_face = _stub_face()
    second = np.full((600, 600, 3), 120, np.uint8)

    face_clear = _stub_face(x=350, y=180, w=80, h=90)
    face_half = _stub_face(x=18, y=180, w=36, h=90)
    face_mostly = _stub_face(x=0, y=180, w=40, h=90)

    _, info_none = geometry.layout_inset(
        main, alpha, main_face, second, None, "left", fmt, is_whole_circle=True, scene_faces=()
    )
    assert info_none["second_face_hidden"] == 0.0

    _, info_half = geometry.layout_inset(
        main, alpha, main_face, second, None, "left", fmt, is_whole_circle=True, scene_faces=(face_clear, face_half)
    )
    _, info_most = geometry.layout_inset(
        main, alpha, main_face, second, face_clear, "left", fmt, is_whole_circle=True, scene_faces=(face_clear, face_half, face_mostly)
    )

    s = info_half["scale"]
    ox = info_half["head_x"][0] - 180 * s
    oy = float(fmt.geometry["head_top"]) - geometry.person_top(alpha, main_face) * s
    pa = geometry._warp(alpha, s, ox, oy, *fmt.canvas)
    cx = fmt.canvas[0] - int(fmt.geometry["source_circle_margin"]) - int(fmt.geometry["circle_diameter"])
    circle_top = int(fmt.geometry.get("inset_top", fmt.geometry["second_top"]))
    expected_half = geometry._hidden_face_share(pa, (0, 0, 600), face_half, cx, circle_top, fmt)
    expected_most = geometry._hidden_face_share(pa, (0, 0, 600), face_mostly, cx, circle_top, fmt)
    assert info_half["second_face_hidden"] == pytest.approx(expected_half)
    assert 0.40 <= info_half["second_face_hidden"] <= 0.60
    assert info_most["second_face_hidden"] == pytest.approx(expected_most)
    assert info_most["second_face_hidden"] > 0.80


def test_inset_on_free_side_circle_side_and_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    assert checks.MAX_HIDDEN_SCENE_FACE == 0.6

    prep = SimpleNamespace(photo=SimpleNamespace(bgr=None), alpha=None, face=None)
    second = SimpleNamespace(bgr=None)
    marker_faces = (_stub_face(),)

    def _run(
        hidden: dict[str, float],
        natural_side: str,
        *,
        is_whole_circle: bool,
        circle_side: str | None = None,
    ) -> tuple[str, list[tuple[str, bool, tuple[Face, ...]]]]:
        seen: list[tuple[str, bool, tuple[Face, ...]]] = []

        def _fake_layout(m, a, f, s, sf, side, fmt, *, is_whole_circle=False, scene_faces=()):
            seen.append((side, is_whole_circle, tuple(scene_faces)))
            return side, {"second_face_hidden": hidden[side]}

        monkeypatch.setattr(engine.geometry, "layout_inset", _fake_layout)
        _, _, used = engine._inset_on_free_side(
            prep, second, None, natural_side, None,
            is_whole_circle=is_whole_circle, circle_side=circle_side, scene_faces=marker_faces,
        )
        return used, seen

    # Circle on the left in source -> main person right first; other way round -> main person left first; unknown -> natural.
    used, seen = _run({"right": 0.10, "left": 0.0}, "left", is_whole_circle=True, circle_side="left")
    assert used == "right" and seen == [("right", True, marker_faces)]

    used, seen = _run({"left": 0.10, "right": 0.0}, "right", is_whole_circle=True, circle_side="right")
    assert used == "left" and seen == [("left", True, marker_faces)]

    used, seen = _run({"left": 0.10, "right": 0.0}, "left", is_whole_circle=True, circle_side=None)
    assert used == "left" and seen == [("left", True, marker_faces)]

    used, seen = _run({"right": 0.10, "left": 0.0}, "right", is_whole_circle=True, circle_side=None)
    assert used == "right" and seen == [("right", True, marker_faces)]

    # Preferred side too hidden (> 0.15), other side clear (<= 0.15) -> moves to other side.
    used, seen = _run({"right": 0.25, "left": 0.05}, "left", is_whole_circle=True, circle_side="left")
    assert used == "left" and [s[0] for s in seen] == ["right", "left"]

    # Both sides > 0.15 for a whole circle: chooses the side hiding less, up to MAX_HIDDEN_SCENE_FACE (0.6).
    assert _run({"right": 0.45, "left": 0.25}, "left", is_whole_circle=True, circle_side="left")[0] == "left"
    assert _run({"right": 0.25, "left": 0.45}, "left", is_whole_circle=True, circle_side="left")[0] == "right"
    assert _run({"right": 0.75, "left": 0.55}, "left", is_whole_circle=True, circle_side="left")[0] == "left"
    assert _run({"right": 0.60, "left": 0.80}, "left", is_whole_circle=True, circle_side="left")[0] == "right"

    # Above 0.6 on both sides -> LayoutRejected.
    with pytest.raises(LayoutRejected):
        _run({"right": 0.61, "left": 0.70}, "left", is_whole_circle=True, circle_side="left")

    # Non-whole circle stays on the old 0.15 threshold and ignores circle_side.
    with pytest.raises(LayoutRejected, match="second_face_hidden"):
        _run({"left": 0.25, "right": 0.35}, "left", is_whole_circle=False)
    used, seen = _run({"left": 0.05, "right": 0.0}, "left", is_whole_circle=False, circle_side="left")
    assert used == "left" and seen == [("left", False, marker_faces)]


@pytest.mark.parametrize("case, faces, brightness, expected_reason", [
    ("no_face", (), 180, "no_face"),
    ("dark_face", (_stub_face(x=200, y=150, w=120, h=140),), 25, "face_dark"),
    ("tiny_faces", (_stub_face(x=120, y=150, w=20, h=24), _stub_face(x=320, y=180, w=16, h=20)), 180, "face_too_small"),
    ("several_people", (_stub_face(x=80, y=120, w=120, h=140), _stub_face(x=300, y=120, w=115, h=135)), 180, "several_people"),
])
def test_inset_second_accepts_hard_photos_only_when_source_circle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    faces: tuple[Face, ...],
    brightness: int,
    expected_reason: str,
) -> None:
    fmt = _whole_circle_format()
    circle_path = _write_solid_photo(tmp_path / f"c2l_{case}_1.jpg", 500, 500, (brightness, brightness, brightness))
    gallery_path = _write_solid_photo(tmp_path / f"gallery_{case}.jpg", 500, 500, (brightness, brightness, brightness))
    monkeypatch.setattr(mattes, "faces_of", lambda bgr, **kw: faces)

    cache = engine._PhotoCache("inset", None, fmt)
    loaded, face = cache.inset_second(circle_path)
    assert loaded.bgr.shape[:2] == (500, 500)
    assert face == (faces[0] if faces else None)

    with pytest.raises(LayoutRejected, match=expected_reason):
        cache.inset_second(gallery_path)


def test_inset_second_rejects_unreadable_source_circle(tmp_path: Path) -> None:
    fmt = _whole_circle_format()
    cache = engine._PhotoCache("inset", None, fmt)

    missing = str(tmp_path / "c2l_missing_1.jpg")
    corrupt = tmp_path / "c2r_corrupt_1.jpg"
    corrupt.write_bytes(b"not-an-image")

    for bad_path in (missing, str(corrupt)):
        with pytest.raises(LayoutRejected, match="unreadable_photo"):
            cache.inset_second(bad_path)


def test_build_layout_source_circle_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fmt = _whole_circle_format()
    main_left_turn = _write_solid_photo(tmp_path / "main_left.jpg", 600, 800, (140, 140, 140))
    main_right_turn = _write_solid_photo(tmp_path / "main_right.jpg", 601, 800, (140, 140, 140))
    c2l_path = _write_solid_photo(tmp_path / "c2l_aaa_bbb.jpg", 500, 500, (180, 180, 180))
    c2r_path = _write_solid_photo(tmp_path / "c2r_aaa_bbb.jpg", 500, 500, (180, 180, 180))
    c2_path = _write_solid_photo(tmp_path / "c2_aaa_bbb.jpg", 500, 500, (180, 180, 180))
    c2_nofaces = _write_solid_photo(tmp_path / "c2l_nofaces_1.jpg", 502, 502, (180, 180, 180))
    gallery_nofaces = _write_solid_photo(tmp_path / "gallery_nofaces.jpg", 502, 502, (180, 180, 180))
    c2_dark = _write_solid_photo(tmp_path / "c2r_dark_1.jpg", 504, 504, (25, 25, 25))
    c2_tiny = _write_solid_photo(tmp_path / "c2l_tiny_1.jpg", 506, 506, (180, 180, 180))
    c2_group = _write_solid_photo(tmp_path / "c2_group_1.jpg", 508, 508, (180, 180, 180))

    def _faces(bgr: np.ndarray, **kw: object) -> tuple[Face, ...]:
        h, w = bgr.shape[:2]
        if (h, w) == (800, 600):
            return (_stub_face(turn=0.08),)
        if (h, w) == (800, 601):
            return (_stub_face(turn=-0.08),)
        if (h, w) == (502, 502):
            return ()
        if (h, w) == (506, 506):
            return (_stub_face(x=220, y=220, w=20, h=24),)
        if (h, w) == (508, 508):
            return (_stub_face(x=180, y=180, w=110, h=130), _stub_face(x=310, y=180, w=105, h=125))
        return (_stub_face(x=190, y=180, w=120, h=140),)

    monkeypatch.setattr(mattes, "faces_of", _faces)
    monkeypatch.setattr(mattes, "person_alpha", _stub_person_alpha)

    # c2l_ puts the circle on the left (main person right) even when main turns for natural left.
    res_l = engine.build_layout(
        LayoutRequest("inset", (SourcePhoto(main_left_turn),), (SourcePhoto(c2l_path),), None, fmt.key, str(tmp_path / "out_l")), fmt
    )
    assert res_l.side == "right"

    # c2r_ puts the circle on the right (main person left) even when main turns for natural right.
    res_r = engine.build_layout(
        LayoutRequest("inset", (SourcePhoto(main_right_turn),), (SourcePhoto(c2r_path),), None, fmt.key, str(tmp_path / "out_r")), fmt
    )
    assert res_r.side == "left"

    # c2_ keeps the main person's natural side.
    res_ur = engine.build_layout(
        LayoutRequest("inset", (SourcePhoto(main_right_turn),), (SourcePhoto(c2_path),), None, fmt.key, str(tmp_path / "out_ur")), fmt
    )
    assert res_ur.side == "right"

    res_ul = engine.build_layout(
        LayoutRequest("inset", (SourcePhoto(main_left_turn),), (SourcePhoto(c2_path),), None, fmt.key, str(tmp_path / "out_ul")), fmt
    )
    assert res_ul.side == "left"

    # Hard circle photos succeed when named as source circles; gallery photo without face is rejected.
    for idx, sec_path in enumerate((c2_nofaces, c2_dark, c2_tiny, c2_group)):
        res = engine.build_layout(
            LayoutRequest("inset", (SourcePhoto(main_left_turn),), (SourcePhoto(sec_path),), None, fmt.key, str(tmp_path / f"hard_{idx}")), fmt
        )
        assert res.second == SourcePhoto(sec_path)
        assert cv2.imread(res.closeups_path).shape == (900, 2700, 3)

    with pytest.raises(LayoutRejected, match="no_face"):
        engine.build_layout(
            LayoutRequest("inset", (SourcePhoto(main_left_turn),), (SourcePhoto(gallery_nofaces),), None, fmt.key, str(tmp_path / "bad_gal")), fmt
        )

    with pytest.raises(LayoutRejected, match="unreadable_photo"):
        engine.build_layout(
            LayoutRequest("inset", (SourcePhoto(main_left_turn),), (SourcePhoto(str(tmp_path / "c2l_missing.jpg")),), None, fmt.key, str(tmp_path / "bad_miss")), fmt
        )
