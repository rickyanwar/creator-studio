"""Pinterest photos stand upright, two models must name them, and the post can get a clearer photo and a long article."""
import io
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from app.services import photo_orientation, photo_restore, pinterest_article, pinterest_identify
from app.services.pinterest_identify import agreed_claim, last_json_object


def _photo(size=(300, 200), box=(20, 120, 280, 180)) -> bytes:
    image = Image.new("RGB", size, (90, 140, 200))
    ImageDraw.Draw(image).rectangle(box, fill=(200, 30, 30))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=95)
    return out.getvalue()


def _as_text(claim):
    return claim and ". ".join(f"{field}: {value}" for field, value in claim.items())


def _answer(**fields):
    return {"person": "", "team": "", "vehicle": "", "season": "", "event": "", **fields}


# ── orientation ──

@pytest.mark.parametrize("letter, degrees", [("A", 0), ("B", 90), ("C", 180), ("D", 270)])
def test_sideways_photo_is_turned_upright(monkeypatch, tmp_path, letter, degrees):
    upright = Image.open(io.BytesIO(_photo()))
    path = tmp_path / "pin.jpg"
    photo_orientation._turned(upright, (360 - degrees) % 360).save(path, quality=95)
    monkeypatch.setattr("app.services.design_images._vision_chat", lambda *a, **k: f'{{"upright": "{letter}", "reason": "road"}}')
    assert photo_orientation.make_upright(path) == (300, 200)
    red, _green, _blue = Image.open(path).convert("RGB").getpixel((150, 150))
    assert red > 150  # the car is at the bottom again


@pytest.mark.parametrize("reply", ['{"upright": null}', "no idea", ""])
def test_photo_stays_untouched_when_nobody_can_tell(monkeypatch, tmp_path, reply):
    path = tmp_path / "pin.jpg"
    path.write_bytes(_photo())
    before = path.read_bytes()
    monkeypatch.setattr("app.services.design_images._vision_chat", lambda *a, **k: reply)
    assert photo_orientation.make_upright(path) is None
    assert path.read_bytes() == before


# ── identification ──

def test_last_json_object_skips_tool_code_before_the_answer():
    raw = 'from PIL import Image\nprint({1: 2})\n<escape>{"identified": true, "person": "Jody Scheckter"}</escape>'
    assert last_json_object(raw, "identified")["person"] == "Jody Scheckter"
    assert last_json_object("{broken", "identified") is None


@pytest.mark.parametrize("first, second, expected", [
    # the real photo of 2026-12-18: same model, two answers
    (_answer(vehicle="Lotus 107B", team="Lotus"), _answer(vehicle="Jordan 195", team="Jordan"), None),
    (_answer(person="Gilles Villeneuve", team="Ferrari", vehicle="Ferrari 126CK", season="1981"),
     _answer(person="G. Villeneuve", team="Scuderia Ferrari", vehicle="Ferrari 126C2", season="1982"),
     "person: Gilles Villeneuve. team: Ferrari"),
    (_answer(person="Kimi Räikkönen", vehicle="McLaren MP4/20", season="2005"),
     _answer(person="Kimi Raikkonen", vehicle="McLaren MP4-20", season="2005"),
     "person: Kimi Räikkönen. vehicle: McLaren MP4/20. season: 2005"),
    (_answer(person="Patrick Tambay", team="Ferrari"), _answer(person="Gilles Villeneuve", team="Ferrari"), None),
    (_answer(person="Alain Prost", team="McLaren"), _answer(person="Alain Prost", team="Renault"), None),
    (_answer(team="Ferrari", season="1982"), _answer(team="Ferrari", season="1982"), None),
])
def test_only_what_both_models_say_is_used(first, second, expected):
    assert _as_text(agreed_claim(first, second)) == expected


@pytest.mark.parametrize("claim, title, description", [
    ({"person": "Ayrton Senna", "team": "Team Lotus"}, "Ayrton Senna, Team Lotus", "Ayrton Senna with Team Lotus."),
    ({"person": "Alain Prost", "vehicle": "McLaren MP4/4", "team": "McLaren", "season": "1988"},
     "Alain Prost, McLaren MP4/4, 1988", "Alain Prost with the McLaren MP4/4 in the 1988 season."),
    ({"vehicle": "Lotus 49", "team": "Gold Leaf"}, "Lotus 49", "The Lotus 49 of Gold Leaf."),
])
def test_title_and_description_hold_only_agreed_facts(claim, title, description):
    assert pinterest_identify.claim_texts(claim) == (title, description)


