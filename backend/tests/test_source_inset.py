"""Reuse the source's own circle photo (owner 2026-12-18)."""
import io
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from app.services import source_inset
from app.services.local_layout import adapters, engine, formats, roles
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.types import LayoutRejected, SourcePhoto


def _card() -> bytes:
    img = Image.new("RGB", (1080, 1350), (20, 20, 20))
    img.paste((200, 30, 30), (60, 60, 460, 460))  # the circle photo area
    out = io.BytesIO()
    img.save(out, "JPEG")
    return out.getvalue()


@pytest.mark.parametrize("box, ok", [
    ({"inset": True, "x0": 0.05, "y0": 0.04, "x1": 0.43, "y1": 0.34}, True),
    ({"inset": False, "x0": 0.05, "y0": 0.04, "x1": 0.43, "y1": 0.34}, False),   # no circle
    ({"inset": True, "x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}, False),        # the main photo itself
    ({"inset": True, "x0": 0.9, "y0": 0.9, "x1": 0.95, "y1": 0.95}, False),      # a badge, too small
    ({"inset": True, "x0": 0.0, "y0": 0.4, "x1": 0.6, "y1": 0.5}, False),        # a banner, not a circle
    ({"inset": True, "x0": "a"}, False),
    (None, False),
])
def test_only_a_plausible_circle_box_is_used(box, ok):
    assert (source_inset.valid_box(box) is not None) is ok


def _circle_card(cx, cy, *, r=250, ring=(255, 255, 255)) -> bytes:
    """Red circle photo with a green rim zone just inside a 10 px ring, on a dark card."""
    img = Image.new("RGB", (1080, 1350), (20, 20, 20))
    draw = ImageDraw.Draw(img)
    for radius, colour in ((r, ring), (r - 10, (30, 170, 30)), (r - 40, (200, 30, 30))):
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=colour)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def _box_of(cx, cy, r=250, error=0.0):
    """The box vision returns, `error` (share of the picture) too large; it ends at the picture edge."""
    edges = ((cx - r) / 1080 - error, (cy - r) / 1350 - error, (cx + r) / 1080 + error, (cy + r) / 1350 + error)
    return dict(zip(("x0", "y0", "x1", "y1"), (min(1.0, max(0.0, e)) for e in edges)), inset=True)


@pytest.mark.parametrize("cx, cy, error", [(330, 330, 0.0), (330, 330, 0.015), (235, 380, 0.0), (850, 380, 0.0)])
def test_the_whole_circle_photo_is_kept_without_its_ring(tmp_path, monkeypatch, cx, cy, error):
    monkeypatch.setattr(source_inset, "_ask_box", lambda image, person: _box_of(cx, cy, error=error))
    crop = Image.open(source_inset.crop_source_inset(_circle_card(cx, cy), "Max Verstappen", tmp_path))
    side = crop.size[0]
    assert crop.size == (side, side) and 455 <= side <= 482     # 480 px inside the ring
    red, green, _ = crop.getpixel((side // 2, 8))
    assert green > red                                          # the rim zone at the top is still there
    assert all(min(crop.getpixel((side // 2, y))) < 150 for y in range(side))  # no white ring


def test_a_circle_without_a_white_ring_is_trimmed_a_little(tmp_path, monkeypatch):
    monkeypatch.setattr(source_inset, "_ask_box", lambda image, person: _box_of(330, 330))
    crop = Image.open(source_inset.crop_source_inset(_circle_card(330, 330, ring=(200, 20, 20)), "X", tmp_path))
    assert crop.size == (450, 450)


def test_vision_error_means_no_crop(tmp_path, monkeypatch):
    def boom(image, person):
        raise RuntimeError("vision down")
    monkeypatch.setattr(source_inset, "_ask_box", boom)
    assert source_inset.crop_source_inset(_card(), "X", tmp_path) is None


def _decision(second):
    return RoleDecision(True, "Lewis Hamilton", second, False, "none", "r")


def test_local_layout_uses_the_source_circle_only_without_gallery_photos(monkeypatch):
    calls = []
    monkeypatch.setattr("app.services.source_inset.crop_source_inset", lambda b, p, d: calls.append(p) or "/x/crop.jpg")
    have = [SourcePhoto("/g/clarkson.jpg", subject="Jeremy Clarkson")]
    assert adapters.with_source_inset(have, _decision("Jeremy Clarkson"), b"img") == have
    assert adapters.with_source_inset([], _decision(None), b"img") == []
    assert adapters.with_source_inset([], _decision("Jeremy Clarkson"), None) == []
    assert calls == []
    assert adapters.with_source_inset([], _decision("Jeremy Clarkson"), b"img") == [SourcePhoto("/x/crop.jpg", subject="Jeremy Clarkson")]


MAX, GP = "Max Verstappen", "Gianpiero Lambiase"


def _seen(*people, confidence=0.95):
    return roles.SeenImage(
        people=tuple(roles.SeenPerson(name, "face", role, True, 0.3) for name, role in people),
        vehicle_present=False, vehicle_kind="none", race_number="", vehicle_role="background", style="inset", confidence=confidence,
    )


def _repeat(monkeypatch, seen, *, crop="/x/crying.jpg", second=None, have=(), vehicle_only=False):
    monkeypatch.setattr(roles, "read_source_image", lambda *a, **k: seen)
    monkeypatch.setattr("app.services.source_inset.crop_source_inset", lambda b, p, d: crop)
    decision = RoleDecision(True, MAX, second, vehicle_only, "none", "r")
    return adapters.with_source_circle_first(list(have), decision, b"img", roles.TextRoles(MAX, None, (MAX,), "t"), "F1"), decision


def test_the_source_circle_of_the_main_person_is_kept(monkeypatch):
    (photos, decided), _ = _repeat(monkeypatch, _seen((MAX, "main"), (MAX, "inset")))
    assert photos == [SourcePhoto("/x/crying.jpg", subject=MAX)]
    assert (decided.main, decided.second) == (MAX, MAX)


@pytest.mark.parametrize("seen, options", [
    (_seen((MAX, "main")), {}),                                                   # no circle in the source
    (_seen((MAX, "main"), (GP, "inset")), {}),                  # somebody else in the circle
    (_seen((MAX, "main"), ("", "inset")), {}),                                    # an unknown face
    (_seen((MAX, "main"), (MAX, "second")), {}),                                  # beside himself, not a circle
    (_seen((MAX, "main"), (MAX, "inset"), confidence=0.2), {}),                   # vision is not sure
    (_seen((MAX, "main"), (MAX, "inset")), {"crop": None}),                       # the circle cannot be cut out
    (_seen((MAX, "main"), (MAX, "inset")), {"second": GP}),                       # the card needs somebody else there
    (_seen((MAX, "main"), (MAX, "inset")), {"vehicle_only": True}),
])
def test_otherwise_the_main_person_is_never_repeated(monkeypatch, seen, options):
    (photos, decided), before = _repeat(monkeypatch, seen, **options)
    assert photos == [] and decided == before


def test_the_source_circle_of_another_person_goes_before_gallery_photos(monkeypatch):
    gallery = SourcePhoto("/g/gp.jpg", subject=GP)
    (photos, decided), before = _repeat(monkeypatch, _seen((MAX, "main"), (GP, "inset")), second=GP, have=[gallery])
    assert photos == [SourcePhoto("/x/crying.jpg", subject=GP), gallery] and decided == before
    (photos, _), _ = _repeat(monkeypatch, _seen((MAX, "main"), (GP, "inset")), second=GP, have=[gallery], crop=None)
    assert photos == [gallery]


def test_a_vision_error_keeps_the_card(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("vision down")
    monkeypatch.setattr(roles, "read_source_image", boom)
    decision = RoleDecision(True, MAX, None, False, "none", "r")
    assert adapters.with_source_circle_first([], decision, b"img", roles.TextRoles(MAX, None, (MAX,), "t"), "F1") == ([], decision)


def test_the_edit_prompt_explains_a_repeated_person_only_then():
    fmt = formats.get_format("real_photo_v1")
    assert "SAME PERSON TWICE" in formats.build_prompt(fmt, "inset", None, is_same_person=True)
    assert "SAME PERSON TWICE" not in formats.build_prompt(fmt, "inset", None)
    assert "SAME PERSON TWICE" not in formats.build_prompt(fmt, "single_person", None, is_same_person=True)


@pytest.mark.parametrize("kind, vehicle", [("inset", None), ("single_person", None), ("vehicle", "motorcycle")])
def test_person_prompts_remove_objects_in_front_but_never_invent_a_face(kind, vehicle):
    prompt = formats.build_prompt(formats.get_format("real_photo_v1"), kind, vehicle)
    assert "OBJECTS IN FRONT" in prompt and "Never invent a part of a face" in prompt


@pytest.mark.parametrize("hidden, expected", [
    ({"left": 0.05, "right": 0.0}, "left"),    # the natural side is fine: never moved
    ({"left": 0.18, "right": 0.11}, "right"),  # 60077: the other side keeps the good photo
    ({"left": 0.4, "right": 0.3}, None),
])
def test_the_circle_moves_to_the_other_side_before_a_photo_is_dropped(monkeypatch, hidden, expected):
    monkeypatch.setattr(engine.geometry, "layout_inset", lambda m, a, f, s, sf, side, fmt, **_kw: (side, {"second_face_hidden": hidden[side]}))
    prep, second = SimpleNamespace(photo=SimpleNamespace(bgr=None), alpha=None, face=None), SimpleNamespace(bgr=None)
    if expected is None:
        with pytest.raises(LayoutRejected, match="second_face_hidden"):
            engine._inset_on_free_side(prep, second, None, "left", None)
    else:
        assert engine._inset_on_free_side(prep, second, None, "left", None)[2] == expected


def test_inset_prompt_removes_championship_logos_for_both_people():
    """The F1 logo on the microphone of the circle person stayed: the rule only named the main person (2026-12-19)."""
    from pathlib import Path

    import app

    text = (Path(next(iter(app.__path__))) / "assets/image_formats/real_photo_v1/inset.txt").read_text()
    rule = next(line for line in text.splitlines() if line.startswith("CHAMPIONSHIP LOGOS"))
    assert "person in the circle" in rule and "microphone becomes plain black foam" in rule
