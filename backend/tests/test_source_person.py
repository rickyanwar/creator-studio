"""The source's own photo stands in when the gallery has none of the person (owner 2026-12-18)."""
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from app.services import source_person, speaker_design
from app.services.local_layout import adapters
from app.services.local_layout.roles import RoleDecision, SeenImage, SeenPerson, TextRoles
from app.services.local_layout.types import SourcePhoto

LOGO = {"x0": 0.8, "y0": 0.02, "x1": 0.95, "y1": 0.08}


def _card() -> bytes:
    img = Image.new("RGB", (1080, 1350), (90, 90, 90))
    img.paste((255, 0, 0), (int(0.8 * 1080), int(0.02 * 1350), int(0.95 * 1080), int(0.08 * 1350)))  # page logo
    img.paste((255, 255, 255), (0, 810, 1080, 1350))                                                 # headline
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def _setup(monkeypatch, *, text_top=0.6, logos=(), faces=((300, 200, 300, 380),), answer="yes", confidence=0.95):
    asked = []

    def ask(kind, image, prompt):
        asked.append((kind, image, prompt))
        if kind == source_person._BOX_CACHE_KIND:
            return {"text_top": text_top, "logos": list(logos)}
        return {"answer": answer, "confidence": confidence}

    monkeypatch.setattr(source_person, "_ask", ask)
    monkeypatch.setattr(speaker_design, "_detect_faces", lambda b: [{"box": f} for f in faces])
    return asked


def test_crop_holds_the_photo_without_text_and_page_logo(tmp_path, monkeypatch):
    asked = _setup(monkeypatch, logos=[LOGO])
    crop = Image.open(source_person.crop_source_person(_card(), "Luke Browning", tmp_path, others=("Williams",)))
    assert crop.size == (1080, int(0.59 * 1350))
    assert max(abs(c - 90) for c in crop.getpixel((945, 65))) < 25      # the red page logo is painted out
    kind, checked, prompt = asked[-1]
    assert kind == source_person._IDENTITY_CACHE_KIND and "Luke Browning" in prompt
    assert Image.open(io.BytesIO(checked)).size == crop.size            # identity never sees the printed name


@pytest.mark.parametrize("setup", [
    {"answer": "no"},                                                   # Christian Horner above a Johnny Herbert quote
    {"answer": "unsure"},
    {"confidence": 0.6},
    {"faces": ()},
    {"faces": ((300, 200, 90, 110),)},                                  # face too small
    {"faces": ((100, 200, 300, 380), (600, 200, 200, 260))},            # two people
    {"text_top": 0.2},
    {"logos": [{"x0": 0.3, "y0": 0.2, "x1": 0.45, "y1": 0.3}]},         # logo over the face
    {"logos": [{"x0": 0.0, "y0": 0.0, "x1": 0.9, "y1": 0.5}]},          # not a page logo
])
def test_any_doubt_means_no_photo(tmp_path, monkeypatch, setup):
    _setup(monkeypatch, **setup)
    assert source_person.crop_source_person(_card(), "Johnny Herbert", tmp_path) is None
    assert list(tmp_path.iterdir()) == []


def test_vision_error_means_no_photo(tmp_path, monkeypatch):
    def boom(*a):
        raise RuntimeError("vision down")
    monkeypatch.setattr(source_person, "_ask", boom)
    assert source_person.crop_source_person(_card(), "X Y", tmp_path) is None


def _seen(*roles_):
    people = tuple(SeenPerson(name="Luke Browning" if i == 0 else "", name_source="face", role=r, face_visible=True, area=0.3) for i, r in enumerate(roles_))
    return SeenImage(people=people, vehicle_present=False, vehicle_kind="none", race_number="", vehicle_role="background", style="photo", confidence=0.9)


