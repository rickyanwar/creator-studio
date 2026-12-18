"""Head-based placement of the main person (job 28179, owner 2026-12-17)."""
import numpy as np
import pytest

from app.services.local_layout import formats, geometry
from app.services.local_layout.mattes import Face
from app.services.local_layout.types import LayoutRejected

FACE = Face(box=(420.0, 500.0, 160.0, 200.0), landmarks=((470.0, 580.0), (530.0, 580.0), (500.0, 620.0)))


def _photo_with_raised_hand(hand: bool):
    photo = np.full((1250, 1000, 3), 90, np.uint8)
    alpha = np.zeros((1250, 1000), np.float32)
    alpha[380:1250, 300:700] = 1.0            # head and body: the hair starts 0.6 face heights above the box
    if hand:
        alpha[40:370, 640:700] = 1.0          # a finger pointing up, far above the head
    return photo, alpha


def test_person_top_ignores_a_hand_above_the_head():
    _, with_hand = _photo_with_raised_hand(True)
    _, without = _photo_with_raised_hand(False)
    assert geometry.person_top(with_hand, FACE) == geometry.person_top(without, FACE) == 380


def test_raised_hand_no_longer_pushes_the_face_down():
    fmt = formats.get_format("real_photo_v1")
    w, h = fmt.canvas
    centres = []
    for hand in (False, True):
        photo, alpha = _photo_with_raised_hand(hand)
        _, info = geometry.layout_single_person(photo, alpha, FACE, fmt)
        centres.append((FACE.box[1] + FACE.box[3] / 2) * info["scale"] + (info["photo_bottom"] - 1250 * info["scale"]))
    assert centres[0] == pytest.approx(centres[1])
    assert centres[1] < geometry.MAX_FACE_CENTER_Y * h


def test_inset_main_uses_the_head_too():
    fmt = formats.get_format("real_photo_v1")
    s_hand, _, top_hand = geometry._inset_scale(_photo_with_raised_hand(True)[1], FACE, 1250, fmt)
    s_plain, _, top_plain = geometry._inset_scale(_photo_with_raised_hand(False)[1], FACE, 1250, fmt)
    assert (s_hand, top_hand) == (s_plain, top_plain)


def test_face_in_the_lower_half_is_rejected():
    with pytest.raises(LayoutRejected, match="face_too_low"):
        geometry.check_face_height(0.6 * 1350, 1350)
    geometry.check_face_height(0.4 * 1350, 1350)


@pytest.mark.parametrize("nose_x, occupied, expected", [
    (500, "right", "right"),    # faces the camera, phone at the right ear: circle left (Toto Wolff)
    (500, "left", "left"),
    (500, None, "left"),        # nothing beside the head: unchanged default
    (540, "right", "right"),    # a raised arm overrules a turned head
    (540, None, "left"),
    (460, None, "right"),
])
def test_circle_goes_to_the_free_side_of_the_head(nose_x, occupied, expected):
    from app.services.local_layout.geometry import choose_side
    from app.services.local_layout.mattes import Face

    alpha = np.zeros((1200, 1000), np.float32)
    alpha[200:600, 350:650] = 1.0           # head
    alpha[600:, :] = 1.0                    # shoulders touch both edges
    if occupied == "right":
        alpha[330:600, 650:800] = 1.0
    elif occupied == "left":
        alpha[330:600, 200:350] = 1.0
    face = Face(box=(360, 260, 280, 340), landmarks=((430, 380), (570, 380), (nose_x, 450), (450, 520), (550, 520)), score=0.9)
    assert choose_side(alpha, face) == expected