def test_car_the_models_disagree_about_stays_out_of_the_title():
    first = _answer(person="Ayrton Senna", team="Team Lotus", vehicle="Lotus 98T", season="1986")
    second = _answer(person="Ayrton Senna", team="Team Lotus", vehicle="Lotus 97T", season="1985")
    texts = " ".join(pinterest_identify.claim_texts(agreed_claim(first, second)))
    assert not any(wrong in texts for wrong in ("97T", "98T", "1985", "1986"))


def _models(monkeypatch, **replies):
    """Replace the three models; a missing one is down. Returns the order in which they were asked."""
    from app.services import chatgpt_chain

    asked = []

    def _model(name):
        def _ask(prompt, image_url):
            asked.append(name)
            if name not in replies:
                raise RuntimeError("down")
            return replies[name]
        return _ask

    for name in ("chatgpt", "agy", "codex"):
        monkeypatch.setattr(chatgpt_chain, f"_ask_{name}", _model(name))
    monkeypatch.setattr("app.services.ai_caption.log_ai_copy_event", lambda **k: None)
    return asked


_PROST = '{"identified": true, "person": "Alain Prost", "vehicle": "McLaren MP4/4", "confidence": 95}'


@pytest.mark.parametrize("replies, asked, claim", [
    ({"chatgpt": _PROST, "agy": _PROST, "codex": _PROST}, ["chatgpt", "agy"], "person: Alain Prost. vehicle: McLaren MP4/4"),
    ({"agy": _PROST, "codex": _PROST}, ["chatgpt", "agy", "codex"], "person: Alain Prost. vehicle: McLaren MP4/4"),
    ({"codex": _PROST}, ["chatgpt", "agy", "codex"], None),  # one opinion is not enough
    ({"chatgpt": '{"identified": false}', "agy": _PROST}, ["chatgpt"], None),
])
def test_two_models_are_asked_in_the_owners_order(monkeypatch, replies, asked, claim):
    order = _models(monkeypatch, **replies)
    assert _as_text(pinterest_identify.identify_twice(_photo(), "F1")) == claim
    assert order == asked


def test_article_falls_back_to_agy_then_codex(monkeypatch):
    order = _models(monkeypatch, agy="not json", codex='{"article": "Text."}')
    assert pinterest_article._generate("prompt", 2) == "Text."
    assert order == ["chatgpt", "agy", "codex"]


# ── article ──

def test_sentences_with_unknown_numbers_are_removed():
    article = "The Lotus 79 raced in 1978. It won 23 races.\n\nIt shaped the 1970s. Andretti led."
    assert pinterest_article.keep_supported_sentences(article, "Lotus 79, 1978 season") == (
        "The Lotus 79 raced in 1978.\n\nIt shaped the 1970s. Andretti led."
    )


def test_article_needs_facts_and_enough_text(monkeypatch):
    args = dict(title="Lotus 79", description="A Lotus.", niche="F1", language="en", fanpage_id=2)
    monkeypatch.setattr(pinterest_article, "wikipedia_notes", lambda query: "")
    assert pinterest_article.write_article(**args) is None
    monkeypatch.setattr(pinterest_article, "wikipedia_notes", lambda query: "Notes")
    monkeypatch.setattr(pinterest_article, "_generate", lambda prompt, fanpage_id: "word " * 20)
    assert pinterest_article.write_article(**args) is None
    monkeypatch.setattr(pinterest_article, "_generate", lambda prompt, fanpage_id: "word " * 100)
    assert len(pinterest_article.write_article(**args).split()) == 100
    monkeypatch.setattr(pinterest_article, "_generate", lambda prompt, fanpage_id: "word " * 300)
    assert len(pinterest_article.write_article(**args).split()) == 300


def test_sentences_that_describe_the_photo_are_removed():
    article = (
        "Alain Prost is pictured with McLaren-Honda, the team of his best years. He won four titles.\n\n"
        "In this photo he smiles. McLaren won 15 of 16 races."
    )
    assert pinterest_article.drop_photo_talk(article) == "He won four titles.\n\nMcLaren won 15 of 16 races."
    assert pinterest_article.drop_photo_talk(
        "Seen here at Silverstone.\n\nThe picture of consistency, he won again."
    ) == "The picture of consistency, he won again."


def test_prompt_asks_for_a_short_story_without_photo_talk():
    assert "120 to 170 words" in pinterest_article._PROMPT
    assert "pictured" in pinterest_article._PROMPT
    formatted = pinterest_article._PROMPT.format(
        niche="F1", title="t", description="d", notes="n", language="British English",
    )
    assert '{"article":' in formatted