@pytest.mark.parametrize("seen_roles, gallery, expected", [
    (("main",), [], ["crop.jpg"]),
    (("main", "background"), [], ["crop.jpg"]),
    (("main", "second"), [], []),                                       # two people: skipped
    (("main",), [SourcePhoto("gallery.jpg", subject="Luke Browning")], ["gallery.jpg"]),  # the gallery always wins
])
def test_source_main_only_without_a_gallery_photo_and_for_one_person(monkeypatch, seen_roles, gallery, expected):
    monkeypatch.setattr(adapters.roles, "read_source_image", lambda *a: _seen(*seen_roles))
    monkeypatch.setattr(source_person, "crop_source_person", lambda *a, **k: "crop.jpg")
    decision = RoleDecision(True, "Luke Browning", None, False, "none", "r")
    photos = adapters.with_source_main(list(gallery), decision, b"img", TextRoles(main="Luke Browning"), "F1")
    assert [p.path for p in photos] == expected


def test_photo_with_a_paddle_in_hand_goes_last(monkeypatch):
    def row(i, caption):
        return SimpleNamespace(id=i, label="face", local_path=f"p{i}", downloaded_at=None, captured_at=None, attributes={"shot_type": "portrait", "caption": caption})
    rows = [row(1, "Toto Wolff holding up a poster."), row(2, "Toto Wolff holding a microphone and a paddle."),
            row(3, "Toto Wolff speaking into a microphone.")]
    monkeypatch.setattr(speaker_design, "_rows", lambda db, names: rows)
    monkeypatch.setattr(speaker_design, "_usable_face", lambda *a: True)
    monkeypatch.setattr(speaker_design, "_is_half_body_source", lambda r: r.id != 3)
    monkeypatch.setattr(speaker_design.photo_usage, "fresh_first", list)
    assert speaker_design.pick_speaker_photos(None, "Toto Wolff", limit=3)[0].id == 3


LAMBIASE, MAX = (200, 120, 150, 190), (560, 130, 170, 210)


def _companion(monkeypatch, tmp_path, faces, yes_left_of):
    """Vision confirms the portrait whose left edge lies left of `yes_left_of`."""
    boxes = []
    _setup(monkeypatch, faces=faces)
    real = source_person._portrait_box

    def record(*a):
        box = real(*a)
        if box is not None:
            boxes.append(box)
        return box
    monkeypatch.setattr(source_person, "_portrait_box", record)
    by_size = lambda photo: next(b for b in boxes if (b[2] - b[0], b[3] - b[1]) == Image.open(io.BytesIO(photo)).size)
    monkeypatch.setattr(source_person, "_is_person", lambda photo, person, others: by_size(photo)[0] < yes_left_of)
    return source_person.crop_source_companion(_card(), "Gianpiero Lambiase", tmp_path, others=("Max Verstappen",)), boxes


def test_companion_portrait_holds_only_the_confirmed_person(monkeypatch, tmp_path):
    path, boxes = _companion(monkeypatch, tmp_path, (MAX, LAMBIASE), yes_left_of=200)
    left, top, right, bottom = boxes[1]
    assert Image.open(path).size == (right - left, bottom - top)
    assert left < LAMBIASE[0] and LAMBIASE[0] + LAMBIASE[2] < right <= MAX[0]    # his whole face, not Max's


@pytest.mark.parametrize("faces, yes_left_of", [
    ((MAX, LAMBIASE), 0),                                   # nobody confirmed
    ((MAX, LAMBIASE), 2000),                                # both "confirmed": ambiguous
    ((MAX, (405, 140, 150, 190)), 0),                       # heads touch and nobody is confirmed
    (((200, 120, 60, 80),), 2000),                          # too small
])
def test_companion_in_doubt_means_no_photo(monkeypatch, tmp_path, faces, yes_left_of):
    path, _ = _companion(monkeypatch, tmp_path, faces, yes_left_of)
    assert path is None


@pytest.mark.parametrize("beside_main, expected", [(True, ["companion.jpg"]), (False, [])])
def test_companion_is_only_used_for_facebook(monkeypatch, beside_main, expected):
    from app.services import source_inset
    monkeypatch.setattr(source_inset, "crop_source_inset", lambda *a: None)
    monkeypatch.setattr(source_person, "crop_source_companion", lambda *a, **k: "companion.jpg")
    decision = RoleDecision(True, "Max Verstappen", "Gianpiero Lambiase", False, "none", "r")
    assert [p.path for p in adapters.with_source_inset([], decision, b"img", beside_main=beside_main)] == expected
