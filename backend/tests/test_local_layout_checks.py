"""Tests for local_layout.checks, mattes.main_person, and automatic side selection."""
from __future__ import annotations

import os
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services.local_layout import checks, geometry, mattes
from app.services.local_layout.mattes import Face


def _face(x: float, y: float, w: float, h: float, *, turn: float = 0.0, score: float = 0.9) -> Face:
    eye_mid_x = x + 0.5 * w
    nose_x = eye_mid_x + turn * w
    landmarks = (
        (eye_mid_x - 0.18 * w, y + 0.35 * h),
        (eye_mid_x + 0.18 * w, y + 0.35 * h),
        (nose_x, y + 0.55 * h),
        (eye_mid_x - 0.15 * w, y + 0.78 * h),
        (eye_mid_x + 0.15 * w, y + 0.78 * h),
    )
    return Face(box=(x, y, w, h), landmarks=landmarks, score=score)


def _person_alpha(shape: tuple[int, int] = (400, 400)) -> np.ndarray:
    alpha = np.zeros(shape, np.float32)
    alpha[40:380, 120:280] = 1.0
    return alpha


def test_check_person_no_face_and_face_too_small() -> None:
    alpha = _person_alpha()
    assert checks.check_person((), alpha) == "no_face"
    assert checks.check_person((_face(150, 50, 100, 120, score=0.55),), alpha) == "no_face"
    small = (_face(150, 50, 59, 70),)
    assert checks.check_person(small, alpha, photo_scale=1.0) == "face_too_small"
    # Downscaled image where original face width was 40 / 0.5 = 80 px -> accepted.
    assert checks.check_person((_face(150, 50, 40, 50),), alpha, photo_scale=0.5) is None
    # Downscaled image where original face width was 25 / 0.5 = 50 px -> rejected.
    assert checks.check_person((_face(150, 50, 25, 35),), alpha, photo_scale=0.5) == "face_too_small"


def test_check_person_other_face_filters_and_touch_rules() -> None:
    main = _face(150, 50, 100, 120)
    alpha = _person_alpha()

    # Low score, below chin, or narrow (< 0.35 * main_w) are ignored even if overlapping/inside.
    ignored = [
        _face(160, 60, 80, 90, score=0.25),
        _face(160, 60, 80, 90, score=0.45),
        _face(160, 175, 50, 50, score=0.9),
        _face(160, 60, 34, 40, score=0.9),
    ]
    for other in ignored:
        assert checks.check_person((main, other), alpha) is None

    # Widened by 15% overlaps main box -> rejected.
    overlap_other = _face(245, 60, 60, 75, score=0.8)
    assert checks.check_person((main, overlap_other), alpha) == "face_touches_other_person"

    # Non-overlapping box, >= 25% inside cleaned matte -> rejected.
    inside_alpha = alpha.copy()
    inside_alpha[50:150, 30:100] = 1.0
    matte_other = _face(30, 50, 55, 70, score=0.8)
    assert checks.check_person((main, matte_other), inside_alpha) == "face_touches_other_person"

    # Non-overlapping box, outside cleaned matte -> accepted.
    assert checks.check_person((main, matte_other), alpha) is None


def test_check_person_body_cut_and_vehicle_checks() -> None:
    main = _face(150, 50, 100, 120)
    alpha = _person_alpha()
    assert checks.check_person((main,), alpha) is None

    narrow_chin = np.zeros((400, 400), np.float32)
    narrow_chin[50:170, 150:250] = 1.0
    narrow_chin[170:300, 180:220] = 1.0  # width 40 < 0.8 * 100
    assert checks.check_person((main,), narrow_chin) == "body_cut"

    at_bottom = _face(150, 290, 100, 120)
    assert checks.check_person((at_bottom,), _person_alpha((400, 400))) == "body_cut"

    va = np.zeros((200, 200), np.float32)
    va[10:20, 10:20] = 1.0  # 0.25% < 4%
    assert checks.check_vehicle(va) == "vehicle_not_found"
    va[20:100, 20:100] = 1.0  # > 16%
    assert checks.check_vehicle(va) is None

    va_c = np.zeros((100, 100), np.float32)
    va_c[:, :50] = 1.0
    pa = np.zeros((100, 100), np.float32)
    pa[:, :24] = 1.0  # 48% > 45%
    assert checks.check_vehicle_hidden(va_c, pa) == "vehicle_hidden"
    pa[:, :] = 0.0
    pa[:, :20] = 1.0  # 40% <= 45%
    assert checks.check_vehicle_hidden(va_c, pa) is None