def test_article_keeps_the_hashtags_of_the_short_caption():
    assert pinterest_article.with_hashtags_of("Long.", "Short text.\n\n#F1 #Lotus79") == "Long.\n\n#F1 #Lotus79"
    assert pinterest_article.with_hashtags_of("Long.", "Short text.") == "Long."


@pytest.mark.parametrize("language, country, expected", [
    ("en", "GB", "British English"), ("en", None, "British English"), ("en", "US", "American English"), ("fr", "FR", "fr"),
])
def test_article_language(language, country, expected):
    assert pinterest_article.article_language(language, country) == expected


# ── clearer photo ──

def _restore(monkeypatch, tmp_path, edited: bytes):
    source = tmp_path / "pin.jpg"
    source.write_bytes(_photo())
    seen = {}

    def _generate(db, request, **kwargs):
        seen.update(size=request.size, engines=kwargs["engines"])
        return SimpleNamespace(image=edited)

    monkeypatch.setattr("app.services.visual_engine.generate_ex", _generate)
    monkeypatch.setattr("app.services.speaker_design.face_info", lambda image_bytes: None)
    path, problem = photo_restore.restore_photo(None, str(source), fanpage_id=2, out_dir=tmp_path / "designs")
    return path, problem, seen


def test_clearer_photo_keeps_the_shape_of_the_original(monkeypatch, tmp_path):
    path, problem, seen = _restore(monkeypatch, tmp_path, _photo((600, 400), (40, 240, 560, 360)))
    assert problem == "" and Image.open(path).size == (600, 400)
    assert seen == {"size": "1536x1024", "engines": ("9router",)}


@pytest.mark.parametrize("edited, reason", [
    (_photo((400, 500), (40, 300, 360, 450)), "shape"),          # cropped to a portrait card
    (_photo((600, 400), (40, 20, 560, 140)), "picture changed"),  # the car moved
])
def test_changed_photo_is_thrown_away(monkeypatch, tmp_path, edited, reason):
    path, problem, _seen = _restore(monkeypatch, tmp_path, edited)
    assert path is None and reason in problem


# ── posting ──

@pytest.mark.parametrize("restored, article", [("/designs/restored_1.jpg", "Long article."), (None, None)])
def test_direct_post_uses_the_results_or_falls_back(monkeypatch, tmp_path, restored, article):
    from unittest.mock import MagicMock
    from app.models.publish_jobs import PublishJobStatus
    from app.models.target_fanpages import PublishMode
    from app.tasks import design_renderer

    job = SimpleNamespace(id=1, design_title="Lotus 79", design_caption="Short.", ai_generated_caption="Short.\n\n#F1")
    fanpage = SimpleNamespace(
        id=2, name="Archive", mode2_gallery_niches=["F1"], pinterest_ai_restore=True, pinterest_long_article=True,
        pinterest_publish_mode=PublishMode.manual_review,
    )
    photo = SimpleNamespace(id=7, local_path="/gallery/7.jpg", public_url="https://x/7.jpg")
    monkeypatch.setattr(design_renderer, "settings", SimpleNamespace(storage_base_path=str(tmp_path), storage_base_url="https://x"))
    monkeypatch.setattr("app.services.photo_restore.restore_photo", lambda *a, **k: (restored, "" if restored else "quota"))
    monkeypatch.setattr("app.services.pinterest_article.write_article", lambda **k: article)
    monkeypatch.setattr("app.services.fb_share.group_jobs.is_group_only", lambda *a, **k: False)
    design_renderer._post_pinterest_photo(MagicMock(), job, fanpage, photo, "test")

    assert job.status == PublishJobStatus.pending_publish
    assert job.design_image_path == (restored or "/gallery/7.jpg")
    assert job.design_image_url == ("https://x/designs/restored_1.jpg" if restored else "https://x/7.jpg")
    assert job.ai_generated_caption == ("Long article.\n\n#F1" if article else "Short.\n\n#F1")


def test_short_text_is_used_where_the_article_does_not_fit():
    from app.services.social_delivery_dispatch import _short_pinterest_caption

    job = SimpleNamespace(content_type="pinterest_content", design_caption="Short.")
    assert _short_pinterest_caption(SimpleNamespace(publish_job=job)) == "Short."
    job.content_type = "news_content"
    assert _short_pinterest_caption(SimpleNamespace(publish_job=job)) is None


def test_pinterest_photos_are_not_gallery_photos():
    from app.services.gallery_filters import not_pinterest

    assert "source_engine !=" in str(not_pinterest())
