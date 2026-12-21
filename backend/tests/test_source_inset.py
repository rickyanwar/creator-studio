"""Reuse the source's own circle photo (owner 2026-12-18)."""
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from app.services import source_inset
from app.services.local_layout import adapters, engine, formats, roles, service, vehicle_check
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.types import (
    SOURCE_CIRCLE_LABEL,
    LayoutRejected,
    LocalEdit,
    SourcePhoto,
    is_source_circle,
    source_circle_side,
)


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


@pytest.mark.parametrize("shift", [0.18, 0.25])
def test_wide_search_recovers_ring_when_box_is_shifted_and_small(tmp_path, monkeypatch, shift):
    cx, cy, r = 330, 380, 250
    shifted_box = _box_of(cx, cy + shift * r, r=0.94 * r)
    monkeypatch.setattr(source_inset, "_ask_box", lambda image, person: shifted_box)
    crop = Image.open(source_inset.crop_source_inset(_circle_card(cx, cy, r=r), "Max Verstappen", tmp_path))
    side = crop.size[0]
    assert crop.size == (side, side) and 455 <= side <= 482     # 480 px inside the ring
    red, green, _ = crop.getpixel((side // 2, 8))
    assert green > red                                          # the rim zone at the top is still there
    assert all(min(crop.getpixel((side // 2, y))) < 150 for y in range(side))  # no white ring


def test_wide_search_is_skipped_when_first_search_succeeds(tmp_path, monkeypatch):
    import numpy as np

    linspace_calls: list[int] = []
    real_linspace = np.linspace

    def spy_linspace(start, stop, num=50, *args, **kwargs):
        linspace_calls.append(num)
        return real_linspace(start, stop, num, *args, **kwargs)

    monkeypatch.setattr(np, "linspace", spy_linspace)
    monkeypatch.setattr(source_inset, "_ask_box", lambda image, person: _box_of(330, 330))
    crop = source_inset.crop_source_inset(_circle_card(330, 330), "Max Verstappen", tmp_path)
    assert crop is not None
    assert linspace_calls == [180, 11, 9]


def test_a_circle_without_a_white_ring_is_trimmed_a_little(tmp_path, monkeypatch):
    monkeypatch.setattr(source_inset, "_ask_box", lambda image, person: _box_of(330, 330))
    crop = Image.open(source_inset.crop_source_inset(_circle_card(330, 330, ring=(200, 20, 20)), "X", tmp_path))
    assert crop.size == (450, 450)


def test_vision_error_means_no_crop(tmp_path, monkeypatch):
    def boom(image, person):
        raise RuntimeError("vision down")
    monkeypatch.setattr(source_inset, "_ask_box", boom)
    assert source_inset.crop_source_inset(_card(), "X", tmp_path) is None


@pytest.mark.parametrize("cx, expected_prefix, expected_side", [
    (330, "c2l_", "left"),
    (850, "c2r_", "right"),
])
def test_crop_source_inset_records_circle_side_in_filename(tmp_path, monkeypatch, cx, expected_prefix, expected_side):
    monkeypatch.setattr(source_inset, "_ask_box", lambda image, person: _box_of(cx, 380))
    path = source_inset.crop_source_inset(_circle_card(cx, 380), None, tmp_path)
    assert path is not None
    assert Path(path).name.startswith(expected_prefix)
    assert is_source_circle(path) is True
    assert source_circle_side(path) == expected_side


@pytest.mark.parametrize("path, expected_circle, expected_side", [
    ("/tmp/source_insets/c2_abcdef1234567890_12345678.jpg", True, None),
    ("/tmp/source_insets/c2l_abcdef1234567890_12345678.jpg", True, "left"),
    ("/tmp/source_insets/c2r_abcdef1234567890_12345678.jpg", True, "right"),
    ("/gallery/max_verstappen_01.jpg", False, None),
    ("/tmp/c2l_dir/max_verstappen_01.jpg", False, None),
    ("", False, None),
])
def test_source_circle_path_helpers(path, expected_circle, expected_side):
    assert is_source_circle(path) is expected_circle
    assert source_circle_side(path) == expected_side


def test_source_inset_prompt_asks_for_largest_and_bumps_cache_kind():
    assert source_inset._CACHE_KIND == "source_inset_box_v2"
    assert "When there are several insets, return the largest one. Never return the main photo itself." in source_inset._PROMPT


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
OSCAR, LANDO = "Oscar Piastri", "Lando Norris"


def _seen(*people, confidence=0.95, style="inset"):
    seen_people = tuple(
        p if isinstance(p, roles.SeenPerson) else roles.SeenPerson(p[0], "face", p[1], True, 0.3)
        for p in people
    )
    return roles.SeenImage(
        people=seen_people,
        vehicle_present=False, vehicle_kind="none", race_number="", vehicle_role="background", style=style, confidence=confidence,
    )


def _repeat(monkeypatch, seen, *, crop="/x/crying.jpg", second=None, have=(), vehicle_only=False, text=None, calls=None):
    monkeypatch.setattr(roles, "read_source_image", lambda *a, **k: seen)
    monkeypatch.setattr(
        "app.services.source_inset.crop_source_inset",
        lambda b, p, d: (calls.append(p) if calls is not None else None) or crop,
    )
    decision = RoleDecision(True, MAX, second, vehicle_only, "none", "r")
    text_roles = text or roles.TextRoles(MAX, None, (MAX,), "t")
    return adapters.with_source_circle_first(list(have), decision, b"img", text_roles, "F1"), decision


def test_the_source_circle_of_the_main_person_is_kept(monkeypatch):
    calls = []
    (photos, decided), _ = _repeat(monkeypatch, _seen((MAX, "main"), (MAX, "inset")), calls=calls)
    assert photos == [SourcePhoto("/x/crying.jpg", subject=MAX)]
    assert (decided.main, decided.second) == (MAX, MAX)
    assert calls == [None]


@pytest.mark.parametrize("seen, options, expected_subject, expected_kept", [
    (_seen((MAX, "main"), ("", "inset")), {}, SOURCE_CIRCLE_LABEL, ()),                                         # an unnamed face
    (_seen((MAX, "main"), (GP, "inset")), {}, SOURCE_CIRCLE_LABEL, ()),                                         # an unknown person (not in text)
    (_seen((MAX, "main"), (GP, "inset")), {"text": roles.TextRoles(MAX, None, (MAX, GP), "t")}, GP, ()),         # supported person in inset
    (_seen((MAX, "main"), style="inset"), {}, SOURCE_CIRCLE_LABEL, ()),                                         # only an object
    (
        _seen((MAX, "main"), (MAX, "inset")),
        {"second": GP, "have": (SourcePhoto("/g/gp.jpg", subject=GP),)},
        MAX,
        (),
    ),                                                                                                          # main person while text wants somebody else
    (
        _seen((MAX, "main"), ("", "inset")),
        {"second": GP, "have": (SourcePhoto("/g/gp.jpg", subject=GP),)},
        SOURCE_CIRCLE_LABEL,
        (),
    ),                                                                                                          # gallery photo of another person dropped
    (
        _seen(
            roles.SeenPerson(MAX, "face", "main", True, 0.4),
            roles.SeenPerson(MAX, "face", "inset", True, 0.12),
            roles.SeenPerson(LANDO, "face", "inset", True, 0.10),
            roles.SeenPerson(OSCAR, "face", "inset", True, 0.08),
        ),
        {"second": OSCAR, "have": (SourcePhoto("/g/oscar.jpg", subject=OSCAR),)},
        OSCAR,
        (SourcePhoto("/g/oscar.jpg", subject=OSCAR),),
    ),                                                                                                          # real case: several people in circle
    (
        _seen(
            roles.SeenPerson(MAX, "face", "main", True, 0.4),
            roles.SeenPerson(OSCAR, "face", "inset", True, 0.08),
            roles.SeenPerson(LANDO, "face", "inset", True, 0.15),
        ),
        {"text": roles.TextRoles(MAX, None, (MAX, LANDO, OSCAR), "t")},
        LANDO,
        (),
    ),                                                                                                          # largest supported inset person wins when second is None
])
def test_the_source_circle_is_kept_whatever_it_shows(monkeypatch, seen, options, expected_subject, expected_kept):
    calls = []
    (photos, decided), _ = _repeat(monkeypatch, seen, calls=calls, **options)
    assert calls == [None]
    assert photos == [SourcePhoto("/x/crying.jpg", subject=expected_subject), *expected_kept]
    assert (decided.main, decided.second) == (MAX, expected_subject)


@pytest.mark.parametrize("seen, options", [
    (_seen((MAX, "main"), style="single"), {}),                                                                 # no circle in the source (single)
    (_seen((MAX, "main"), style="split"), {}),                                                                  # no circle in the source (split)
    (_seen((MAX, "main"), (MAX, "second"), style="split"), {}),                                                 # beside himself, not a circle
    (_seen((MAX, "main"), (MAX, "inset"), confidence=0.2), {}),                                                 # vision is not sure
    (_seen((MAX, "main"), (MAX, "inset")), {"crop": None}),                                                     # the circle cannot be cut out
    (_seen((MAX, "main"), (MAX, "inset")), {"vehicle_only": True}),
    (_seen((MAX, "main"), (MAX, "inset")), {"second": GP, "have": (SourcePhoto("/g/gp.jpg", subject=GP),), "crop": None}),
])
def test_otherwise_the_main_person_is_never_repeated(monkeypatch, seen, options):
    expected_photos = list(options.get("have", ()))
    (photos, decided), before = _repeat(monkeypatch, seen, **options)
    assert photos == expected_photos and decided == before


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
    gallery = [SourcePhoto("/g/gp.jpg", subject=GP)]
    dec_gp = RoleDecision(True, MAX, GP, False, "none", "r")
    assert adapters.with_source_circle_first(gallery, dec_gp, b"img", roles.TextRoles(MAX, None, (MAX,), "t"), "F1") == (gallery, dec_gp)


def test_source_circle_label_excluded_from_others_and_gallery_checks(monkeypatch):
    fmt = formats.get_format("real_photo_v1")
    seen = _seen((MAX, "main"), style="inset")
    captured_ig: dict[str, object] = {}
    captured_sp: dict[str, object] = {}

    monkeypatch.setattr(service, "local_layout_format", lambda db, fp, sport: fmt)
    monkeypatch.setattr(adapters, "release_read_tx", lambda db: True)
    monkeypatch.setattr(roles, "resolve_roles", lambda **kw: RoleDecision(True, MAX, None, False, "none", "ok"))
    monkeypatch.setattr(roles, "read_source_image", lambda *a, **k: seen)
    monkeypatch.setattr("app.services.source_inset.crop_source_inset", lambda b, p, d: "/tmp/c2l_obj_0.jpg")
    monkeypatch.setattr(adapters, "add_verified_portraits", lambda db, name, found, **kw: list(found))
    monkeypatch.setattr(adapters.photo_usage, "approved_photos_first", lambda db, items: list(items))
    monkeypatch.setattr(adapters, "_read_bytes_safe", lambda path: b"img")

    def fake_ig_vehicles(db, extra, *, owner, vehicle_kind, sport, exclude_paths, others=(), gallery_by_path=None):
        captured_ig["others"] = others
        return []

    def fake_ig_make(db, f, dec, *, main_photos, second_photos, job_id, sport, budget_s, vehicle_loader):
        captured_ig["decision"] = dec
        captured_ig["second_photos"] = second_photos
        vehicle_loader()
        return LocalEdit(fmt.key, "inset", ("/l.png",), "p", fmt.request_size, main_photos[0], second_photos[0])

    monkeypatch.setattr(vehicle_check, "gather_and_verify_vehicles", fake_ig_vehicles)
    monkeypatch.setattr(service, "make_local_edit", fake_ig_make)

    plan = SimpleNamespace(hero=SimpleNamespace(path="/g/max.jpg", source="gallery", label="face", gallery_id=1), insets=())
    analysis = SimpleNamespace(main_subject=MAX, speaker=MAX, secondary=None, secondary_kind="none", people=(MAX, LANDO), text="Max speaks")
    post = SimpleNamespace(original_caption="Max speaks")
    res_ig = adapters.prepare_ig_redesign_edit(None, SimpleNamespace(id=1), SimpleNamespace(id=28367), post, analysis, plan, "inset", b"img", "Formula 1")
    assert res_ig is not None
    assert captured_ig["decision"].second == SOURCE_CIRCLE_LABEL
    assert captured_ig["second_photos"] == [SourcePhoto("/tmp/c2l_obj_0.jpg", subject=SOURCE_CIRCLE_LABEL)]
    assert captured_ig["others"] == (LANDO,)
    assert SOURCE_CIRCLE_LABEL not in captured_ig["others"]

    def fake_sp_vehicles(db, extra, *, owner, vehicle_kind, sport, exclude_paths, others=(), gallery_by_path=None):
        captured_sp["others"] = others
        return []

    def fake_sp_make(db, f, dec, *, main_photos, second_photos, job_id, sport, budget_s, vehicle_loader):
        captured_sp["decision"] = dec
        captured_sp["second_photos"] = second_photos
        vehicle_loader()
        return LocalEdit(fmt.key, "inset", ("/l.png",), "p", fmt.request_size, main_photos[0], second_photos[0])

    monkeypatch.setattr(vehicle_check, "gather_and_verify_vehicles", fake_sp_vehicles)
    monkeypatch.setattr(service, "make_local_edit", fake_sp_make)

    verified = [SimpleNamespace(local_path=f"/g/max{i}.jpg", id=i) for i in range(5)]
    res_sp = adapters.prepare_speaker_edit(
        None, SimpleNamespace(id=1), SimpleNamespace(id=28367),
        speaker=MAX, subjects=(LANDO,), article_text="Max speaks", sport="Formula 1",
        mood="any", content_kind="facebook", source_image_path="/tmp/src.jpg", source_text="Max speaks",
        verified_speakers=verified, candidate_speakers=verified,
    )
    assert res_sp is not None
    assert captured_sp["decision"].second == SOURCE_CIRCLE_LABEL
    assert captured_sp["second_photos"] == [SourcePhoto("/tmp/c2l_obj_0.jpg", subject=SOURCE_CIRCLE_LABEL)]
    assert captured_sp["others"] == (LANDO,)
    assert SOURCE_CIRCLE_LABEL not in captured_sp["others"]


def test_source_circle_label_never_reaches_gallery_or_identity_checks(monkeypatch):
    label_dec = RoleDecision(True, MAX, SOURCE_CIRCLE_LABEL, False, "none", "r")
    searched: list[str] = []
    monkeypatch.setattr("app.services.source_inset.crop_source_inset", lambda *a, **k: searched.append("crop") or "/x.jpg")
    monkeypatch.setattr(adapters, "add_verified_portraits", lambda db, name, found, **kw: searched.append(name) or list(found))
    monkeypatch.setattr(adapters, "_speaker_rows", lambda db, sp, name, *a, **kw: searched.append(name) or [])
    monkeypatch.setattr(adapters, "_ig_nonface_verified", lambda db, path, name, sport: searched.append(name) or True)

    assert adapters.with_source_inset([], label_dec, b"img") == []
    assert adapters.with_source_inset([], label_dec, b"img", beside_main=True) == []
    assert adapters._ig_second_photos(
        SimpleNamespace(insets=(SimpleNamespace(mode="real", pick=SimpleNamespace(path="/g/x.jpg", source="gallery", label="action", gallery_id=9), context_desc=SOURCE_CIRCLE_LABEL),)),
        SimpleNamespace(secondary_kind="person", secondary=SOURCE_CIRCLE_LABEL),
        label_dec,
        set(),
    ) == []
    adapters._ig_people_photos(
        None,
        SimpleNamespace(hero=SimpleNamespace(path="/g/max.jpg", source="gallery", label="face", gallery_id=1), insets=()),
        SimpleNamespace(secondary_kind="none", secondary=None),
        label_dec,
        MAX,
        "Formula 1",
    )
    adapters._gather_speaker_photos(
        None, 1, MAX, label_dec, "any",
        [SimpleNamespace(local_path=f"/g/max{i}.jpg", id=i) for i in range(5)],
        (), include_vehicles=False,
    )
    assert all(name != SOURCE_CIRCLE_LABEL and name != "crop" for name in searched)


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