def test_main_person_does_not_mutate_input_and_choose_side_rules() -> None:
    alpha = np.zeros((300, 400), np.float32)
    alpha[30:280, 140:260] = 1.0
    alpha[40:260, 290:360] = 1.0
    orig = alpha.copy()
    bgr = np.zeros((300, 400, 3), np.uint8)
    main = _face(150, 40, 80, 100, turn=0.0)
    bystander = _face(295, 50, 60, 80, score=0.8)

    cleaned, kept = mattes.main_person(bgr, alpha=alpha, faces=(main, bystander))
    assert np.array_equal(alpha, orig)
    assert kept == main
    assert float(cleaned[60:120, 300:350].mean()) == 0.0

    # Automatic side selection: turn > 0.06 -> left, turn < -0.06 -> right
    edge_left = np.zeros((100, 100), np.float32)
    edge_left[:, 0:40] = 1.0
    edge_right = np.zeros((100, 100), np.float32)
    edge_right[:, 60:100] = 1.0
    edge_both = np.ones((100, 100), np.float32)
    edge_none = np.zeros((100, 100), np.float32)
    edge_none[:, 20:60] = 1.0   # the head itself, nothing beside it

    assert geometry.choose_side(edge_none, _face(20, 10, 40, 40, turn=0.08)) == "left"
    assert geometry.choose_side(edge_none, _face(20, 10, 40, 40, turn=-0.08)) == "right"
    assert geometry.choose_side(edge_left, _face(20, 10, 40, 40, turn=0.0)) == "left"
    assert geometry.choose_side(edge_right, _face(20, 10, 40, 40, turn=0.0)) == "right"
    assert geometry.choose_side(edge_both, _face(20, 10, 40, 40, turn=0.0)) == "left"
    assert geometry.choose_side(edge_none, _face(20, 10, 40, 40, turn=0.0)) == "left"


@pytest.mark.skipif(
    not (os.getenv("LOCAL_LAYOUT_SAMPLES") and os.getenv("LOCAL_LAYOUT_MODELS_DIR")),
    reason="LOCAL_LAYOUT_SAMPLES and LOCAL_LAYOUT_MODELS_DIR required",
)
def test_sample_several_people_neighbour_rejection() -> None:
    photo = Path("/Users/rickyanwar/Developments/Content Creator/Prompt motorsport/test sources/5/gettyimages-2307726318-612x612.jpg")
    loaded = mattes.load_photo(str(photo))
    faces = mattes.faces_of(loaded.bgr)
    cleaned, _ = mattes.main_person(loaded.bgr, faces=faces)
    assert checks.check_person(faces, cleaned, photo_scale=loaded.scale) == "several_people"


def test_several_people_main_and_circle_thresholds() -> None:
    main = _face(150, 50, 100, 120)
    alpha = _person_alpha()
    far = lambda w, score: _face(10, 300, w, w * 1.2, score=score)  # noqa: E731 - below the chin, no touching

    assert checks.check_person((main, far(57, 0.7)), alpha) == "several_people"
    assert checks.check_person((main, far(56, 0.7)), alpha) is None
    assert checks.check_person((main, far(80, 0.55)), alpha) is None

    assert checks.check_inset_second((main, far(83, 0.9))) is None
    assert checks.check_inset_second((main, far(85, 0.9))) == "several_people"
    assert checks.check_inset_second((main, far(85, 0.55))) is None
    assert checks.check_inset_second((_face(1, 1, 50, 60, score=0.5),)) == "no_face"


def test_circle_face_too_small_and_enlargement_limits() -> None:
    geometry_cfg = {"face_in_circle": 0.27, "circle_diameter": 540}
    assert checks.circle_min_face_px(geometry_cfg) == pytest.approx(0.27 * 540 / 3.2)
    face = (_face(0, 0, 45, 50),)
    assert checks.check_inset_second(face, photo_scale=1.0, min_face_px=45.6) == "face_too_small"
    assert checks.check_inset_second(face, photo_scale=0.5, min_face_px=30.0) is None
    # Enlargement is relative to the ORIGINAL file: loaded scale 0.8 of it, layout scale 4.0 -> 3.2x.
    assert checks.check_enlargement(4.0, 0.8, "vehicle") is None
    assert checks.check_enlargement(4.01, 0.8, "single_person") == "face_too_small"
    assert checks.check_enlargement(3.85, 1.0, "inset") is None
    assert checks.check_enlargement(3.95, 1.0, "inset") == "face_too_small"


