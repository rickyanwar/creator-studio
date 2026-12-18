"""Full Facebook quotes, photo rotation, logo corner, long quotes and car stories."""
import base64
import io
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.models.f1_drivers import F1Driver
from app.services import card_layout, photo_usage, vehicle_story
from app.services import facebook_photo_source as fb
from app.services.local_layout import formats, roles, service
from app.services.local_layout.types import LayoutResult, LocalEdit, SourcePhoto

STEINER = (
    "IT'S GUENTHER STEINER. HE SPEAKS ITALIAN. IF YOU SAY THAT FERRARI IS COMPLETELY INFUSED IN POLITICS, "
    "A MAN WHO DOESN'T DO POLITICS WOULD SEEM TO BE THE RIGHT MAN."
)


# ── Full quotes ──────────────────────────────────────────────────────────────


@pytest.fixture
def page():
    return SimpleNamespace(name="Sector One", caption_language="en", mode2_caption_language="en")


def _answers(monkeypatch, *answers):
    calls = []

    def fake(prompt):
        calls.append(prompt)
        return answers[min(len(calls), len(answers)) - 1], "test"

    monkeypatch.setattr("app.services.ai_caption.generate_caption", fake)
    return calls


def test_complete_quote_is_kept_whole(monkeypatch, page):
    whole = STEINER.capitalize()
    calls = _answers(monkeypatch, whole)
    assert fb._localize_quote(STEINER, page) == whole
    assert len(calls) == 1
    assert "Never shorten" in calls[0] and "keep only" not in calls[0]


def test_quote_that_lost_sentences_is_asked_again(monkeypatch, page):
    whole, cut = STEINER.capitalize(), STEINER.split("ITALIAN. ")[1]
    calls = _answers(monkeypatch, cut, whole)
    assert fb._localize_quote(STEINER, page) == whole
    assert len(calls) == 2


def test_original_wording_wins_when_the_model_keeps_cutting(monkeypatch, page):
    _answers(monkeypatch, STEINER.split("ITALIAN. ")[1])
    assert fb._localize_quote(STEINER, page) == STEINER


# ── Photo rotation ───────────────────────────────────────────────────────────


def _row(gid, days=None):
    used = None if days is None else datetime.utcnow() - timedelta(days=days)
    return SimpleNamespace(id=gid, last_used_at=used)


def test_recently_used_photos_go_last_and_oldest_use_first():
    rows = [_row(1, 0), _row(2), _row(3, 3), _row(4, 30)]
    assert [r.id for r in photo_usage.fresh_first(rows)] == [2, 4, 3, 1]


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:  # the real table has an ARRAY column that SQLite cannot create
        conn.execute(text("CREATE TABLE gallery_images (id INTEGER PRIMARY KEY, is_used BOOLEAN, last_used_at DATETIME, "
                          "is_favorite BOOLEAN DEFAULT 0, captured_at DATE, downloaded_at DATETIME, attributes JSON)"))
    F1Driver.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_a_used_photo_moves_behind_the_others(db):
    db.execute(text("INSERT INTO gallery_images (id, is_used) VALUES (1, 0), (2, 0)"))
    db.commit()
    photos = (SourcePhoto("/p1.jpg", "Christian Horner", 1), SourcePhoto("/p2.jpg", "Christian Horner", 2))
    assert photo_usage.fresh_photos_first(db, photos) == photos
    photo_usage.mark_used(db, (photos[0], None))
    assert [p.gallery_image_id for p in photo_usage.fresh_photos_first(db, photos)] == [2, 1]


# ── Short body: small person plus an instruction to continue the body ────────


@pytest.mark.parametrize("photo_bottom, expected", [(900.0, True), (1400.0, False)])
def test_prompt_asks_for_the_body_only_when_the_photo_ends_early(photo_bottom, expected):
    fmt = formats.get_format("real_photo_v1")
    result = LayoutResult("single_person", "l.png", "c.png", SourcePhoto("m.jpg"), None, None, {"photo_bottom": photo_bottom})
    assert ("SIZE CHECK" in service._build_local_edit(fmt, result, None).prompt) is expected


# ── Logo corner ──────────────────────────────────────────────────────────────


