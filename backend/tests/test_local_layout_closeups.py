"""Tests for close-up reference sheets, including whole source-circle panels."""
from __future__ import annotations

import numpy as np
import pytest

from app.services.local_layout import closeups
from app.services.local_layout.mattes import Face
from app.services.local_layout.types import LocalLayoutError


def _face(x: float = 120, y: float = 60, w: float = 120, h: float = 140) -> Face:
    ex = x + 0.5 * w
    return Face(
        box=(x, y, w, h),
        landmarks=((ex - 15, y + 35), (ex + 15, y + 35), (ex, y + 60), (ex - 12, y + 95), (ex + 12, y + 95)),
        score=0.95,
    )


def _sample_inputs() -> tuple[np.ndarray, Face, np.ndarray, Face]:
    main_bgr = np.full((500, 400, 3), (30, 50, 70), dtype=np.uint8)
    main_face = _face(140, 60, 120, 140)

    second_bgr = np.full((300, 300, 3), (60, 60, 60), dtype=np.uint8)
    # Four distinct markers near the four edges so a zoomed face crop misses all four.
    second_bgr[10:30, 135:165] = (0, 0, 255)      # top: red
    second_bgr[270:290, 135:165] = (255, 0, 0)    # bottom: blue
    second_bgr[135:165, 10:30] = (0, 255, 255)    # left: yellow
    second_bgr[135:165, 270:290] = (255, 0, 255)  # right: magenta

    second_face = _face(80, 70, 60, 70)
    second_bgr[70:140, 80:140] = (0, 220, 0)      # face area: green
    return main_bgr, main_face, second_bgr, second_face


def test_inset_closeups_whole_circle_vs_face_square():
    main_bgr, main_face, second_bgr, second_face = _sample_inputs()

    face_sheet = closeups.build_closeups(
        "inset", main_bgr, main_face=main_face, second_bgr=second_bgr, second_face=second_face
    )
    assert face_sheet.shape == (900, 2700, 3)
    face_panel = face_sheet[:, 1800:]
    # Without is_whole_circle, the third panel zooms into the face and drops all four edge markers.
    assert not ((face_panel[:, :, 2] > 200) & (face_panel[:, :, 0] < 40) & (face_panel[:, :, 1] < 40)).any()
    assert not ((face_panel[:, :, 0] > 200) & (face_panel[:, :, 1] < 40) & (face_panel[:, :, 2] < 40)).any()
    assert not ((face_panel[:, :, 1] > 200) & (face_panel[:, :, 2] > 200) & (face_panel[:, :, 0] < 40)).any()
    assert not ((face_panel[:, :, 0] > 200) & (face_panel[:, :, 2] > 200) & (face_panel[:, :, 1] < 40)).any()

    whole_with_none = closeups.build_closeups(
        "inset", main_bgr, main_face=main_face, second_bgr=second_bgr, second_face=None, is_whole_circle=True
    )
    whole_with_face = closeups.build_closeups(
        "inset", main_bgr, main_face=main_face, second_bgr=second_bgr, second_face=second_face, is_whole_circle=True
    )
    assert whole_with_none.shape == (900, 2700, 3)
    assert np.array_equal(whole_with_none, whole_with_face)
    assert np.array_equal(whole_with_none[:, :1800], face_sheet[:, :1800])

    whole_panel = whole_with_none[:, 1800:]
    # All four edge markers remain visible at 900x900 (3x scale of the 300x300 source circle).
    assert tuple(int(v) for v in whole_panel[60, 450]) == pytest.approx((0, 0, 255), abs=5)
    assert tuple(int(v) for v in whole_panel[840, 450]) == pytest.approx((255, 0, 0), abs=5)
    assert tuple(int(v) for v in whole_panel[450, 60]) == pytest.approx((0, 255, 255), abs=5)
    assert tuple(int(v) for v in whole_panel[450, 840]) == pytest.approx((255, 0, 255), abs=5)
    assert tuple(int(v) for v in whole_panel[315, 330]) == pytest.approx((0, 220, 0), abs=5)


def test_inset_closeups_whole_circle_centre_crops_rectangular_image_and_validates_inputs():
    main_bgr, main_face, second_bgr, _ = _sample_inputs()
    wide = np.full((300, 500, 3), (20, 20, 20), dtype=np.uint8)
    wide[:, 100:400] = second_bgr
    # Put bright cyan in the outer wings outside the centred 300x300 square.
    wide[:, :50] = (255, 255, 0)
    wide[:, 450:] = (255, 255, 0)

    sheet = closeups.build_closeups(
        "inset", main_bgr, main_face=main_face, second_bgr=wide, second_face=None, is_whole_circle=True
    )
    assert sheet.shape == (900, 2700, 3)
    panel = sheet[:, 1800:]
    assert not ((panel[:, :, 0] > 200) & (panel[:, :, 1] > 200) & (panel[:, :, 2] < 40)).any()
    assert tuple(int(v) for v in panel[60, 450]) == pytest.approx((0, 0, 255), abs=5)

    with pytest.raises(LocalLayoutError):
        closeups.build_closeups("inset", main_bgr, main_face=main_face, second_bgr=second_bgr, second_face=None)
    with pytest.raises(LocalLayoutError):
        closeups.build_closeups("inset", main_bgr, main_face=None, second_bgr=second_bgr, is_whole_circle=True)
    with pytest.raises(LocalLayoutError):
        closeups.build_closeups("inset", main_bgr, main_face=main_face, second_bgr=None, is_whole_circle=True)
