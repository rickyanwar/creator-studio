"""Tests for per-source minimum_likes on Instagram sources (Brand and Group Share)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import JSON, create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import DefaultClause

from app.api.deps import get_current_user, get_db
from app.main import app
from app.models.discussion_content_ideas import DiscussionContentIdea
from app.models.discussion_topics import DiscussionTopic
from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.facebook_photo_sources import FacebookPhotoSource
from app.models.fanpage_news_sources import FanpageNewsSource
from app.models.fanpage_sources import FanpageSource
from app.models.fb_group_share import FbShareBrandSettings, FbShareGroupJob, FbShareLane
from app.models.ig_sources import IGSource
from app.models.news_sources import NewsSource
from app.models.pinterest_content_ideas import PinterestContentIdea
from app.models.pinterest_sources import PinterestSource
from app.models.posts import MediaType, Post, PostStatus
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.radar import DecisionStatus, RadarPost, RadarStory, RadarStoryDecision
from app.models.settings import Settings
from app.models.social_publishing import PublishDelivery, SocialDestination
from app.models.target_fanpages import TargetFanpage
from app.models.yt_clip_sources import YtClipSource
from app.services import ig_viewer_scraper
from app.services.ig_media import IGMedia, normalise_post
from app.tasks import cleanup, crawler, fan_out, radar_dispatch
from app.tasks.celery_app import celery_app


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def get(self, key: str):
        return self.store.get(key)

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    def delete(self, *keys: str) -> int:
        removed = 0
        for k in keys:
            if k in self.store:
                del self.store[k]
                self.ttls.pop(k, None)
                removed += 1
        return removed


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(SQLiteTypeCompiler, "visit_ARRAY", lambda *a, **k: "TEXT", raising=False)
    monkeypatch.setattr(SQLiteTypeCompiler, "visit_JSONB", lambda *a, **k: "TEXT", raising=False)
    monkeypatch.setattr(SQLiteTypeCompiler, "visit_UUID", lambda *a, **k: "TEXT", raising=False)

    models = (
        Settings,
        IGSource,
        TargetFanpage,
        FanpageSource,
        NewsSource,
        FanpageNewsSource,
        DiscussionTopic,
        DiscussionContentIdea,
        PinterestSource,
        PinterestContentIdea,
        FacebookPhotoSource,
        FacebookPhotoIdea,
        YtClipSource,
        SocialDestination,
        FbShareBrandSettings,
        FbShareLane,
        FbShareGroupJob,
        Post,
        PublishJob,
        PublishDelivery,
        RadarStory,
        RadarPost,
        RadarStoryDecision,
    )
    array_cols = set()
    for model in models:
        for column in model.__table__.columns:
            if isinstance(column.type, ARRAY):
                array_cols.add(column)
                monkeypatch.setattr(column, "type", JSON())

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for model in models:
        defaults = [
            (c, c.server_default)
            for c in model.__table__.columns
            if c.server_default is not None and (c in array_cols or "::" in str(c.server_default.arg))
        ]
        try:
            for column, orig_default in defaults:
                raw = str(orig_default.arg)
                replacement = "'[1]'" if raw == "{1}" else "'[]'"
                column.server_default = DefaultClause(text(replacement))
            model.__table__.create(engine, checkfirst=True)
        finally:
            for column, default in defaults:
                column.server_default = default

    session = sessionmaker(bind=engine, expire_on_commit=False)()
    monkeypatch.setattr(session, "close", lambda: None)
    yield session
    session.rollback()
    engine.dispose()


def _make_brand(db, name: str = "Brand", **kwargs) -> TargetFanpage:
    defaults = dict(
        name=name,
        repliz_account_id=f"rep_{uuid.uuid4().hex[:8]}",
        is_connected=True,
        is_active=True,
        mode1_ig_repost_enabled=True,
        ig_recreate_enabled=False,
        timezone="UTC",
    )
    defaults.update(kwargs)
    fp = TargetFanpage(**defaults)
    db.add(fp)
    db.flush()
    return fp


def _make_lane(db, brand: TargetFanpage, *, enabled: bool = True, **kwargs) -> TargetFanpage:
    defaults = dict(
        name=f"{brand.name} (groups)",
        repliz_account_id=None,
        is_connected=False,
        is_active=True,
        mode1_ig_repost_enabled=True,
        ig_recreate_enabled=False,
        timezone="UTC",
    )
    defaults.update(kwargs)
    lane = TargetFanpage(**defaults)
    db.add(lane)
    db.flush()
    db.add(
        FbShareBrandSettings(
            fanpage_id=brand.id,
            enabled=enabled,
            settings={"sources": {"ig": {"source": "groups_only", "groups_only_per_day": 5, "follow_per_day": 0}}},
        )
    )
    db.add(FbShareLane(brand_fanpage_id=brand.id, lane_fanpage_id=lane.id))
    db.flush()
    return lane


def _make_ig_media(
    pk: str,
    code: str,
    like_count: int | None,
    taken_at: datetime | None = None,
) -> IGMedia:
    return IGMedia(
        pk=pk,
        code=code,
        caption_text="Test IG caption",
        taken_at=taken_at or datetime.now(timezone.utc),
        media_type=1,
        thumbnail_url=f"https://scontent.cdninstagram.com/{code}.jpg",
        url=f"https://scontent.cdninstagram.com/{code}.jpg",
        like_count=like_count,
    )


def _make_post(
    db,
    source_id: int,
    *,
    ig_media_id: str | None = None,
    code: str | None = None,
    latest_like_count: int | None = None,
    taken_at: datetime | None = None,
    crawled_at: datetime | None = None,
    status: PostStatus = PostStatus.stored,
    image_local_paths: list[str] | None = None,
) -> Post:
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    code_val = code or uuid.uuid4().hex[:8]
    post = Post(
        uuid=uuid.uuid4(),
        ig_source_id=source_id,
        ig_media_id=ig_media_id or f"media_{uuid.uuid4().hex[:8]}",
        ig_post_url=f"https://www.instagram.com/p/{code_val}/",
        media_type=MediaType.image,
        original_caption="Original caption",
        taken_at=taken_at,
        crawled_at=crawled_at or now_naive,
        latest_like_count=latest_like_count,
        likes_checked_at=now_naive if latest_like_count is not None else None,
        status=status,
        image_local_paths=["0.jpg"] if image_local_paths is None else image_local_paths,
        image_public_urls=["https://media.example/0.jpg"] if image_local_paths is None else [],
    )
    db.add(post)
    db.flush()
    return post


# ── 1. Crawler stores and updates like counts ─────────────────────────────────


def test_crawler_stores_and_updates_likes_without_none_overwrite(db, monkeypatch):
    source = IGSource(ig_username="f1feed", is_active=True)
    db.add(source)
    db.commit()

    save_calls: list[int] = []
    monkeypatch.setattr("app.tasks.image_saver.save_post_images.delay", lambda pid, urls: save_calls.append(pid))

    # First crawl: m1 has 20 likes, m2 has unknown (None) likes, m3 has 0 likes
    m1 = _make_ig_media("101", "c101", like_count=20)
    m2 = _make_ig_media("102", "c102", like_count=None)
    m3 = _make_ig_media("103", "c103", like_count=0)
    crawler._ingest_mode1_medias(db, source, [m1, m2, m3])

    p1 = db.query(Post).filter_by(ig_media_id="101").one()
    p2 = db.query(Post).filter_by(ig_media_id="102").one()
    p3 = db.query(Post).filter_by(ig_media_id="103").one()
    assert p1.latest_like_count == 20
    assert p1.likes_checked_at is not None
    assert p2.latest_like_count is None
    assert p2.likes_checked_at is None
    assert p3.latest_like_count == 0
    assert p3.likes_checked_at is not None
    assert len(save_calls) == 3
    assert source.last_seen_post_id == "101"

    first_checked_p1 = p1.likes_checked_at

    # Second crawl: m1 rises to 650, m2 gets 150, m3 gets None (must NOT overwrite 0)
    m1_v2 = _make_ig_media("101", "c101", like_count=650)
    m2_v2 = _make_ig_media("102", "c102", like_count=150)
    m3_v2 = _make_ig_media("103", "c103", like_count=None)
    crawler._ingest_mode1_medias(db, source, [m1_v2, m2_v2, m3_v2])

    db.expire_all()
    p1 = db.query(Post).filter_by(ig_media_id="101").one()
    p2 = db.query(Post).filter_by(ig_media_id="102").one()
    p3 = db.query(Post).filter_by(ig_media_id="103").one()
    assert p1.latest_like_count == 650
    assert p1.likes_checked_at >= first_checked_p1
    assert p2.latest_like_count == 150
    assert p2.likes_checked_at is not None
    assert p3.latest_like_count == 0
    assert len(save_calls) == 3  # no duplicate downloads

    # Third crawl: m1 returns None (must NOT overwrite 650)
    m1_v3 = _make_ig_media("101", "c101", like_count=None)
    crawler._ingest_mode1_medias(db, source, [m1_v3])
    db.expire_all()
    assert db.query(Post).filter_by(ig_media_id="101").one().latest_like_count == 650
    assert source.last_seen_post_id == "101"


# ── 2. fan_out.create_fanout_jobs & release_liked_posts ───────────────────────


def test_fanout_null_threshold_keeps_old_behavior(db, monkeypatch):
    source = IGSource(ig_username="src_null", is_active=True)
    fp = _make_brand(db)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=None))
    post = _make_post(db, source.id, latest_like_count=None)
    db.commit()

    queued: list[int] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr("app.tasks.ai_generator.generate_caption_for_job.apply_async", lambda args, countdown: queued.append(args[0]))

    fan_out.create_fanout_jobs.run(post.id)

    jobs = db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=fp.id).all()
    assert len(jobs) == 1
    assert queued == [jobs[0].id]


@pytest.mark.parametrize("likes, expected_fragment", [
    (None, "waiting for likes (have unknown, need 500)"),
    (120, "waiting for likes (have 120, need 500)"),
    (0, "waiting for likes (have 0, need 500)"),
])
def test_fanout_waits_for_unknown_or_low_likes(db, monkeypatch, caplog, likes, expected_fragment):
    source = IGSource(ig_username=f"src_{likes}", is_active=True)
    fp = _make_brand(db)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=500))
    post = _make_post(db, source.id, latest_like_count=likes)
    db.commit()

    queued: list[int] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr("app.tasks.ai_generator.generate_caption_for_job.apply_async", lambda args, countdown: queued.append(args[0]))

    with caplog.at_level(logging.INFO, logger="app.tasks.fan_out"):
        fan_out.create_fanout_jobs.run(post.id)

    assert db.query(PublishJob).filter_by(post_id=post.id).count() == 0
    assert queued == []
    assert expected_fragment in caplog.text


def test_crawl_raises_likes_then_sweep_creates_exactly_one_job(db, monkeypatch):
    source = IGSource(ig_username="src_rise", is_active=True)
    fp = _make_brand(db)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=500))
    db.commit()

    monkeypatch.setattr("app.tasks.image_saver.save_post_images.delay", lambda pid, urls: None)
    crawler._ingest_mode1_medias(db, source, [_make_ig_media("m500", "c500", like_count=50)])

    post = db.query(Post).filter_by(ig_media_id="m500").one()
    post.status = PostStatus.stored
    post.image_local_paths = ["0.jpg"]
    db.commit()

    fake_redis = _FakeRedis()
    queued: list[int] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)
    monkeypatch.setattr("app.tasks.ai_generator.generate_caption_for_job.apply_async", lambda args, countdown: queued.append(args[0]))

    fan_out.create_fanout_jobs.run(post.id)
    assert db.query(PublishJob).count() == 0

    # Sweep while still low -> does nothing
    fan_out.release_liked_posts.run()
    assert db.query(PublishJob).count() == 0

    # Later crawl raises like_count above threshold
    crawler._ingest_mode1_medias(db, source, [_make_ig_media("m500", "c500", like_count=750)])
    assert db.query(Post).filter_by(id=post.id).one().latest_like_count == 750

    # Run sweep twice -> creates exactly one PublishJob
    fan_out.release_liked_posts.run()
    fan_out.release_liked_posts.run()

    jobs = db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=fp.id).all()
    assert len(jobs) == 1
    assert queued == [jobs[0].id]


def test_release_liked_posts_prevents_double_recreate_dispatch_via_redis(db, monkeypatch):
    source = IGSource(ig_username="src_recreate", is_active=True)
    fp = _make_brand(db, ig_recreate_enabled=True)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=300))
    post = _make_post(db, source.id, latest_like_count=500)
    db.commit()

    fake_redis = _FakeRedis()
    recreate_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)
    monkeypatch.setattr(
        "app.tasks.ig_recreate.recreate_post_for_fanpage.apply_async",
        lambda args, kwargs=None, countdown=0: recreate_calls.append((args[0], args[1])),
    )

    fan_out.release_liked_posts.run()
    fan_out.release_liked_posts.run()

    assert recreate_calls == [(post.id, fp.id)]
    lock_key = fan_out._release_lock_key(post.id, fp.id)
    assert lock_key in fake_redis.store
    assert fake_redis.ttls[lock_key] == 26 * 3600


def test_release_liked_posts_deletes_redis_key_when_fanout_returns_false(db, monkeypatch):
    source = IGSource(ig_username="src_false", is_active=True)
    fp = _make_brand(db)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=300))
    post = _make_post(db, source.id, latest_like_count=500)
    db.commit()

    fake_redis = _FakeRedis()
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)
    monkeypatch.setattr(fan_out, "fanout_link", lambda *a, **k: False)

    fan_out.release_liked_posts.run()

    lock_key = fan_out._release_lock_key(post.id, fp.id)
    assert lock_key not in fake_redis.store


def test_release_liked_posts_24h_limit_and_max_5_newest_first(db, monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    source = IGSource(ig_username="src_cap", is_active=True)
    fp = _make_brand(db)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=100))

    # Too old by taken_at (>24h), too old by crawled_at when taken_at=None, cleaned, and not stored
    old_taken = _make_post(db, source.id, latest_like_count=999, taken_at=now - timedelta(hours=25), crawled_at=now - timedelta(hours=1))
    old_crawled = _make_post(db, source.id, latest_like_count=999, taken_at=None, crawled_at=now - timedelta(hours=25))
    cleaned_post = _make_post(db, source.id, latest_like_count=999, taken_at=now - timedelta(hours=1), status=PostStatus.cleaned, image_local_paths=[])
    crawled_only = _make_post(db, source.id, latest_like_count=999, taken_at=now - timedelta(hours=1), status=PostStatus.crawled, image_local_paths=[])

    # 7 eligible posts with distinct taken_at (1h..7h ago)
    eligible = [
        _make_post(db, source.id, latest_like_count=200 + h, taken_at=now - timedelta(hours=h))
        for h in range(1, 8)
    ]
    db.commit()

    fake_redis = _FakeRedis()
    dispatched: list[tuple[int, int]] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)
    monkeypatch.setattr(fan_out.random, "randint", lambda a, b: 123)
    monkeypatch.setattr(
        "app.tasks.ai_generator.generate_caption_for_job.apply_async",
        lambda args, countdown: dispatched.append((args[0], countdown)),
    )

    fan_out.release_liked_posts.run()

    jobs_first = db.query(PublishJob).order_by(PublishJob.id.asc()).all()
    assert len(jobs_first) == 5
    # Newest 5 first (1h..5h ago)
    assert [j.post_id for j in jobs_first] == [p.id for p in eligible[:5]]
    assert dispatched[0][1] == 0
    assert all(cd == 123 for _, cd in dispatched[1:])

    # Second run releases the remaining 2 eligible posts (6h..7h ago) and skips old/cleaned/crawled
    fan_out.release_liked_posts.run()
    all_job_post_ids = {j.post_id for j in db.query(PublishJob).all()}
    assert all_job_post_ids == {p.id for p in eligible}
    for bad in (old_taken, old_crawled, cleaned_post, crawled_only):
        assert bad.id not in all_job_post_ids


def test_release_liked_posts_group_share_lane_own_threshold(db, monkeypatch):
    source = IGSource(ig_username="src_lane", is_active=True)
    brand = _make_brand(db, name="GP Brand")
    lane = _make_lane(db, brand, enabled=True)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=brand.id, ig_source_id=source.id, is_active=True, minimum_likes=100))
    db.add(FanpageSource(fanpage_id=lane.id, ig_source_id=source.id, is_active=True, minimum_likes=500))
    post = _make_post(db, source.id, latest_like_count=200)
    db.commit()

    fake_redis = _FakeRedis()
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)
    monkeypatch.setattr("app.services.fb_share.group_jobs.redis_client", lambda: fake_redis)
    monkeypatch.setattr("app.tasks.ai_generator.generate_caption_for_job.apply_async", lambda args, countdown: None)

    fan_out.create_fanout_jobs.run(post.id)
    assert db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=brand.id).count() == 1
    assert db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=lane.id).count() == 0

    # Sweep at 200 likes: lane still waits
    fan_out.release_liked_posts.run()
    assert db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=lane.id).count() == 0

    # Likes rise to 600: lane releases and creates its group job
    post.latest_like_count = 600
    db.commit()
    fan_out.release_liked_posts.run()
    lane_job = db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=lane.id).one()
    assert db.query(FbShareGroupJob).filter_by(publish_job_id=lane_job.id).count() == 1


def test_beat_schedule_registers_release_liked_posts():
    assert "app.tasks.fan_out" in celery_app.conf.include
    entry = celery_app.conf.beat_schedule.get("release-liked-posts")
    assert entry is not None
    assert entry["task"] == "app.tasks.fan_out.release_liked_posts"
    assert entry["schedule"] == 600
    assert "app.tasks.fan_out.release_liked_posts" not in (celery_app.conf.task_routes or {})


# ── 3. Viral Radar extra floor ────────────────────────────────────────────────


def test_radar_dispatch_waits_when_below_link_minimum_likes_and_dispatches_later(db, monkeypatch):
    source = IGSource(ig_username="radar_src", is_active=True)
    fp = _make_brand(db, radar_enabled=True, radar_min_likes=100, radar_daily_max=10)
    db.add(source)
    db.flush()
    link = FanpageSource(
        fanpage_id=fp.id,
        ig_source_id=source.id,
        is_active=True,
        trigger="viral_only",
        minimum_likes=500,
    )
    db.add(link)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    story = RadarStory(
        niche="f1",
        first_seen_at=now,
        last_member_at=now,
        status="watching",
        expires_at=now + timedelta(hours=24),
    )
    db.add(story)
    db.flush()

    rpost = RadarPost(
        ig_source_id=source.id,
        ig_username="radar_src",
        shortcode="sc123",
        taken_at=now,
        media_type="image",
        story_id=story.id,
    )
    db.add(rpost)
    db.flush()
    story.best_post_id = rpost.id

    post = _make_post(db, source.id, code="sc123", latest_like_count=200)
    decision = RadarStoryDecision(
        story_id=story.id,
        fanpage_id=fp.id,
        rule="confirmed",
        status=DecisionStatus.QUEUED,
        via_viral_only_link=True,
    )
    db.add(decision)
    db.commit()

    monkeypatch.setattr("app.tasks.ai_generator.generate_caption_for_job.apply_async", lambda args, countdown: None)

    # First run: 200 < 500 -> no job created, stays QUEUED (brand's radar_min_likes=100 unchanged)
    radar_dispatch._process_story(db, story, "shared", 0, 10)
    db.refresh(decision)
    assert decision.status == DecisionStatus.QUEUED
    assert db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=fp.id).count() == 0
    assert fp.radar_min_likes == 100

    # Likes rise to 600 -> next run creates the job
    post.latest_like_count = 600
    db.commit()
    radar_dispatch._process_story(db, story, "shared", 0, 10)
    db.refresh(decision)
    assert decision.status == DecisionStatus.CREATED
    assert decision.publish_job_id is not None
    assert db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=fp.id).count() == 1


def test_radar_dispatch_marks_stale_if_expired_while_waiting_for_likes(db):
    source = IGSource(ig_username="radar_exp", is_active=True)
    fp = _make_brand(db, radar_enabled=True, radar_min_likes=100, radar_daily_max=10)
    db.add(source)
    db.flush()
    db.add(FanpageSource(
        fanpage_id=fp.id,
        ig_source_id=source.id,
        is_active=True,
        trigger="viral_only",
        minimum_likes=500,
    ))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    story = RadarStory(
        niche="f1",
        first_seen_at=now - timedelta(hours=80),
        last_member_at=now - timedelta(hours=80),
        status="watching",
        expires_at=now - timedelta(hours=1),
    )
    db.add(story)
    db.flush()
    rpost = RadarPost(
        ig_source_id=source.id,
        ig_username="radar_exp",
        shortcode="sc_exp",
        taken_at=now - timedelta(hours=80),
        media_type="image",
        story_id=story.id,
    )
    db.add(rpost)
    db.flush()
    story.best_post_id = rpost.id
    _make_post(db, source.id, code="sc_exp", latest_like_count=200)
    decision = RadarStoryDecision(
        story_id=story.id,
        fanpage_id=fp.id,
        rule="confirmed",
        status=DecisionStatus.QUEUED,
        via_viral_only_link=True,
    )
    db.add(decision)
    db.commit()

    radar_dispatch._process_story(db, story, "shared", 0, 10)
    db.refresh(decision)
    assert decision.status == DecisionStatus.SKIPPED_STALE


# ── 4. Cleanup keeps images for 24 h while waiting for likes ──────────────────


@pytest.mark.parametrize("age_hours, threshold, expected_kept", [
    (12, 500, True),
    (25, 500, False),
    (12, None, False),
])
def test_cleanup_keeps_images_24h_for_thresholded_source(db, tmp_path, monkeypatch, age_hours, threshold, expected_kept):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    source = IGSource(ig_username=f"clean_{uuid.uuid4().hex[:6]}", is_active=True)
    published_fp = _make_brand(db, name="Fast Page")
    waiting_fp = _make_brand(db, name="Threshold Page")
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=published_fp.id, ig_source_id=source.id, is_active=True, minimum_likes=None))
    db.add(FanpageSource(fanpage_id=waiting_fp.id, ig_source_id=source.id, is_active=True, minimum_likes=threshold))

    post = _make_post(
        db,
        source.id,
        latest_like_count=100,
        crawled_at=now - timedelta(hours=age_hours),
        status=PostStatus.done,
    )
    db.add(
        PublishJob(
            post_id=post.id,
            fanpage_id=published_fp.id,
            content_type=ContentType.ig_repost,
            status=PublishJobStatus.published,
            cleanup_at=now - timedelta(hours=1),
        )
    )
    db.commit()

    post_dir = tmp_path / "posts" / str(post.uuid)
    post_dir.mkdir(parents=True)
    (post_dir / "0.jpg").touch()

    monkeypatch.setattr(cleanup, "SessionLocal", lambda: db)
    monkeypatch.setattr(cleanup, "settings", SimpleNamespace(storage_base_path=str(tmp_path)))

    cleanup.cleanup_old_media.run()
    db.expire_all()

    refreshed = db.get(Post, post.id)
    assert refreshed.status == (PostStatus.done if expected_kept else PostStatus.cleaned)
    assert bool(refreshed.image_local_paths) is expected_kept
    assert post_dir.exists() is expected_kept


# ── 5. API validation & Brand + Group Share hydration ─────────────────────────


def test_api_minimum_likes_update_preserve_clear_and_get_for_brand_and_lane(db):
    source = IGSource(ig_username="api_src", is_active=True, album_image_indices=[1])
    brand = _make_brand(db, name="API Brand")
    lane = _make_lane(db, brand, enabled=True)
    db.add(source)
    db.flush()
    brand_link = FanpageSource(fanpage_id=brand.id, ig_source_id=source.id, is_active=True)
    lane_link = FanpageSource(fanpage_id=lane.id, ig_source_id=source.id, is_active=True)
    db.add_all([brand_link, lane_link])
    db.commit()

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, username="admin")
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            for target_id, value in ((brand.id, 1), (lane.id, 10_000_000)):
                res = client.put(
                    f"/fanpages/{target_id}/sources/{source.id}/recreate",
                    json={"minimum_likes": value},
                )
                assert res.status_code == 200
                assert res.json()["minimum_likes"] == value

                detail = client.get(f"/fanpages/{target_id}")
                assert detail.status_code == 200
                assert detail.json()["ig_sources"][0]["minimum_likes"] == value

            # Partial update omitting minimum_likes preserves existing value
            res = client.put(
                f"/fanpages/{brand.id}/sources/{source.id}/recreate",
                json={"format": "template"},
            )
            assert res.status_code == 200
            assert res.json()["minimum_likes"] == 1
            assert res.json()["format"] == "template"

            # Explicit null clears back to None without clobbering format
            res = client.put(
                f"/fanpages/{brand.id}/sources/{source.id}/recreate",
                json={"minimum_likes": None},
            )
            assert res.status_code == 200
            assert res.json()["minimum_likes"] is None
            assert res.json()["format"] == "template"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("bad_value", [0, -1, 10_000_001, "not_a_number", True, False, 12.5])
def test_api_minimum_likes_rejects_invalid_values(db, bad_value):
    source = IGSource(ig_username="bad_src", is_active=True)
    brand = _make_brand(db)
    db.add(source)
    db.flush()
    link = FanpageSource(fanpage_id=brand.id, ig_source_id=source.id, is_active=True, minimum_likes=250)
    db.add(link)
    db.commit()

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, username="admin")
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            res = client.put(
                f"/fanpages/{brand.id}/sources/{source.id}/recreate",
                json={"minimum_likes": bad_value},
            )
            assert res.status_code == 422
            db.refresh(link)
            assert link.minimum_likes == 250
    finally:
        app.dependency_overrides.clear()


def test_migration_revision_chain():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/c80000000066_ig_minimum_likes.py"
    spec = importlib.util.spec_from_file_location("mig_66", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    assert mod.revision == "c80000000066"
    assert mod.down_revision == "c80000000065"


# ── 6. F2 hardening: Redis lock ordering, Redis down, AnonyIG None, Radar niche, 72h cleanup ──


def test_create_fanout_jobs_null_threshold_never_touches_redis(db, monkeypatch):
    source = IGSource(ig_username="src_null_noredis", is_active=True)
    fp = _make_brand(db)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=None))
    post = _make_post(db, source.id, latest_like_count=None)
    db.commit()

    redis_calls = 0

    def _boom_redis():
        nonlocal redis_calls
        redis_calls += 1
        raise RuntimeError("redis down")

    queued: list[int] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", _boom_redis)
    monkeypatch.setattr("app.tasks.ai_generator.generate_caption_for_job.apply_async", lambda args, countdown: queued.append(args[0]))

    fan_out.create_fanout_jobs.run(post.id)

    assert redis_calls == 0
    jobs = db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=fp.id).all()
    assert len(jobs) == 1
    assert queued == [jobs[0].id]


def test_create_fanout_jobs_claims_lock_before_fanout_and_prevents_double_mode3_dispatch(db, monkeypatch):
    source = IGSource(ig_username="src_lock_first", is_active=True)
    fp = _make_brand(db, ig_recreate_enabled=True)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=300))
    post = _make_post(db, source.id, latest_like_count=500)
    db.commit()

    fake_redis = _FakeRedis()
    lock_key = fan_out._release_lock_key(post.id, fp.id)
    seen_lock_inside_fanout: list[bool] = []
    recreate_calls: list[tuple[int, int]] = []

    orig_fanout_link = fan_out.fanout_link

    def _spy_fanout_link(session, p, link, countdown, radar_decision_id=None):
        seen_lock_inside_fanout.append(lock_key in fake_redis.store)
        return orig_fanout_link(session, p, link, countdown=countdown, radar_decision_id=radar_decision_id)

    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)
    monkeypatch.setattr(fan_out, "fanout_link", _spy_fanout_link)
    monkeypatch.setattr(
        "app.tasks.ig_recreate.recreate_post_for_fanpage.apply_async",
        lambda args, kwargs=None, countdown=0: recreate_calls.append((args[0], args[1])),
    )

    fan_out.create_fanout_jobs.run(post.id)
    # Subsequent sweep or duplicate create_fanout_jobs sees lock already claimed -> skipped
    fan_out.release_liked_posts.run()
    fan_out.create_fanout_jobs.run(post.id)

    assert seen_lock_inside_fanout == [True]
    assert recreate_calls == [(post.id, fp.id)]
    assert lock_key in fake_redis.store


@pytest.mark.parametrize("mode", ["returns_false", "raises"])
def test_create_fanout_jobs_releases_claim_on_no_dispatch_or_error(db, monkeypatch, mode):
    source = IGSource(ig_username=f"src_rel_{mode}", is_active=True)
    fp = _make_brand(db)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, minimum_likes=300))
    post = _make_post(db, source.id, latest_like_count=500)
    db.commit()

    fake_redis = _FakeRedis()
    lock_key = fan_out._release_lock_key(post.id, fp.id)
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)

    if mode == "returns_false":
        monkeypatch.setattr(fan_out, "fanout_link", lambda *a, **k: False)
        fan_out.create_fanout_jobs.run(post.id)
    else:
        def _raise(*a, **k):
            assert lock_key in fake_redis.store
            raise RuntimeError("boom")

        monkeypatch.setattr(fan_out, "fanout_link", _raise)
        with pytest.raises(Exception):
            fan_out.create_fanout_jobs.run(post.id)

    assert lock_key not in fake_redis.store


def test_create_fanout_jobs_redis_down_skips_thresholded_link_only(db, monkeypatch, caplog):
    source = IGSource(ig_username="src_mix_redis_down", is_active=True)
    fp_free = _make_brand(db, name="No Threshold Page")
    fp_min = _make_brand(db, name="Min Likes Page")
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp_free.id, ig_source_id=source.id, is_active=True, minimum_likes=None))
    db.add(FanpageSource(fanpage_id=fp_min.id, ig_source_id=source.id, is_active=True, minimum_likes=300))
    post = _make_post(db, source.id, latest_like_count=500)
    db.commit()

    queued: list[int] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(fan_out, "_redis", lambda: (_ for _ in ()).throw(ConnectionError("redis down")))
    monkeypatch.setattr("app.tasks.ai_generator.generate_caption_for_job.apply_async", lambda args, countdown: queued.append(args[0]))

    with caplog.at_level(logging.WARNING, logger="app.tasks.fan_out"):
        fan_out.create_fanout_jobs.run(post.id)

    assert db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=fp_free.id).count() == 1
    assert db.query(PublishJob).filter_by(post_id=post.id, fanpage_id=fp_min.id).count() == 0
    assert len(queued) == 1


@pytest.mark.parametrize("failure_mode", ["connect_error", "set_error"])
def test_release_liked_posts_redis_down_does_not_dispatch_logs_once_and_recovers(db, monkeypatch, caplog, failure_mode):
    source = IGSource(ig_username=f"src_rdown_{failure_mode}", is_active=True)
    fp1 = _make_brand(db, name="Page 1", ig_recreate_enabled=True)
    fp2 = _make_brand(db, name="Page 2", ig_recreate_enabled=True)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp1.id, ig_source_id=source.id, is_active=True, minimum_likes=100))
    db.add(FanpageSource(fanpage_id=fp2.id, ig_source_id=source.id, is_active=True, minimum_likes=100))
    post1 = _make_post(db, source.id, latest_like_count=500)
    post2 = _make_post(db, source.id, latest_like_count=500)
    db.commit()

    class _BrokenSetRedis:
        def set(self, *a, **k):
            raise ConnectionError("redis connection refused")

    recreate_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(fan_out, "SessionLocal", lambda: db)
    monkeypatch.setattr(
        "app.tasks.ig_recreate.recreate_post_for_fanpage.apply_async",
        lambda args, kwargs=None, countdown=0: recreate_calls.append((args[0], args[1])),
    )
    if failure_mode == "connect_error":
        monkeypatch.setattr(fan_out, "_redis", lambda: (_ for _ in ()).throw(ConnectionError("redis offline")))
    else:
        monkeypatch.setattr(fan_out, "_redis", lambda: _BrokenSetRedis())

    with caplog.at_level(logging.WARNING, logger="app.tasks.fan_out"):
        fan_out.release_liked_posts.run()

    assert recreate_calls == []
    warn_recs = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warn_recs) == 1

    # Next run with Redis back picks up both posts/links
    fake_redis = _FakeRedis()
    monkeypatch.setattr(fan_out, "_redis", lambda: fake_redis)
    fan_out.release_liked_posts.run()
    assert len(recreate_calls) == 4
    assert {(post1.id, fp1.id), (post1.id, fp2.id), (post2.id, fp1.id), (post2.id, fp2.id)} == set(recreate_calls)


def test_radar_dispatch_niche_branch_enforces_active_link_minimum_likes(db, monkeypatch):
    source = IGSource(ig_username="radar_niche_src", is_active=True)
    fp_wait = _make_brand(db, name="Niche Wait", radar_enabled=True, radar_min_likes=100, radar_daily_max=10)
    fp_nolink = _make_brand(db, name="Niche NoLink", radar_enabled=True, radar_min_likes=100, radar_daily_max=10)
    fp_nullmin = _make_brand(db, name="Niche NullMin", radar_enabled=True, radar_min_likes=100, radar_daily_max=10)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp_wait.id, ig_source_id=source.id, is_active=True, trigger="every_post", minimum_likes=500))
    db.add(FanpageSource(fanpage_id=fp_nullmin.id, ig_source_id=source.id, is_active=True, trigger="every_post", minimum_likes=None))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    story = RadarStory(
        niche="f1",
        first_seen_at=now,
        last_member_at=now,
        status="triggered",
        expires_at=now + timedelta(hours=24),
    )
    db.add(story)
    db.flush()

    rpost = RadarPost(
        ig_source_id=source.id,
        ig_username="radar_niche_src",
        shortcode="sc_niche_1",
        taken_at=now,
        media_type="image",
        story_id=story.id,
        latest_like_count=200,
        latest_observed_at=now,
    )
    db.add(rpost)
    db.flush()
    story.best_post_id = rpost.id

    post = _make_post(db, source.id, code="sc_niche_1", latest_like_count=200)
    d_wait = RadarStoryDecision(story_id=story.id, fanpage_id=fp_wait.id, rule="confirmed", status=DecisionStatus.QUEUED, via_viral_only_link=False)
    d_nolink = RadarStoryDecision(story_id=story.id, fanpage_id=fp_nolink.id, rule="confirmed", status=DecisionStatus.QUEUED, via_viral_only_link=False)
    d_nullmin = RadarStoryDecision(story_id=story.id, fanpage_id=fp_nullmin.id, rule="confirmed", status=DecisionStatus.QUEUED, via_viral_only_link=False)
    db.add_all([d_wait, d_nolink, d_nullmin])
    db.commit()

    dispatched: list[tuple[int, int]] = []
    monkeypatch.setattr(
        radar_dispatch.recreate_post_for_fanpage,
        "apply_async",
        lambda args, kwargs=None, countdown=0: dispatched.append((args[0], args[1])),
    )

    # First run: 200 < 500 -> fp_wait stays QUEUED, while fp_nolink and fp_nullmin dispatch immediately
    radar_dispatch._process_story(db, story, "shared", 0, 10)
    db.refresh(d_wait)
    db.refresh(d_nolink)
    db.refresh(d_nullmin)
    assert d_wait.status == DecisionStatus.QUEUED
    assert d_nolink.status == DecisionStatus.DISPATCHED
    assert d_nullmin.status == DecisionStatus.DISPATCHED
    assert set(dispatched) == {(post.id, fp_nolink.id), (post.id, fp_nullmin.id)}

    # Likes rise to 600 -> fp_wait dispatches on next run
    post.latest_like_count = 600
    db.commit()
    radar_dispatch._process_story(db, story, "shared", 0, 10)
    db.refresh(d_wait)
    assert d_wait.status == DecisionStatus.DISPATCHED
    assert (post.id, fp_wait.id) in dispatched


def test_radar_dispatch_niche_branch_marks_stale_if_expired_while_waiting(db, monkeypatch):
    source = IGSource(ig_username="radar_niche_exp", is_active=True)
    fp = _make_brand(db, radar_enabled=True, radar_min_likes=100, radar_daily_max=10)
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=source.id, is_active=True, trigger="every_post", minimum_likes=500))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    story = RadarStory(
        niche="f1",
        first_seen_at=now - timedelta(hours=80),
        last_member_at=now - timedelta(hours=80),
        status="watching",
        expires_at=now - timedelta(hours=1),
    )
    db.add(story)
    db.flush()
    rpost = RadarPost(
        ig_source_id=source.id,
        ig_username="radar_niche_exp",
        shortcode="sc_niche_exp",
        taken_at=now - timedelta(hours=80),
        media_type="image",
        story_id=story.id,
        latest_like_count=200,
    )
    db.add(rpost)
    db.flush()
    story.best_post_id = rpost.id

    _make_post(db, source.id, code="sc_niche_exp", latest_like_count=200)
    decision = RadarStoryDecision(story_id=story.id, fanpage_id=fp.id, rule="confirmed", status=DecisionStatus.QUEUED, via_viral_only_link=False)
    db.add(decision)
    db.commit()

    dispatched: list = []
    monkeypatch.setattr(radar_dispatch.recreate_post_for_fanpage, "apply_async", lambda *a, **k: dispatched.append(a))

    radar_dispatch._process_story(db, story, "shared", 0, 10)
    db.refresh(decision)
    assert decision.status == DecisionStatus.SKIPPED_STALE
    assert dispatched == []


def test_anonyig_missing_likecount_keeps_none_and_does_not_overwrite_known_likes(db, monkeypatch):
    missing_item = {
        "id": "anony_1",
        "shortcode": "ANONY1",
        "takenAt": int(datetime.now(timezone.utc).timestamp()),
        "type": "image",
        "caption": "hello",
        "media": [{"type": "image", "url": "https://scontent.cdninstagram.com/anony1.jpg"}],
    }
    zero_item = {**missing_item, "id": "anony_2", "shortcode": "ANONY2", "likeCount": 0, "commentCount": 0}

    missing_node = ig_viewer_scraper._anonyig_item_to_node(missing_item)
    zero_node = ig_viewer_scraper._anonyig_item_to_node(zero_item)
    assert missing_node["edge_media_preview_like"]["count"] is None
    assert missing_node["edge_media_to_comment"]["count"] is None
    assert zero_node["edge_media_preview_like"]["count"] == 0

    m_missing = normalise_post(missing_node)
    m_zero = normalise_post(zero_node)
    assert m_missing is not None and m_missing.like_count is None and m_missing.comment_count is None
    assert m_zero is not None and m_zero.like_count == 0 and m_zero.comment_count == 0

    source = IGSource(ig_username="anony_feed", is_active=True)
    db.add(source)
    db.commit()
    monkeypatch.setattr("app.tasks.image_saver.save_post_images.delay", lambda pid, urls: None)

    crawler._ingest_mode1_medias(db, source, [_make_ig_media("anony_1", "ANONY1", like_count=650)])
    crawler._ingest_mode1_medias(db, source, [m_missing, m_zero])
    db.expire_all()
    assert db.query(Post).filter_by(ig_media_id="anony_1").one().latest_like_count == 650
    assert db.query(Post).filter_by(ig_media_id="anony_2").one().latest_like_count == 0


@pytest.mark.parametrize(
    "scenario, expected_kept",
    [
        ("unmet_over_72h_all_min_likes", False),
        ("unmet_under_72h", True),
        ("has_active_link_without_min_likes", True),
        ("has_active_viral_only_link", True),
        ("no_active_links", True),
        ("active_lane_link_without_min_likes", True),
        ("active_radar_decision_queued", True),
        ("terminal_radar_decision_stale", False),
        ("has_publish_job", True),
    ],
)
def test_cleanup_unmet_minimum_likes_media_conditions(db, tmp_path, monkeypatch, scenario, expected_kept):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    source = IGSource(ig_username=f"clean_unmet_{scenario}", is_active=True)
    brand = _make_brand(db, name=f"Brand {scenario}")
    db.add(source)
    db.flush()

    if scenario != "no_active_links":
        db.add(FanpageSource(
            fanpage_id=brand.id,
            ig_source_id=source.id,
            is_active=True,
            trigger="viral_only" if scenario == "has_active_viral_only_link" else "every_post",
            minimum_likes=None if scenario == "has_active_link_without_min_likes" else 500,
        ))
        # Inactive link without minimum_likes must not prevent cleanup
        other_fp = _make_brand(db, name=f"Inactive {scenario}")
        db.add(FanpageSource(fanpage_id=other_fp.id, ig_source_id=source.id, is_active=False, minimum_likes=None))

    if scenario == "active_lane_link_without_min_likes":
        lane = _make_lane(db, brand, enabled=True)
        db.add(FanpageSource(fanpage_id=lane.id, ig_source_id=source.id, is_active=True, minimum_likes=None))

    age_h = 71 if scenario == "unmet_under_72h" else 73
    post = _make_post(
        db,
        source.id,
        code=f"code_{scenario}",
        latest_like_count=100,
        crawled_at=now - timedelta(hours=age_h),
        status=PostStatus.pending_fanout,
    )

    if scenario == "has_publish_job":
        db.add(PublishJob(post_id=post.id, fanpage_id=brand.id, content_type=ContentType.ig_repost, status=PublishJobStatus.pending_caption))

    if scenario in ("active_radar_decision_queued", "terminal_radar_decision_stale"):
        story = RadarStory(niche="f1", first_seen_at=now - timedelta(hours=80), last_member_at=now - timedelta(hours=80), status="watching")
        db.add(story)
        db.flush()
        status = DecisionStatus.QUEUED if scenario == "active_radar_decision_queued" else DecisionStatus.SKIPPED_STALE
        db.add(RadarStoryDecision(story_id=story.id, fanpage_id=brand.id, rule="confirmed", status=status, post_id=post.id))

    db.commit()

    post_dir = tmp_path / "posts" / str(post.uuid)
    post_dir.mkdir(parents=True)
    (post_dir / "0.jpg").touch()
    outside_file = tmp_path / "keep_me.jpg"
    outside_file.touch()

    monkeypatch.setattr(cleanup, "SessionLocal", lambda: db)
    monkeypatch.setattr(cleanup, "settings", SimpleNamespace(storage_base_path=str(tmp_path)))

    cleanup.cleanup_old_media.run()
    db.expire_all()

    refreshed = db.get(Post, post.id)
    assert post_dir.exists() is expected_kept
    assert outside_file.exists()
    assert bool(refreshed.image_local_paths) is expected_kept
    assert refreshed.status == (PostStatus.pending_fanout if expected_kept else PostStatus.cleaned)


def test_cleanup_unmet_keeps_when_unlinked_radar_or_watching_or_outside_posts_root(db, tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    source = IGSource(ig_username="clean_edge", is_active=True)
    brand = _make_brand(db, name="Clean Edge Brand")
    db.add(source)
    db.flush()
    db.add(FanpageSource(fanpage_id=brand.id, ig_source_id=source.id, is_active=True, minimum_likes=500))

    # 1. Unlinked QUEUED RadarStoryDecision matched via RadarPost shortcode -> kept
    post_radar = _make_post(db, source.id, code="edge_sc", latest_like_count=100, crawled_at=now - timedelta(hours=80))
    story = RadarStory(niche="f1", first_seen_at=now - timedelta(hours=80), last_member_at=now - timedelta(hours=80), status="watching")
    db.add(story)
    db.flush()
    db.add(RadarPost(ig_source_id=source.id, ig_username="clean_edge", shortcode="edge_sc", taken_at=now - timedelta(hours=80), media_type="image", story_id=story.id))
    db.add(RadarStoryDecision(story_id=story.id, fanpage_id=brand.id, rule="confirmed", status=DecisionStatus.QUEUED, post_id=None))

    # 2. _radar_still_watching True -> kept
    post_watch = _make_post(db, source.id, code="watch_sc", latest_like_count=100, crawled_at=now - timedelta(hours=80))

    # 3. Symlink under posts/<uuid> pointing outside posts root -> refused & target untouched
    post_sym = _make_post(db, source.id, code="sym_sc", latest_like_count=100, crawled_at=now - timedelta(hours=80))
    db.commit()

    (tmp_path / "posts").mkdir(parents=True)
    for p in (post_radar, post_watch):
        d = tmp_path / "posts" / str(p.uuid)
        d.mkdir()
        (d / "0.jpg").touch()
    outside_dir = tmp_path / "outside_target"
    outside_dir.mkdir()
    (outside_dir / "secret.jpg").touch()
    (tmp_path / "posts" / str(post_sym.uuid)).symlink_to(outside_dir)

    monkeypatch.setattr(cleanup, "SessionLocal", lambda: db)
    monkeypatch.setattr(cleanup, "settings", SimpleNamespace(storage_base_path=str(tmp_path)))
    orig_watch = cleanup._radar_still_watching
    monkeypatch.setattr(
        cleanup,
        "_radar_still_watching",
        lambda session, p, cur_now, max_h: True if p.id == post_watch.id else orig_watch(session, p, cur_now, max_h),
    )

    cleanup.cleanup_old_media.run()
    db.expire_all()

    assert (tmp_path / "posts" / str(post_radar.uuid)).exists()
    assert (tmp_path / "posts" / str(post_watch.uuid)).exists()
    assert (outside_dir / "secret.jpg").exists()
    assert db.get(Post, post_sym.id).status == PostStatus.stored