def test_matte_unclean_when_box_is_wider_than_limit() -> None:
    main = _face(200, 50, 100, 120)
    ok = np.zeros((400, 700), np.float32)
    ok[40:380, 200:200 + 440] = 1.0  # 4.4 face widths
    assert checks.check_person((main,), ok) is None
    wide = ok.copy()
    wide[250:380, 100:100 + 480 + 100] = 1.0  # 5.8 face widths incl. a sofa
    assert checks.check_person((main,), wide) == "matte_unclean"


def _fake_yunet(monkeypatch: pytest.MonkeyPatch, rows_by_width: dict[int, list[tuple[float, ...]]]) -> list[int]:
    """Fake YuNet: returns (x, y, w, h, score) rows defined per input width; records the widths it was run on."""
    seen: list[int] = []

    class _Det:
        def __init__(self, size: tuple[int, int], thr: float) -> None:
            self._thr = thr

        def detect(self, img: np.ndarray):
            seen.append(img.shape[1])
            rows = [r for r in rows_by_width.get(img.shape[1], []) if r[4] >= self._thr]
            if not rows:
                return 1, None
            out = np.zeros((len(rows), 15), np.float32)
            for i, (x, y, w, h, score) in enumerate(rows):
                out[i, :4] = (x, y, w, h)
                out[i, 4:14] = [x + 0.3 * w, y + 0.4 * h, x + 0.7 * w, y + 0.4 * h, x + 0.5 * w, y + 0.6 * h,
                                x + 0.3 * w, y + 0.8 * h, x + 0.7 * w, y + 0.8 * h]
                out[i, 14] = score
            return 1, out

    monkeypatch.setattr(cv2, "FaceDetectorYN_create", lambda model, cfg, size, thr: _Det(size, thr))
    monkeypatch.setattr(mattes, "model_path", lambda name: "yunet.onnx")
    return seen


def test_faces_of_runs_on_640_copy_and_adds_only_real_small_faces(monkeypatch: pytest.MonkeyPatch) -> None:
    # Photo 2000x1000. Pass 1 (640 wide): the real face plus a weak cap at 0.45 that must not survive 0.5.
    # Pass 2 (1280 wide): same face again, a small real face and a small low-score one (0.55 < 0.6).
    seen = _fake_yunet(monkeypatch, {
        640: [(250.0, 60.0, 90.0, 110.0, 0.93), (20.0, 20.0, 50.0, 50.0, 0.45)],
        1280: [(500.0, 120.0, 180.0, 220.0, 0.9), (900.0, 300.0, 60.0, 70.0, 0.7), (100.0, 100.0, 60.0, 60.0, 0.55),
               (1000.0, 500.0, 130.0, 150.0, 0.8)],
    })
    bgr = np.zeros((1000, 2000, 3), np.uint8)
    faces = mattes.faces_of(bgr)
    assert sorted(seen) == [640, 1280]
    assert len(faces) == 2
    main, small = faces
    assert main.box == pytest.approx((250 * 3.125, 60 * 3.125, 90 * 3.125, 110 * 3.125))
    assert main.landmarks[2] == pytest.approx(((250 + 45) * 3.125, (60 + 66) * 3.125))
    assert small.box == pytest.approx((900 * 2000 / 1280, 300 * 2000 / 1280, 60 * 2000 / 1280, 70 * 2000 / 1280))
    assert small.score == pytest.approx(0.7)


