"""Tests for cross-source per-brand quote deduplication (Mode 3 and Mode 6)."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import DefaultClause

from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.facebook_photo_sources import FacebookPhotoSource
from app.models.fanpage_sources import FanpageSource
from app.models.gallery import GalleryImage
from app.models.ig_sources import IGSource
from app.models.posts import Post
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.radar import DecisionStatus, RadarStory, RadarStoryDecision
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services import facebook_photo_source as source_svc
from app.services import quote_dedup
from app.services.facebook_photo_source import FacebookPhotoCandidate, _DownloadedPhoto
from app.services.ig_content_classifier import PostAnalysis
from app.tasks import facebook_photo, ig_recreate

sqlite3.register_adapter(list, json.dumps)


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _compile_pg_types(type_, compiler, **kw):
    return "TEXT"


CLARKSON_SHORT = (
    "Today he lives as a tax exile in a soulless apartment in Monaco, "
    "which must be a bit like being dead."
)
CLARKSON_LONG = (
    "He didn't spend much time getting an education, and today he lives as a "
    "tax exile in a soulless apartment in Monaco, which must be a bit like "
    "being dead. He has a weird view of the world because he seems to get his "
    "opinions from an algorithm."
)


def _patch_server_default(column, default_sql: str):
    return patch.object(column, "server_default", DefaultClause(text(default_sql)))


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    with _patch_server_default(GalleryImage.__table__.c.attributes, "'{}'"):
        for model in (
            TargetFanpage,
            FacebookPhotoSource,
            GalleryImage,
            FacebookPhotoIdea,
            PublishJob,
            RadarStory,
            RadarStoryDecision,
        ):
            model.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        @event.listens_for(session, "before_flush")
        def _defaults(sess, context, instances):
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            for obj in sess.new:
                if isinstance(obj, PublishJob):
                    if obj.created_at is None:
                        obj.created_at = now
                    if obj.is_deleted is None:
                        obj.is_deleted = False
                if isinstance(obj, FacebookPhotoIdea) and obj.created_at is None:
                    obj.created_at = now

        monkeypatch.setattr(session, "close", lambda: None)
        yield session
    engine.dispose()


def _analysis(ctype: str, text_value: str, speaker: str = "Jeremy Clarkson") -> PostAnalysis:
    return PostAnalysis(
        type=ctype,
        text=text_value,
        speaker=speaker,
        main_subject=speaker,
        secondary_kind="none",
        secondary="",
        inset_context="",
        inset_query="",
        inset_contexts=(),
        moment_summary="quote card",
        radio_lines=(),
        weather="none",
    )


def _make_marker(db, fanpage_id: int, fbid: str) -> GalleryImage:
    gi = GalleryImage(
        keyword=f"facebook_photo:{fanpage_id}:{fbid}",
        source_image_url=f"https://cdn/{fbid}.jpg#facebook_photo:{fanpage_id}:{fbid}",
        local_path=f"/tmp/{fbid}.jpg",
        public_url=f"https://example.test/{fbid}.jpg",
        width=800,
        height=800,
        source_engine="facebook_photo",
        is_used=True,
        is_deleted=True,
    )
    db.add(gi)
    db.flush()
    return gi


def _setup_ig_mocks(db, monkeypatch, image_path, analysis, *, translate_fn=None):
    post = SimpleNamespace(
        id=1, ig_source_id=1, image_local_paths=[str(image_path)], original_caption="",
    )
    link = SimpleNamespace(ig_recreate_enabled=True, visual_engine_override=None)
    ig_source = SimpleNamespace(id=1, niche="F1")
    real_query = db.query

    def wrapped_query(*entities, **kwargs):
        if len(entities) == 1 and entities[0] in (Post, FanpageSource, IGSource):
            row = {Post: post, FanpageSource: link, IGSource: ig_source}[entities[0]]
            q = MagicMock()
            q.filter_by.return_value.first.return_value = row
            return q
        return real_query(*entities, **kwargs)

    monkeypatch.setattr(db, "query", wrapped_query)
    monkeypatch.setattr(ig_recreate, "SessionLocal", lambda: db)
    monkeypatch.setattr("app.services.local_layout.adapters.fanpage_niches", lambda *a, **kw: ["F1"])
    monkeypatch.setattr("app.services.ig_content_classifier.analyze_ig_post", lambda *a, **kw: analysis)
    if translate_fn is not None:
        monkeypatch.setattr(ig_recreate, "_translate_quote", translate_fn)
    monkeypatch.setattr(ig_recreate.render_ig_recreate, "delay", MagicMock())
    monkeypatch.setattr(ig_recreate.render_ig_recreate, "apply_async", MagicMock())


def test_is_same_quote_matches_and_boundaries():
    assert quote_dedup.is_same_quote(CLARKSON_SHORT, CLARKSON_LONG) is True
    assert quote_dedup.is_same_quote(CLARKSON_LONG, CLARKSON_SHORT) is True

    different_clarkson = (
        "Formula One needs louder engines and proper gravel traps back on every classic circuit."
    )
    assert quote_dedup.is_same_quote(CLARKSON_SHORT, different_clarkson) is False

    assert quote_dedup.is_same_quote("Box, box", "Box, box, stay out this lap") is False
    assert quote_dedup.is_same_quote("Box, box", "Box, box") is False

    styled = (
        "“**TODAY HE LIVES** as a TAX EXILE in a soulless apartment in Monaco, "
        "which must be a bit like being dead?!”"
    )
    assert quote_dedup.is_same_quote(CLARKSON_SHORT, styled) is True

    seven_a = "alpha beta gamma delta epsilon zeta eta theta iota kappa"
    seven_b = "one beta gamma delta epsilon zeta eta theta nine ten"
    assert quote_dedup.is_same_quote(seven_a, seven_b) is False

    assert quote_dedup.is_same_quote("one two three four five", "someone two three four five six") is False


def test_find_repeated_quote_jobs_and_filters(db):
    now = datetime(2026, 12, 20, 12, 0, 0)
    db.add_all([TargetFanpage(id=1, name="Brand A"), TargetFanpage(id=2, name="Brand B")])
    recent_job = PublishJob(
        id=10, fanpage_id=1, content_type=ContentType.facebook_recreate,
        design_title=CLARKSON_SHORT, status=PublishJobStatus.published,
        created_at=now - timedelta(days=1), is_deleted=False,
    )
    ignored_jobs = [
        PublishJob(
            id=11, fanpage_id=1, design_title=CLARKSON_SHORT,
            status=PublishJobStatus.published, created_at=now - timedelta(days=4), is_deleted=False,
        ),
        PublishJob(
            id=12, fanpage_id=2, design_title=CLARKSON_SHORT,
            status=PublishJobStatus.published, created_at=now - timedelta(days=1), is_deleted=False,
        ),
        PublishJob(
            id=13, fanpage_id=1, design_title=CLARKSON_SHORT,
            status=PublishJobStatus.failed, created_at=now - timedelta(days=1), is_deleted=False,
        ),
        PublishJob(
            id=14, fanpage_id=1, design_title=CLARKSON_SHORT,
            status=PublishJobStatus.skipped, created_at=now - timedelta(days=1), is_deleted=False,
        ),
        PublishJob(
            id=15, fanpage_id=1, design_title=CLARKSON_SHORT,
            status=PublishJobStatus.published, created_at=now - timedelta(days=1), is_deleted=True,
        ),
    ]
    db.add_all([recent_job, *ignored_jobs])
    db.commit()

    assert quote_dedup.find_repeated_quote(db, 1, ("", CLARKSON_LONG), now=now) == "job 10"
    assert quote_dedup.find_repeated_quote(db, 2, (CLARKSON_LONG,), now=now) == "job 12"

    recent_job.status = PublishJobStatus.failed
    db.commit()
    assert quote_dedup.find_repeated_quote(db, 1, (CLARKSON_LONG,), now=now) is None


def test_find_repeated_quote_ideas_and_flags(db):
    now = datetime(2026, 12, 20, 12, 0, 0)
    db.add(TargetFanpage(id=1, name="Brand A"))
    gi = _make_marker(db, 1, "501")
    idea = FacebookPhotoIdea(
        id=21, fanpage_id=1, gallery_image_id=gi.id, category="quote",
        design_title=CLARKSON_SHORT, status="pending", created_at=now - timedelta(hours=2),
    )
    db.add(idea)
    db.commit()

    assert quote_dedup.find_repeated_quote(db, 1, (CLARKSON_LONG,), now=now) == "idea 21"
    assert quote_dedup.find_repeated_quote(db, 1, (CLARKSON_LONG,), now=now, exclude_idea_id=21) is None
    assert quote_dedup.find_repeated_quote(db, 1, (CLARKSON_LONG,), now=now, include_ideas=False) is None


def test_build_downloaded_idea_skips_repeated_and_keeps_new(db, tmp_path, monkeypatch):
    fp = TargetFanpage(
        id=1, name="Sector One", mode2_gallery_niches=[], facebook_photo_topic_filter=None, is_active=True,
    )
    db.add(fp)
    db.add(PublishJob(
        id=30, fanpage_id=1, content_type=ContentType.ig_recreate,
        design_title=CLARKSON_SHORT, status=PublishJobStatus.published,
    ))
    db.commit()

    settings = SimpleNamespace(storage_base_path=str(tmp_path), storage_base_url="https://example.test/media")
    monkeypatch.setattr("app.config.get_settings", lambda: settings)

    def run_build(fbid: str, quote_text: str, localize_mock):
        img_file = tmp_path / f"{fbid}.jpg"
        img_file.write_bytes(b"img")
        item = _DownloadedPhoto(f"https://cdn/{fbid}.jpg", str(img_file), f"{fbid}.jpg", 800, 800)
        cand = FacebookPhotoCandidate(fbid=fbid, image_url=item.source_url, alt_text="", viewer_size=(800, 800))
        monkeypatch.setattr(
            "app.services.facebook_content_classifier.classify_facebook_photo",
            lambda *a, **kw: {"type": "quote", "quote": quote_text, "speaker": "Jeremy Clarkson", "on_topic": True},
        )
        monkeypatch.setattr(source_svc, "_localize_title", localize_mock)
        return source_svc._build_downloaded_idea(db, fp, cand, source_id=1, item=item, niche="F1", settings=settings)

    localize_raw_repeat = MagicMock(side_effect=AssertionError("should skip before localize"))
    assert run_build("101", CLARKSON_LONG, localize_raw_repeat) is None
    localize_raw_repeat.assert_not_called()

    localize_translated_repeat = MagicMock(return_value=CLARKSON_SHORT)
    assert run_build("102", "Aujourd'hui il vit en exil fiscal dans un appartement sans ame.", localize_translated_repeat) is None
    localize_translated_repeat.assert_called_once()
    assert db.query(FacebookPhotoIdea).count() == 0
    assert [g.keyword for g in db.query(GalleryImage).order_by(GalleryImage.id.asc()).all()] == [
        "facebook_photo:1:101", "facebook_photo:1:102",
    ]

    localize_new = MagicMock(side_effect=lambda ctype, text, fanpage: text)
    fresh_quote = "The car felt alive through Copse and Maggotts on the final qualifying run."
    idea = run_build("103", fresh_quote, localize_new)
    assert idea is not None
    assert idea.category == "quote"
    assert idea.design_title == fresh_quote
    assert db.query(FacebookPhotoIdea).count() == 1


def test_consume_one_skips_repeated_idea_without_ai_and_consumes_next(db, monkeypatch):
    fp = TargetFanpage(
        id=1, name="Sector One", facebook_photo_publish_mode=PublishMode.manual_review, is_active=True,
    )
    db.add(fp)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(PublishJob(
        id=40, fanpage_id=1, content_type=ContentType.facebook_recreate,
        design_title=CLARKSON_SHORT, status=PublishJobStatus.published, created_at=now - timedelta(hours=5),
    ))
    gi1, gi2 = _make_marker(db, 1, "601"), _make_marker(db, 1, "602")
    fresh_quote = "We need better pace on Sunday if we want to fight for the podium."
    repeated_idea = FacebookPhotoIdea(
        id=51, fanpage_id=1, gallery_image_id=gi1.id, category="quote",
        design_title=CLARKSON_LONG, design_subtitle="Jeremy Clarkson",
        status="pending", created_at=now - timedelta(hours=2),
    )
    fresh_idea = FacebookPhotoIdea(
        id=52, fanpage_id=1, gallery_image_id=gi2.id, category="quote",
        design_title=fresh_quote, design_subtitle="Charles Leclerc",
        status="pending", created_at=now - timedelta(hours=1),
    )
    db.add_all([repeated_idea, fresh_idea])
    db.commit()

    gen_caption = MagicMock(return_value=("Fresh caption", "gemini"))
    monkeypatch.setattr("app.services.ai_caption.build_caption_prompt", lambda *a, **kw: "Prompt")
    monkeypatch.setattr("app.services.ai_caption.generate_caption", gen_caption)
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: None)

    assert facebook_photo._consume_one(db, fp) is True
    gen_caption.assert_called_once()
    db.refresh(repeated_idea)
    db.refresh(fresh_idea)
    assert repeated_idea.status == "used" and repeated_idea.used_at is not None
    assert fresh_idea.status == "used" and fresh_idea.used_at is not None
    jobs = db.query(PublishJob).order_by(PublishJob.id.asc()).all()
    assert [j.design_title for j in jobs] == [CLARKSON_SHORT, fresh_quote]


def test_consume_one_does_not_drop_pending_idea_for_another_pending_idea(db, monkeypatch):
    fp = TargetFanpage(
        id=1, name="Sector One", facebook_photo_publish_mode=PublishMode.manual_review, is_active=True,
    )
    db.add(fp)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    gi1, gi2 = _make_marker(db, 1, "701"), _make_marker(db, 1, "702")
    first = FacebookPhotoIdea(
        id=61, fanpage_id=1, gallery_image_id=gi1.id, category="quote",
        design_title=CLARKSON_SHORT, design_subtitle="Jeremy Clarkson",
        status="pending", created_at=now - timedelta(hours=2),
    )
    second = FacebookPhotoIdea(
        id=62, fanpage_id=1, gallery_image_id=gi2.id, category="quote",
        design_title=CLARKSON_LONG, design_subtitle="Jeremy Clarkson",
        status="pending", created_at=now - timedelta(hours=1),
    )
    db.add_all([first, second])
    db.commit()

    monkeypatch.setattr("app.services.ai_caption.build_caption_prompt", lambda *a, **kw: "Prompt")
    monkeypatch.setattr("app.services.ai_caption.generate_caption", lambda *a, **kw: ("Caption", "gemini"))
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: None)

    assert facebook_photo._consume_one(db, fp) is True
    db.refresh(first)
    db.refresh(second)
    assert first.status == "used"
    assert second.status == "pending"
    assert db.query(PublishJob).filter_by(fanpage_id=1).count() == 1


def test_ig_recreate_skips_repeated_quote_decision(db, tmp_path, monkeypatch):
    image = tmp_path / "0.jpg"
    image.write_bytes(b"jpeg")
    fp = TargetFanpage(id=1, name="Sector One", ig_recreate_enabled=True, visual_engine="template", is_active=True)
    existing_job = PublishJob(
        id=70, post_id=99, fanpage_id=1, content_type=ContentType.facebook_recreate,
        design_title=CLARKSON_SHORT, status=PublishJobStatus.published,
    )
    quote_decision = RadarStoryDecision(
        id=1, story_id=1, fanpage_id=1, rule="fast", status=DecisionStatus.DISPATCHED,
    )
    db.add_all([fp, existing_job, quote_decision])
    db.commit()

    translate_spy = MagicMock(side_effect=AssertionError("should skip before translate"))
    _setup_ig_mocks(db, monkeypatch, image, _analysis("quote", CLARKSON_LONG), translate_fn=translate_spy)
    ig_recreate.recreate_post_for_fanpage.run(1, 1, radar_decision_id=1)

    translate_spy.assert_not_called()
    db.refresh(quote_decision)
    assert quote_decision.status == DecisionStatus.SKIPPED_DEDUP
    assert quote_decision.reason == "same quote as job 70"
    assert db.query(PublishJob).filter_by(post_id=1, fanpage_id=1).first() is None


def test_ig_recreate_skips_post_translation_quote_repeat(db, tmp_path, monkeypatch):
    image = tmp_path / "0.jpg"
    image.write_bytes(b"jpeg")
    fp = TargetFanpage(id=1, name="Sector One", ig_recreate_enabled=True, visual_engine="template", is_active=True)
    existing_job = PublishJob(
        id=71, post_id=99, fanpage_id=1, content_type=ContentType.facebook_recreate,
        design_title=CLARKSON_SHORT, status=PublishJobStatus.published,
    )
    quote_decision = RadarStoryDecision(
        id=3, story_id=3, fanpage_id=1, rule="fast", status=DecisionStatus.DISPATCHED,
    )
    db.add_all([fp, existing_job, quote_decision])
    db.commit()

    french = "Aujourd'hui il vit en exil fiscal dans un appartement sans ame."
    _setup_ig_mocks(
        db, monkeypatch, image, _analysis("quote", french),
        translate_fn=lambda text, fanpage: CLARKSON_SHORT,
    )
    ig_recreate.recreate_post_for_fanpage.run(1, 1, radar_decision_id=3)

    db.refresh(quote_decision)
    assert quote_decision.status == DecisionStatus.SKIPPED_DEDUP
    assert quote_decision.reason == "same quote as job 71"
    assert db.query(PublishJob).filter_by(post_id=1, fanpage_id=1).first() is None


def test_ig_recreate_news_not_checked_by_quote_dedup(db, tmp_path, monkeypatch):
    image = tmp_path / "0.jpg"
    image.write_bytes(b"jpeg")
    fp = TargetFanpage(id=1, name="Sector One", ig_recreate_enabled=True, visual_engine="template", is_active=True)
    existing_job = PublishJob(
        id=72, post_id=99, fanpage_id=1, content_type=ContentType.facebook_recreate,
        design_title=CLARKSON_SHORT, status=PublishJobStatus.published,
    )
    news_decision = RadarStoryDecision(
        id=2, story_id=2, fanpage_id=1, rule="fast", status=DecisionStatus.DISPATCHED,
    )
    db.add_all([fp, existing_job, news_decision])
    db.commit()

    _setup_ig_mocks(db, monkeypatch, image, _analysis("news", CLARKSON_SHORT, speaker=""))
    monkeypatch.setattr("app.services.source_headline.source_headline", lambda text, fanpage: text)
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: SimpleNamespace(id=1, category="news"))
    monkeypatch.setattr("app.services.ai_caption.build_caption_prompt", lambda *a, **kw: "Prompt")
    monkeypatch.setattr("app.services.ai_caption.generate_caption", lambda *a, **kw: ("News caption", "gemini"))
    dedup_spy = MagicMock(side_effect=AssertionError("news must not be checked"))
    monkeypatch.setattr("app.services.quote_dedup.find_repeated_quote", dedup_spy)

    ig_recreate.recreate_post_for_fanpage.run(1, 1, radar_decision_id=2)
    dedup_spy.assert_not_called()
    db.refresh(news_decision)
    assert news_decision.status == DecisionStatus.CREATED
    assert news_decision.publish_job_id is not None