def _uri(size):
    out = io.BytesIO()
    Image.new("RGB", size).save(out, format="PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


@pytest.mark.parametrize("boxes, size, expected", [
    ([(150, 200, 350, 450)], (1080, 1350), "right"),                       # head on the left
    ([(600, 200, 350, 450)], (1080, 1350), "left"),                        # head on the right
    ([(400, 260, 280, 360)], (1080, 1350), "left"),                        # head between the corners
    ([(80, 150, 400, 500), (640, 150, 400, 500)], (1080, 1350), "left"),   # both corners taken: stays left
    ([(150, 200, 350, 450)], (1600, 900), "left"),                         # picture gets cropped: place unknown
    ([], (1080, 1350), "left"),
])
def test_logo_moves_only_away_from_a_head(monkeypatch, boxes, size, expected):
    monkeypatch.setattr("app.services.speaker_design._detect_faces", lambda raw: [{"box": b} for b in boxes])
    assert card_layout.logo_side([_uri(size)], 1080, 1350, _uri((300, 110))) == expected


@pytest.mark.parametrize("side, pct, boxes, expected", [
    (None, None, [], ("left", 0.20)),                               # no own setting: as before
    ("right", 14, [], ("right", 0.14)),                             # Sector One (owner 2026-12-19)
    ("right", 14, [(650, 150, 400, 500)], ("left", 0.14)),          # the head on the right keeps the corner free
    ("right", 90, [], ("right", 0.20)),                             # out of range: standard size
])
def test_logo_uses_the_corner_and_size_of_the_brand(monkeypatch, side, pct, boxes, expected):
    monkeypatch.setattr("app.services.speaker_design._detect_faces", lambda raw: [{"box": b} for b in boxes])
    brand = SimpleNamespace(card_logo_side=side, card_logo_width_pct=pct)
    fields = card_layout.logo_fields(brand, [_uri((1080, 1350))], 1080, 1350, _uri((300, 110)))
    assert (fields["watermark_side"], fields["watermark_width"]) == expected


# ── Long quotes ──────────────────────────────────────────────────────────────


def _quote_template():
    return {"objects": [
        {"placeholderRole": "scrim", "scrimPad": 200},
        {"placeholderRole": "quoteIcon"},
        {"placeholderRole": "title", "titleGrowMaxHeight": 335, "titleAnchorBottom": 1266, "fontSize": 64, "lineHeight": 0.82, "left": 70, "width": 940},
    ]}


def test_a_long_quote_keeps_the_whole_text_area_and_gets_wider():
    """Owner 2026-12-18: the 188 letters of Gianpiero Lambiase were squeezed into 235 px and hard to read."""
    template = _quote_template()
    assert card_layout.fit_text(template, "a" * 180) is template
    title = card_layout.fit_text(template, "a" * 188)["objects"][2]
    assert title["titleGrowMaxHeight"] == 335 and title["lineHeight"] == 0.82 and title["fontSize"] == 64
    assert title["width"] > 940 and title["left"] + title["width"] / 2 == pytest.approx(540)
    assert card_layout.fit_text(template, "a" * 300)["objects"][2]["titleGrowMaxHeight"] == 1266 - 846
    assert template == _quote_template()


@pytest.mark.parametrize("title_fields, expected", [
    ({"fontSize": 57, "titleGrowMaxHeight": 249}, 74),                              # News Highlight: made for four lines
    ({"fontSize": 76, "titleGrowMaxHeight": 358}, 76),                              # GP News is large already
    ({"fontSize": 57}, 57),                                                         # no area limit: never enlarged
    ({"fontSize": 57, "titleGrowMaxHeight": 249, "titlePreferMaxLines": 2}, 57),    # sized by its own line rule
])
def test_small_headlines_start_larger_inside_the_same_area(title_fields, expected):
    template = {"objects": [{"placeholderRole": "title", "left": 50, "width": 980, **title_fields}]}
    title = card_layout.fit_text(template, "Hamilton takes Ferrari pole in Monza thriller")["objects"][0]
    assert title["fontSize"] == expected
    assert title.get("titleGrowMaxHeight") == title_fields.get("titleGrowMaxHeight") and title["width"] == 980


def test_a_long_news_headline_keeps_its_area():
    news = {"objects": [o for o in _quote_template()["objects"] if o["placeholderRole"] != "quoteIcon"]}
    assert card_layout.fit_text(news, "a" * 300) is news


# ── Car stories ──────────────────────────────────────────────────────────────


def _seen(**over):
    base = dict(people=(), vehicle_present=True, vehicle_kind="car", race_number="44", vehicle_role="main", style="inset",
                confidence=0.95, team="Scuderia Ferrari HP")
    return roles.SeenImage(**{**base, **over})


@pytest.fixture
def drivers(db):
    rows = [("Leclerc", 16, "Ferrari", 2026), ("Hamilton", 44, "Ferrari", 2026), ("Verstappen", 3, "Red Bull Racing", 2026),
            ("Lindblad", 41, "Racing Bulls", 2026), ("Vettel", 44, "Aston Martin", 2022)]
    for surname, number, team, season in rows:
        db.add(F1Driver(surname=surname, full_name=surname, number=number, team_name=team, season=season, team_colour="#000000"))
    db.commit()
    return db


def _names(found):
    return [d.surname for d in found]


def test_driver_of_the_pictured_car_comes_first(drivers):
    assert _names(vehicle_story.story_drivers(drivers, _seen(), "SF-27 set for 17.02.27")) == ["Hamilton", "Leclerc"]


def test_team_is_read_from_the_text_or_the_livery_alone(drivers):
    assert _names(vehicle_story.story_drivers(drivers, _seen(race_number="", team=""), "Red Bull Racing shows its car")) == ["Verstappen"]
    assert _names(vehicle_story.story_drivers(drivers, _seen(race_number="", team="Visa Cash App Racing Bulls"), "")) == ["Lindblad"]


@pytest.mark.parametrize("seen, text", [
    (_seen(race_number="", team=""), "SF-27 set for 17.02.27"),            # nothing names a team
    (_seen(race_number="3", team="Ferrari"), ""),                          # number and livery disagree
    (_seen(race_number="", team=""), "Ferrari and Red Bull Racing clash"),  # two teams
])
def test_unclear_team_gives_no_drivers(drivers, seen, text):
    assert vehicle_story.story_drivers(drivers, seen, text) == []


def test_a_visible_face_is_not_a_car_story():
    def person(face):
        return (roles.SeenPerson("Lewis Hamilton", "number_or_livery", "main", face, 0.1),)

    assert vehicle_story.is_vehicle_story(_seen(people=person(False)))
    assert not vehicle_story.is_vehicle_story(_seen(people=person(True)))
    assert not vehicle_story.is_vehicle_story(_seen(confidence=0.3))


def test_team_survives_the_vision_cache():
    seen = _seen()
    assert roles._parse_seen_image(json.loads(json.dumps(roles._seen_to_dict(seen)))) == seen


@pytest.fixture
def car_story(monkeypatch, drivers, tmp_path):
    source = tmp_path / "source.jpg"
    source.write_bytes(b"source")
    fmt = formats.get_format("real_photo_v1")
    car = SourcePhoto("/car44.jpg", "Hamilton", 7)
    calls = SimpleNamespace(requests=[], cleaned=[])
    edit = LocalEdit(fmt.key, "single_vehicle", ("layout.png", "/car44.jpg", "close.png"), "PROMPT", fmt.request_size, car, None)
    monkeypatch.setattr(service, "local_layout_format", lambda *a: fmt)
    monkeypatch.setattr(roles, "read_source_image", lambda *a: _seen())
    monkeypatch.setattr(service, "make_local_edit", lambda *a, **k: edit)
    monkeypatch.setattr(service, "finalize", lambda image, *a: b"finished")
    monkeypatch.setattr(service, "cleanup", calls.cleaned.append)
    monkeypatch.setattr(vehicle_story, "is_upload_echo", lambda *a: False)
    monkeypatch.setattr(vehicle_story.vehicle_check, "gather_and_verify_vehicles", lambda *a, **k: [car] if k["owner"] == "Hamilton" else [])

    def generate(db, request, **kwargs):
        calls.requests.append(request)
        return SimpleNamespace(image=b"raw", engine="gptcli", meta={})

    monkeypatch.setattr(vehicle_story.visual_engine, "generate_ex", generate)
    job = SimpleNamespace(id=28145, design_analysis_json=None)
    calls.run = lambda: vehicle_story.compose_vehicle_design(
        drivers, SimpleNamespace(id=10), job, source_image_path=str(source), source_text="SF-27 set for 17.02.27", sport="F1")
    return calls


def test_car_story_gets_one_image_of_a_verified_team_car(car_story):
    result = car_story.run()
    assert bytes(result) == b"finished" and result.engine == "chatgpt"
    assert "single_vehicle" in result.engine_note
    assert len(car_story.requests) == 1 and len(car_story.cleaned) == 1


def test_car_story_without_a_verified_photo_makes_no_image(car_story, monkeypatch):
    monkeypatch.setattr(vehicle_story.vehicle_check, "gather_and_verify_vehicles", lambda *a, **k: [])
    assert car_story.run() is None
    assert car_story.requests == []


@pytest.mark.parametrize("subtitle, expected", [(None, b"car"), ("DAVID COULTHARD", None)])
def test_facebook_post_without_a_person_falls_back_to_the_car_story(monkeypatch, tmp_path, subtitle, expected):
    from app.tasks import design_renderer

    monkeypatch.setattr(design_renderer, "_is_likely_speaker_person", lambda *a: False)
    monkeypatch.setattr(design_renderer, "release_read_tx", lambda db: None)
    monkeypatch.setattr("app.services.design_images.extract_two_subjects", lambda *a: (None, None))
    monkeypatch.setattr("app.services.design_images.extract_secondary_subject", lambda *a: None)
    monkeypatch.setattr("app.services.speaker_design.pick_speaker_photos", lambda *a, **k: [])
    monkeypatch.setattr(service, "local_layout_format", lambda *a: None)
    seen = {}
    monkeypatch.setattr(vehicle_story, "compose_vehicle_design", lambda *a, **k: seen.update(k) or b"car")
    job = SimpleNamespace(id=1, design_title="**SF-27** set for **17.02.27**", design_subtitle=subtitle, design_caption=None,
                          ai_generated_caption=None, source_gallery_image_id=None, fanpage_id=10)
    page = SimpleNamespace(id=10, name="Sector One", mode2_gallery_niches=["F1"])
    idea = SimpleNamespace(image_local_path=str(tmp_path / "x.jpg"))

    assert design_renderer._maybe_compose_speaker_design(None, page, job, None, mode="facebook", force=True, idea=idea) == expected
    if expected:
        assert seen["source_image_path"] == idea.image_local_path and seen["sport"] == "F1"


# ── Face in the circle stays visible ─────────────────────────────────────────


def test_hidden_face_share_measures_only_the_face_in_the_circle():
    import numpy as np

    from app.services.local_layout import geometry
    from app.services.local_layout.mattes import Face

    fmt = formats.get_format("real_photo_v1")
    face = Face(box=(400.0, 300.0, 200.0, 250.0), landmarks=(), score=0.9)
    shape, x0, y0 = (1000, 1000, 3), 448, 150
    crop = left, _top, side = geometry._circle_crop(shape, face, fmt.geometry["face_in_circle"])
    zoom = fmt.geometry["circle_diameter"] / side
    person = np.zeros((1350, 1080), np.float32)
    assert geometry._hidden_face_share(person, crop, face, x0, y0, fmt) == 0.0
    middle = int(x0 + (500 - left) * zoom)  # centre column of the face on the card
    person[:, :middle] = 1.0
    assert geometry._hidden_face_share(person, crop, face, x0, y0, fmt) == pytest.approx(0.5, abs=0.02)


@pytest.mark.parametrize("face_left, photo_w", [(400.0, 1000), (700.0, 1000)])  # with room, and near the right edge of the photo
def test_circle_face_stands_in_the_middle_of_the_visible_part(face_left, photo_w):
    """Carlos Sainz stood against the cap of Charles Leclerc with an empty left half (owner 2026-12-19)."""
    import numpy as np

    from app.services.local_layout import geometry
    from app.services.local_layout.mattes import Face

    face = Face(box=(face_left, 300.0, 200.0, 250.0), landmarks=(), score=0.9)
    visible = geometry._ring_mask(550, 275.0)
    visible[:, 400:] = 0.0  # the main person covers the right part of the circle

    def middle(crop):
        left, _top, side = crop
        return (face_left + 100.0 - left) * 550 / side

    before = middle(geometry._circle_crop((1000, photo_w, 3), face, 0.36))
    crop = geometry._circle_crop((1000, photo_w, 3), face, 0.36, visible)
    assert before >= 270
    assert middle(crop) == pytest.approx(205, abs=12)
    assert crop[0] + crop[2] <= photo_w + 150 * crop[2] / 550 + 8  # outside the photo only where the main person covers it


def test_circle_never_shows_an_empty_strip_beside_the_photo():
    from app.services.local_layout import geometry
    from app.services.local_layout.mattes import Face

    visible = geometry._ring_mask(550, 275.0)
    visible[:, 400:] = 0.0
    face = Face(box=(10.0, 300.0, 200.0, 250.0), landmarks=(), score=0.9)  # at the left edge, which stays visible
    left, _top, side = geometry._circle_crop((1000, 1000, 3), face, 0.36, visible)
    assert visible[:, :int(max(0, -left) * 550 / side)].sum() <= 0.011 * visible.sum()