def test_faces_of_small_photo_single_pass_and_main_is_largest_real_face(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _fake_yunet(monkeypatch, {500: [(10.0, 10.0, 200.0, 240.0, 0.55), (300.0, 50.0, 80.0, 90.0, 0.9)]})
    faces = mattes.faces_of(np.zeros((300, 500, 3), np.uint8))
    assert seen == [500]  # never upscaled, no second pass
    assert faces[0].score == pytest.approx(0.9)  # a larger face under 0.6 does not become the main face
    assert faces[1].box[2] == pytest.approx(200.0)


def test_largest_component_drops_second_vehicle_and_keeps_single() -> None:
    alpha = np.zeros((100, 200), np.float32)
    alpha[10:60, 10:90] = 1.0
    alpha[20:50, 120:160] = 1.0
    kept = mattes.largest_component(alpha)
    assert float(kept[20:50, 120:160].max()) == 0.0
    assert float(kept[10:60, 10:90].min()) == 1.0
    single = alpha.copy()
    single[20:50, 120:160] = 0.0
    assert mattes.largest_component(single) is single


def test_body_room_is_measured_in_face_heights() -> None:
    face = _face(100, 50, 80, 100)
    assert checks.body_room(face, 300) == pytest.approx(1.5)
    assert checks.body_room(face, 162) == pytest.approx(0.12)
    assert checks.body_room(face, 140) == pytest.approx(-0.1)

    limit = int(150 + 100 * checks.MIN_BODY_ROOM)
    assert checks.has_body_room((face,), limit) is True
    assert checks.has_body_room((face,), limit - 1) is False
    assert checks.has_body_room((), 1000) is False
    assert checks.has_body_room((_face(100, 50, 80, 100, score=0.55),), 1000) is False


def _lit_photo(face_value: int, highlight: int | None = None) -> np.ndarray:
    """Bright surroundings, a flat face and an optional highlight on 15% of the inner face."""
    photo = np.full((300, 300, 3), 240, np.uint8)
    photo[100:200, 100:200] = face_value
    if highlight is not None:
        photo[115:185, 115:126] = highlight
    return photo


def test_face_dark_needs_one_lit_part_and_ignores_the_surroundings() -> None:
    face = (_face(100, 100, 100, 100),)
    assert checks.face_light(_lit_photo(31), face[0]) == pytest.approx(31, abs=0.5)
    # Dark skin with a normal highlight passes: the average of the face is not what counts.
    assert checks.face_light(_lit_photo(45, 150), face[0]) == pytest.approx(150, abs=0.5)

    for check in (checks.check_main_faces, checks.check_inset_second):
        assert check(face, photo_bgr=_lit_photo(31)) == "face_dark"
        assert check(face, photo_bgr=_lit_photo(59)) == "face_dark"
        assert check(face, photo_bgr=_lit_photo(61)) is None
        assert check(face, photo_bgr=_lit_photo(45, 150)) is None
        assert check(face) is None  # without pixels the check is off
    assert checks.check_main_faces((_face(100, 100, 50, 50),), photo_bgr=_lit_photo(31)) == "face_too_small"


def test_face_light_weighs_channels_and_handles_a_box_outside_the_photo() -> None:
    green = np.zeros((300, 300, 3), np.uint8)
    green[..., 1] = 200
    assert checks.face_light(green, _face(100, 100, 100, 100)) == pytest.approx(0.587 * 200, abs=0.5)
    assert checks.face_light(green, _face(-50, -50, 100, 100)) == pytest.approx(0.587 * 200, abs=0.5)
    assert checks.face_light(green, _face(400, 400, 50, 50)) == 0.0


def test_small_face_in_layout_only_matters_for_person_led_layouts():
    face = _face(100, 100, 100, 130)
    assert checks.is_face_small_in_layout(face, 1.3, 1080, "inset") is True
    assert checks.is_face_small_in_layout(face, 1.3, 1080, "single_person") is True
    assert checks.is_face_small_in_layout(face, 1.7, 1080, "inset") is False
    assert checks.is_face_small_in_layout(face, 1.3, 1080, "vehicle") is False


def test_source_circle_constant_leaves_normal_inset_checks_strict() -> None:
    assert checks.MAX_HIDDEN_SECOND_FACE == pytest.approx(0.15)
    assert checks.MAX_HIDDEN_SCENE_FACE == pytest.approx(0.6)
    assert checks.check_inset_second(()) == "no_face"
    assert checks.check_inset_second((_face(100, 100, 100, 100),), photo_bgr=_lit_photo(30)) == "face_dark"
    assert checks.check_inset_second((_face(100, 100, 20, 24),), min_face_px=40.0) == "face_too_small"
