"""Tests for Mode 6 source engagement threshold selection, persistence, FIFO ordering, lanes, and routing."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import DefaultClause

from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.facebook_photo_sources import FacebookPhotoSource
from app.models.facebook_photo_watches import FacebookPhotoWatch
from app.models.fb_group_share import FbShareBrandSettings, FbShareGroupJob, FbShareItem, FbShareLane
from app.models.gallery import GalleryImage
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.radar import RadarStoryDecision
from app.models.social_publishing import PublishDelivery, SocialDestination
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services import facebook_photo_engagement as engagement_svc
from app.services import facebook_photo_source as source_svc
from app.services.facebook_photo_engagement import FacebookPhotoEngagement
from app.services.facebook_photo_source import FacebookPhotoCandidate, _DownloadedPhoto
from app.services.fb_share import lanes
from app.services.fb_share.brand_settings import set_brand_share
from app.services.fb_share.feeder import collect_published_items
from app.tasks import design_renderer, facebook_photo
from app.tasks.celery_app import celery_app

sqlite3.register_adapter(list, json.dumps)


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _compile_pg_types(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    with (
        patch_server_default(SocialDestination.__table__.c.supported_media, "'[]'"),
        patch_server_default(GalleryImage.__table__.c.attributes, "'{}'"),
    ):
        for model in (
            TargetFanpage,
            SocialDestination,
            FacebookPhotoSource,
            FacebookPhotoWatch,
            GalleryImage,
            FacebookPhotoIdea,
            PublishJob,
            RadarStoryDecision,
            PublishDelivery,
            FbShareBrandSettings,
            FbShareLane,
            FbShareGroupJob,
            FbShareItem,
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
                if isinstance(obj, FbShareGroupJob) and obj.created_at is None:
                    obj.created_at = now

        monkeypatch.setattr(session, "close", lambda: None)
        yield session
    engine.dispose()


def patch_server_default(column, default_sql: str):
    from unittest.mock import patch

    return patch.object(column, "server_default", DefaultClause(text(default_sql)))


def _candidate(fbid: str) -> FacebookPhotoCandidate:
    return FacebookPhotoCandidate(
        fbid=fbid,
        image_url=f"https://scontent.example.fbcdn.net/{fbid}.jpg",
        alt_text=f"Alt {fbid}",
        viewer_size=(800, 800),
    )


def _eng(fbid: str, likes: int | None, *, comments: int | None = 5, reactions: int | None = None) -> FacebookPhotoEngagement:
    return FacebookPhotoEngagement(
        post_url=f"https://www.facebook.com/gpfansglobal/posts/900{fbid}",
        likes=likes,
        comments=comments,
        reactions=reactions if reactions is not None else likes,
    )


def test_no_engagement_fetch_when_threshold_none_queue_full_or_source_inactive(db, monkeypatch):
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    db.add(fp)
    db.add_all([
        FacebookPhotoSource(id=1, fanpage_id=1, page_url="active_none", is_active=True, minimum_likes=None),
        FacebookPhotoSource(id=2, fanpage_id=1, page_url="inactive_threshold", is_active=False, minimum_likes=50),
    ])
    db.commit()

    candidates = [_candidate("101"), _candidate("102")]
    fetch_candidates = MagicMock(return_value=candidates)
    fetch_eng = MagicMock(side_effect=AssertionError("fetch_photo_engagement must not be called"))
    build_calls = []

    def fake_build(session, fanpage, candidate, source_id):
        build_calls.append((candidate.fbid, source_id))
        return True

    monkeypatch.setattr(source_svc, "fetch_photo_candidates", fetch_candidates)
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fetch_eng)
    monkeypatch.setattr(source_svc, "build_idea_from_candidate", fake_build)

    created = facebook_photo._topup_queue(db, fp)
    assert created == 2
    assert build_calls == [("101", 1), ("102", 1)]
    assert [c.args[0] for c in fetch_candidates.call_args_list] == ["active_none"]
    fetch_eng.assert_not_called()

    # Full queue: the source with a threshold is still remembered and checked, but nothing is built.
    db.add(FacebookPhotoSource(id=3, fanpage_id=1, page_url="active_with_threshold", is_active=True, minimum_likes=100))
    for i in range(facebook_photo._MIN_QUEUE_SIZE):
        db.add(FacebookPhotoIdea(fanpage_id=1, gallery_image_id=i + 1, category="news", design_title=f"Existing {i}"))
    db.commit()

    fetch_candidates.reset_mock()
    fetch_eng.side_effect = lambda page_url, fbid, **kwargs: _eng(fbid, 500)
    assert facebook_photo._topup_queue(db, fp) == 0
    assert [c.args[0] for c in fetch_candidates.call_args_list] == ["active_with_threshold"]
    assert [(w.source_id, w.fbid, w.last_count) for w in db.query(FacebookPhotoWatch)] == [(3, "101", 500), (3, "102", 500)]
    assert len(build_calls) == 2


def test_sort_descending_ties_preserve_discovery_order_threshold_equality_and_batch_bounds(db, monkeypatch):
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    db.add(fp)
    db.add(FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=100))
    # 3 existing pending ideas -> queue limit allows at most 2 new ideas (_MIN_QUEUE_SIZE = 5).
    for i in range(3):
        db.add(FacebookPhotoIdea(fanpage_id=1, gallery_image_id=i + 1, category="news", design_title=f"Old {i}"))
    db.commit()

    # 9 candidates: one more than _MAX_CHECKS_PER_SOURCE (8).
    raw = [_candidate(str(i)) for i in range(1, 10)]
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", MagicMock(return_value=raw))

    tx_states_during_fetch = []
    eng_map = {
        "1": _eng("1", 100),   # exact threshold equality
        "2": _eng("2", 300),   # tie #1 (earlier in discovery order)
        "3": _eng("3", 99),    # below threshold
        "4": _eng("4", 500),   # highest
        "5": _eng("5", 300),   # tie #2 (later in discovery order)
        "6": None,             # unknown
        "7": _eng("7", 10),
        "8": _eng("8", 20),
        "9": _eng("9", 9999),  # beyond the checks per tick, must not be checked yet
    }

    def fake_fetch_eng(page_url, fbid, **kwargs):
        tx_states_during_fetch.append(db.in_transaction())
        return eng_map[fbid]

    built = []

    def fake_build(session, fanpage, candidate, source_id, engagement=None):
        built.append((candidate.fbid, source_id, engagement))
        return True

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_fetch_eng)
    monkeypatch.setattr(source_svc, "build_idea_from_candidate", fake_build)

    created = facebook_photo._topup_queue(db, fp)
    assert created == 2
    # DB transaction stayed closed during every engagement fetch.
    assert tx_states_during_fetch == [False] * 8
    # Top 2 eligible (4: 500 likes, 2: 300 likes before tie 5) queued; remaining eligible not built.
    assert [(fbid, eng.likes) for fbid, _, eng in built] == [("4", 500), ("2", 300)]


def test_ties_and_exact_threshold_all_fit_in_empty_queue(db, monkeypatch):
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    db.add(fp)
    db.add(FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=100))
    db.commit()

    raw = [_candidate("10"), _candidate("20"), _candidate("30"), _candidate("40")]
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", MagicMock(return_value=raw))
    eng_map = {
        "10": _eng("10", 100),  # equal to threshold
        "20": _eng("20", 250),  # tie first
        "30": _eng("30", 250),  # tie second
        "40": _eng("40", 99),   # below
    }
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", lambda page_url, fbid, **kwargs: eng_map[fbid])

    built = []
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        lambda session, fanpage, candidate, source_id, engagement=None: built.append(candidate.fbid) or True,
    )

    assert facebook_photo._topup_queue(db, fp) == 3
    assert built == ["20", "30", "10"]


def test_unknown_and_below_threshold_never_download_or_mark_seen_and_source_rotates(
    db, tmp_path, monkeypatch,
):
    fp = TargetFanpage(id=1, name="Brand", mode2_gallery_niches=[], facebook_photo_topic_filter=None, is_active=True)
    db.add(fp)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    s1 = FacebookPhotoSource(id=1, fanpage_id=1, page_url="page_one", is_active=True, minimum_likes=100, last_fetched_at=now - timedelta(days=2))
    s2 = FacebookPhotoSource(id=2, fanpage_id=1, page_url="page_two", is_active=True, minimum_likes=100, last_fetched_at=now - timedelta(days=1))
    db.add_all([s1, s2])
    db.commit()

    downloaded_file = tmp_path / "dl.jpg"
    downloaded_file.write_bytes(b"img")
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(storage_base_path=str(tmp_path), storage_base_url="https://example.test/media"),
    )

    download_mock = MagicMock(return_value=_DownloadedPhoto("https://cdn/x.jpg", str(downloaded_file), "dl.jpg", 800, 800))
    classify_mock = MagicMock(return_value={"type": "news", "headline": "Driver wins", "on_topic": True})
    localize_mock = MagicMock(return_value="Driver wins")
    record_seen_spy = MagicMock(wraps=source_svc._record_seen)

    monkeypatch.setattr(source_svc, "_download_photo", download_mock)
    monkeypatch.setattr("app.services.facebook_content_classifier.classify_facebook_photo", classify_mock)
    monkeypatch.setattr(source_svc, "_localize_title", localize_mock)
    monkeypatch.setattr(source_svc, "_record_seen", record_seen_spy)

    def fake_grid(page_url, limit=6, skip_fbids=None):
        if page_url == "page_one":
            return [_candidate("1"), _candidate("2"), _candidate("3"), _candidate("4")]
        return [_candidate("5")]

    def fake_eng(page_url, fbid, **kwargs):
        if fbid == "1":
            raise RuntimeError("transient provider error")
        if fbid == "2":
            return _eng("2", None, comments=40, reactions=None)  # no readable count -> reject
        if fbid == "3":
            return _eng("3", 60, comments=20, reactions=90)      # 90 reactions < 100 -> reject
        if fbid == "4":
            return None                                          # unknown engagement -> reject
        if fbid == "5":
            return _eng("5", 150, comments=12, reactions=200)    # eligible after provider failure / source rotation
        return None

    monkeypatch.setattr(source_svc, "fetch_photo_candidates", fake_grid)
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)

    created = facebook_photo._topup_queue(db, fp)
    assert created == 1
    # Only fbid "5" from page_two reached download/classify/seen/idea persistence.
    assert download_mock.call_count == 1
    assert classify_mock.call_count == 1
    assert record_seen_spy.call_count == 1
    assert [row.keyword for row in db.query(GalleryImage).all()] == ["facebook_photo:1:5"]
    idea = db.query(FacebookPhotoIdea).one()
    assert idea.source_id == 2
    assert idea.source_post_url == "https://www.facebook.com/gpfansglobal/posts/9005"
    assert (idea.source_likes, idea.source_comments, idea.source_reactions) == (150, 12, 200)

    # Source rotation updated on both sources even though s1 yielded 0 survivors.
    db.refresh(s1)
    db.refresh(s2)
    assert s1.times_used == 1 and s1.last_fetched_at >= now
    assert s2.times_used == 1 and s2.last_fetched_at >= now


def test_legacy_builder_defaults_and_existing_fifo_order_preserved(db, tmp_path, monkeypatch):
    fp = TargetFanpage(
        id=1, name="Brand", mode2_gallery_niches=[], facebook_photo_topic_filter=None,
        facebook_photo_publish_mode=PublishMode.manual_review, is_active=True,
    )
    db.add(fp)
    db.add(FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=100))
    # Pre-existing older pending idea with NULL engagement fields.
    old_gi = GalleryImage(
        keyword="facebook_photo:1:old",
        source_image_url="https://cdn/old.jpg#facebook_photo:1:old",
        local_path=str(tmp_path / "old.jpg"),
        public_url="https://example.test/old.jpg",
        width=800,
        height=800,
        source_engine="facebook_photo",
        is_used=True,
        is_deleted=True,
    )
    db.add(old_gi)
    db.flush()
    old_idea = FacebookPhotoIdea(
        fanpage_id=1,
        source_id=1,
        gallery_image_id=old_gi.id,
        category="news",
        design_title="Pre-existing pending idea",
        status="pending",
        created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2),
    )
    db.add(old_idea)
    db.commit()

    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(storage_base_path=str(tmp_path), storage_base_url="https://example.test/media"),
    )

    def fake_download(url, dest_dir, min_size):
        p = tmp_path / f"{url.rsplit('/', 1)[-1]}"
        p.write_bytes(b"photo-bytes")
        return _DownloadedPhoto(url, str(p), p.name, 800, 800)

    monkeypatch.setattr(source_svc, "_download_photo", fake_download)
    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *a, **kw: {"type": "news", "headline": "Headline", "on_topic": True},
    )
    monkeypatch.setattr(source_svc, "_localize_title", lambda ctype, text, fanpage: text)

    # Legacy caller omits engagement -> persists NULL engagement columns.
    legacy_idea = source_svc.build_idea_from_candidate(db, fp, _candidate("legacy1"), source_id=1)
    assert legacy_idea is not None
    assert legacy_idea.source_post_url is None
    assert legacy_idea.source_likes is None
    assert legacy_idea.source_comments is None
    assert legacy_idea.source_reactions is None

    # Direct repost source with plain photo + engagement preserves direct behavior and counters.
    repost_src = FacebookPhotoSource(id=2, fanpage_id=1, page_url="repost_src", is_active=True, format="repost")
    db.add(repost_src)
    db.commit()
    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *a, **kw: {"type": "other", "on_topic": True},
    )
    monkeypatch.setattr(
        "app.services.caption_grounding.describe_image_for_caption",
        lambda *a, **kw: {"description": "Plain paddock shot.", "people": ["Driver"], "visible_text": ""},
    )
    direct_eng = FacebookPhotoEngagement(
        post_url="https://www.facebook.com/repost_src/posts/9009",
        likes=321,
        comments=14,
        reactions=400,
    )
    direct_idea = source_svc.build_idea_from_candidate(
        db, fp, _candidate("direct1"), source_id=2, engagement=direct_eng,
    )
    assert direct_idea is not None
    assert direct_idea.category == "photo"
    assert direct_idea.design_title == "Plain paddock shot."
    assert direct_idea.source_post_url == "https://www.facebook.com/repost_src/posts/9009"
    assert (direct_idea.source_likes, direct_idea.source_comments, direct_idea.source_reactions) == (321, 14, 400)

    # Sorted intake adds higher-like candidates AFTER legacy ideas.
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: [_candidate("201"), _candidate("202")])
    eng_map = {
        "201": _eng("201", 120, comments=3, reactions=130),
        "202": _eng("202", 800, comments=40, reactions=900),
    }
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", lambda page_url, fbid, **kwargs: eng_map[fbid])
    # Remember sorted order calls 202 (800) BEFORE 201 (120).
    titles = iter(["High 800", "Low 120"])
    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *a, **kw: {"type": "news", "headline": next(titles), "on_topic": True},
    )

    assert facebook_photo._topup_queue(db, fp) == 2

    # Consume FIFO: old_idea -> legacy_idea -> direct_idea -> High 800 -> Low 120.
    monkeypatch.setattr("app.services.ai_caption.build_caption_prompt", lambda *a, **kw: "Prompt")
    monkeypatch.setattr("app.services.ai_caption.generate_caption", lambda *a, **kw: ("Caption", "gemini"))
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: None)

    consumed_titles = []
    while facebook_photo._consume_one(db, fp):
        job = db.query(PublishJob).order_by(PublishJob.id.desc()).first()
        consumed_titles.append(job.design_title)

    assert consumed_titles == [
        "Pre-existing pending idea",
        "Headline",
        "Plain paddock shot.",
        "High 800",
        "Low 120",
    ]


def test_brand_and_group_lane_independent_thresholds_brand_follow_and_route(db, tmp_path, monkeypatch):
    # Brand (id=1) connected to Repliz + Group Share enabled; Lane (id=2) linked via FbShareLane.
    brand = TargetFanpage(
        id=1, name="Brand", is_active=True, is_connected=True, repliz_account_id="rep-1",
        facebook_photo_enabled=True, facebook_photo_daily_count=2,
        facebook_photo_publish_mode=PublishMode.manual_review,
        mode2_gallery_niches=["f1"], timezone="UTC",
    )
    db.add(brand)
    db.flush()
    set_brand_share(db, 1, True, {"niches": ["f1"], "sources": {"fb_recreate": {"follow_per_day": 2}}})
    lane = lanes.ensure_lane(db, 1)
    lane.facebook_photo_enabled = True
    lane.facebook_photo_daily_count = 2
    lane.facebook_photo_publish_mode = PublishMode.manual_review
    db.flush()

    db.add_all([
        FacebookPhotoSource(id=10, fanpage_id=brand.id, page_url="brand_src", is_active=True, minimum_likes=100),
        FacebookPhotoSource(id=20, fanpage_id=lane.id, page_url="lane_src", is_active=True, minimum_likes=500),
    ])
    # Brand Facebook destination + published delivery for Brand Follow check.
    dest = SocialDestination(
        id=100, content_project_id=brand.id, name="Brand Page", kind="facebook_page", is_active=True,
    )
    db.add(dest)
    db.commit()

    fixed_now = datetime(2026, 11, 10, 8, 0, 0)  # 15:00 WIB (inside 08-22 WIB window)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.replace(tzinfo=timezone.utc) if tz else fixed_now

    monkeypatch.setattr(facebook_photo, "SessionLocal", lambda: db)
    monkeypatch.setattr(facebook_photo, "datetime", FixedClock)
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(storage_base_path=str(tmp_path), storage_base_url="https://example.test/media"),
    )

    def fake_download(url, dest_dir, min_size):
        p = tmp_path / f"{url.rsplit('/', 1)[-1]}"
        p.write_bytes(b"photo-bytes")
        return _DownloadedPhoto(url, str(p), p.name, 800, 800)

    monkeypatch.setattr(source_svc, "_download_photo", fake_download)
    monkeypatch.setattr(
        "app.services.facebook_content_classifier.classify_facebook_photo",
        lambda *a, **kw: {"type": "news", "headline": "Race headline", "on_topic": True},
    )
    monkeypatch.setattr(source_svc, "_localize_title", lambda ctype, text, fp: text)
    monkeypatch.setattr("app.services.ai_caption.build_caption_prompt", lambda *a, **kw: "Prompt")
    monkeypatch.setattr("app.services.ai_caption.generate_caption", lambda *a, **kw: ("Caption", "gemini"))
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: None)
    monkeypatch.setattr(design_renderer.render_facebook_photo, "apply_async", MagicMock())

    # Same candidate fbid="300" has 250 likes: passes Brand (>=100), fails Lane (>=500);
    # fbid="700" has 700 likes: passes Lane (>=500).
    def fake_grid(page_url, limit=6, skip_fbids=None):
        return [_candidate("300"), _candidate("700")]

    def fake_eng(page_url, fbid, **kwargs):
        return _eng(fbid, 250 if fbid == "300" else 700)

    monkeypatch.setattr(source_svc, "fetch_photo_candidates", fake_grid)
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)

    facebook_photo.generate_facebook_photo_content.run()

    brand_ideas = db.query(FacebookPhotoIdea).filter_by(fanpage_id=brand.id).order_by(FacebookPhotoIdea.id.asc()).all()
    lane_ideas = db.query(FacebookPhotoIdea).filter_by(fanpage_id=lane.id).order_by(FacebookPhotoIdea.id.asc()).all()
    assert [i.source_likes for i in brand_ideas] == [700, 250]
    assert [i.source_likes for i in lane_ideas] == [700]

    brand_jobs = db.query(PublishJob).filter_by(fanpage_id=brand.id).order_by(PublishJob.id.asc()).all()
    lane_jobs = db.query(PublishJob).filter_by(fanpage_id=lane.id).order_by(PublishJob.id.asc()).all()
    assert len(brand_jobs) == 2
    assert len(lane_jobs) == 1
    assert [j.source_gallery_image_id for j in brand_jobs] == [i.gallery_image_id for i in brand_ideas]
    # Only the lane job gets an FbShareGroupJob marker (with brand fanpage_id).
    markers = db.query(FbShareGroupJob).all()
    assert len(markers) == 1
    assert (markers[0].fanpage_id, markers[0].mode, markers[0].publish_job_id) == (
        brand.id, "fb_recreate", lane_jobs[0].id,
    )

    # Existing Brand Follow still copies published brand Mode 6 output without interference.
    brand_job = brand_jobs[0]
    brand_job.status = PublishJobStatus.published
    brand_photo = tmp_path / "published_card.png"
    brand_photo.write_bytes(b"card-png")
    db.add(PublishDelivery(
        publish_job_id=brand_job.id,
        destination_id=dest.id,
        state="published",
        media_kind="image",
        published_at=fixed_now - timedelta(minutes=10),
        caption_snapshot="Brand caption #F1",
        media_snapshot=[str(brand_photo)],
    ))
    db.commit()

    monkeypatch.setattr("app.services.fb_share.feeder.compute_phash", lambda data: "0123456789abcdef")
    collected = collect_published_items(db, brand, fixed_now)
    assert collected == 1
    share_item = db.query(FbShareItem).one()
    assert (share_item.fanpage_id, share_item.source_kind, share_item.source_ref) == (
        brand.id, "publish_job", str(brand_job.id),
    )


def test_celery_route_and_beat_cadence():
    route = celery_app.conf.task_routes.get("app.tasks.facebook_photo.generate_facebook_photo_content")
    assert route == {"queue": "gallery"}
    assert "app.tasks.facebook_photo.*" not in celery_app.conf.task_routes

    beat_entry = celery_app.conf.beat_schedule["generate-facebook-photo-content"]
    assert beat_entry["task"] == "app.tasks.facebook_photo.generate_facebook_photo_content"
    assert beat_entry["schedule"] == 1800
    assert beat_entry["options"] == {"expires": 1700}

    assert facebook_photo.generate_facebook_photo_content.soft_time_limit == 1500
    assert facebook_photo.generate_facebook_photo_content.time_limit == 1620


def test_threshold_counts_every_reaction_and_falls_back_to_likes(db, monkeypatch):
    """Owner 2026-12-18: minimum_likes is compared with every reaction, the
    total Facebook shows under the photo (901 Likes + other reactions = 1192
    passes 1000). An unreadable total falls back to the exact Like count."""
    fp = TargetFanpage(id=1, name="Brand", mode2_gallery_niches=[], facebook_photo_topic_filter=None, is_active=True)
    db.add(fp)
    db.add(FacebookPhotoSource(id=1, fanpage_id=1, page_url="sportskeeda", is_active=True, minimum_likes=1000))
    db.commit()

    engagements = {
        "1": _eng("1", 901, reactions=1192),                                  # passes on reactions
        "2": _eng("2", 999, reactions=999),                                   # below
        "3": FacebookPhotoEngagement(post_url="u3", likes=1500, comments=1, reactions=None),  # total unreadable -> likes
        "4": FacebookPhotoEngagement(post_url="u4", likes=None, comments=1, reactions=2000),  # likes unreadable -> reactions
    }
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **k: [_candidate(f) for f in "1234"])
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", lambda url, fbid, **kwargs: engagements[fbid])
    built = []

    def fake_build(db_, fanpage, candidate, source_id, engagement=None):
        built.append(candidate.fbid)
        return object()

    monkeypatch.setattr(source_svc, "build_idea_from_candidate", fake_build)

    assert facebook_photo._topup_queue(db, fp) == 3
    # Sorted by the compared count: 2000, 1500, 1192.
    assert built == ["4", "3", "1"]
