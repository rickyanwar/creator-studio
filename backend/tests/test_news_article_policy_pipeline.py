"""Tests for Mode 2 editorial format policy wiring in news ingestion and copywriting."""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

sqlite3.register_adapter(list, json.dumps)
sqlite3.register_adapter(dict, json.dumps)
SQLiteTypeCompiler.visit_ARRAY = lambda self, type_, **kw: "TEXT"
SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"
SQLiteTypeCompiler.visit_UUID = lambda self, type_, **kw: "TEXT"

from app.models.design_templates import DesignTemplate
from app.models.fanpage_news_sources import FanpageNewsSource
from app.models.gallery import GalleryKeyword
from app.models.news_sources import NewsSource, RenderMode
from app.models.posts import Post
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.scraped_articles import ArticleStatus, ScrapedArticle
from app.models.settings import Settings
from app.models.social_publishing import SocialDestination
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services.news_copywriter import NewsCopy
from app.services.news_scraper import ExtractedArticle
from app.tasks import news_copywriter as news_copywriter_task
from app.tasks import news_scraper as news_scraper_task


class FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key, val, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = str(val)
        return True

    def delete(self, *keys):
        for k in keys:
            self.store.pop(k, None)


@pytest.fixture
def db_ctx(monkeypatch: pytest.MonkeyPatch):
    """In-memory SQLite DB with shared StaticPool sessionmaker."""
    sd_col = SocialDestination.__table__.columns["supported_media"]
    orig_sd = sd_col.server_default
    sd_col.server_default = None

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TargetFanpage.__table__.create(engine)
    SocialDestination.__table__.create(engine)
    Post.__table__.create(engine)
    DesignTemplate.__table__.create(engine)
    GalleryKeyword.__table__.create(engine)
    NewsSource.__table__.create(engine)
    FanpageNewsSource.__table__.create(engine)
    ScrapedArticle.__table__.create(engine)
    PublishJob.__table__.create(engine)
    Settings.__table__.create(engine)

    sd_col.server_default = orig_sd

    TestingSession = sessionmaker(bind=engine)
    monkeypatch.setattr(news_scraper_task, "SessionLocal", TestingSession)
    monkeypatch.setattr(news_copywriter_task, "SessionLocal", TestingSession)
    monkeypatch.setattr("app.services.fb_share.group_jobs.reserve_lane_slot", lambda *a, **kw: "test-slot")
    monkeypatch.setattr("app.services.fb_share.group_jobs.release_lane_slot", lambda *a, **kw: None)

    session = TestingSession()
    try:
        yield session, TestingSession
    finally:
        session.close()
        engine.dispose()


def _install_policy_stub(monkeypatch: pytest.MonkeyPatch, fn):
    stub_mod = types.ModuleType("app.services.news_article_policy")
    stub_mod.mode2_article_skip_reason = fn
    monkeypatch.setitem(sys.modules, "app.services.news_article_policy", stub_mod)


def _seed_fanpage_and_source(
    session: Session,
    *,
    render_mode: RenderMode = RenderMode.rss,
    editorial_gate: bool = False,
) -> tuple[TargetFanpage, NewsSource]:
    fp = TargetFanpage(
        name="F1 Hub",
        repliz_account_id="rep-f1-1",
        is_connected=True,
        is_active=True,
        mode2_news_content_enabled=True,
        mode2_publish_mode=PublishMode.auto,
        mode2_editorial_gate_enabled=editorial_gate,
        mode2_gallery_niches=["F1"],
    )
    source = NewsSource(
        name="Motorsport Test Feed",
        category_url="https://example.com/f1/feed",
        render_mode=render_mode,
        is_active=True,
        max_age_days=3,
        article_list_selector="a.card" if render_mode != RenderMode.rss else None,
        title_selector="h1" if render_mode != RenderMode.rss else None,
        content_selector="article" if render_mode != RenderMode.rss else None,
    )
    session.add_all([fp, source])
    session.flush()
    session.add(FanpageNewsSource(fanpage_id=fp.id, news_source_id=source.id, is_active=True))
    session.commit()
    return fp, source


@pytest.mark.parametrize("render_mode", [RenderMode.rss, RenderMode.static])
def test_rss_and_selector_collectors_share_policy_skip_and_queue_behavior(
    db_ctx,
    monkeypatch: pytest.MonkeyPatch,
    render_mode: RenderMode,
):
    session, TestingSession = db_ctx
    _, source = _seed_fanpage_and_source(session, render_mode=render_mode)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    disallowed_url = f"https://example.com/{render_mode.value}/how-to-watch-abu-dhabi"
    allowed_url = f"https://example.com/{render_mode.value}/official-driver-of-the-day"

    disallowed_item = ExtractedArticle(
        url=disallowed_url,
        title="How to watch F1 Abu Dhabi GP: TV channel and stream times",
        content="Here is how to watch the Abu Dhabi Grand Prix live on Sky Sports F1 and F1 TV.",
        image_url="https://cdn.example.com/guide.jpg",
        published_at=now - timedelta(hours=1),
    )
    allowed_item = ExtractedArticle(
        url=allowed_url,
        title="Formula 1 Driver of the Day: Official Abu Dhabi GP vote",
        content="Cast your vote in the official Formula 1 Driver of the Day poll after the race.",
        image_url="https://cdn.example.com/dotd.jpg",
        published_at=now - timedelta(hours=1),
    )

    calls: list[tuple[str, str, str | None]] = []

    def stub_policy(title: str, content: str, url: str | None = None):
        calls.append((title, content, url))
        if "How to watch" in title:
            return "watch_guide"
        return None

    _install_policy_stub(monkeypatch, stub_policy)

    delayed_ids: list[int] = []
    monkeypatch.setattr(news_copywriter_task.copywrite_article, "delay", lambda aid: delayed_ids.append(aid))
    monkeypatch.setattr(news_scraper_task.time, "sleep", lambda _s: None)

    fake_engine = MagicMock()
    if render_mode == RenderMode.rss:
        fake_engine.fetch_rss.return_value = "<rss/>"
        fake_engine.extract_rss_items.return_value = [disallowed_item, allowed_item]
    else:
        fake_engine.fetch_html.side_effect = ["<html/>", "<art1/>", "<art2/>"]
        fake_engine.extract_article_links.return_value = [disallowed_url, allowed_url]
        fake_engine.extract_article.side_effect = [disallowed_item, allowed_item]
    monkeypatch.setattr("app.services.news_scraper", fake_engine)

    news_scraper_task.scrape_source(source.id)

    assert len(calls) == 2

    check_db = TestingSession()
    try:
        refreshed_source = check_db.query(NewsSource).filter_by(id=source.id).one()
        assert refreshed_source.last_scrape_error is None

        rows = {
            r.article_url: r
            for r in check_db.query(ScrapedArticle).filter_by(news_source_id=source.id).all()
        }
        assert set(rows.keys()) == {disallowed_url, allowed_url}

        skipped_row = rows[disallowed_url]
        assert skipped_row.status == ArticleStatus.skipped
        assert skipped_row.is_processed is True
        assert skipped_row.scraped_title == disallowed_item.title
        assert skipped_row.scraped_content == disallowed_item.content
        assert skipped_row.scraped_image_url == disallowed_item.image_url
        assert skipped_row.article_published_at == disallowed_item.published_at

        good_row = rows[allowed_url]
        assert good_row.status == ArticleStatus.scraped
        assert delayed_ids == [good_row.id]
    finally:
        check_db.close()

    # Second run sees both URLs in ScrapedArticle dedup lookup (including skipped) and skips both.
    if render_mode == RenderMode.static:
        fake_engine.fetch_html.side_effect = ["<html/>"]
        fake_engine.extract_article.side_effect = AssertionError("should not refetch deduped URLs")
    news_scraper_task.scrape_source(source.id)
    assert len(delayed_ids) == 1


def test_save_extracted_articles_preserves_counters_branches_integrity_and_safe_logging(
    db_ctx,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    session, _ = db_ctx
    _, source = _seed_fanpage_and_source(session)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    preexisting_url = "https://example.com/already-raced"
    session.add(
        ScrapedArticle(
            news_source_id=source.id,
            article_url=preexisting_url,
            scraped_title="Existing",
            scraped_content="Existing body",
            status=ArticleStatus.skipped,
        )
    )
    session.commit()

    policy_seen_urls: list[str | None] = []

    def stub_policy(title: str, content: str, url: str | None = None):
        policy_seen_urls.append(url)
        if "Who gets your vote" in title or "already-raced" in (url or ""):
            return "fan_poll"
        return None

    _install_policy_stub(monkeypatch, stub_policy)
    delayed_ids: list[int] = []
    monkeypatch.setattr(news_copywriter_task.copywrite_article, "delay", lambda aid: delayed_ids.append(aid))

    raw_secret_body = "UNIQUE_RAW_BODY_DO_NOT_LOG_98765"
    batch = [
        ExtractedArticle(url="https://example.com/video", skip_reason="video content, not a text article"),
        ExtractedArticle(url="https://example.com/broken", errors=["missing content"], permanent_failure=True),
        ExtractedArticle(
            url="https://example.com/too-old",
            title="How to watch old race",
            content="Old watch guide body",
            published_at=now - timedelta(days=10),
        ),
        ExtractedArticle(
            url="https://example.com/media-poll",
            title="Who gets your vote as top driver?",
            content=raw_secret_body,
            published_at=now - timedelta(hours=2),
        ),
        ExtractedArticle(
            url=preexisting_url,
            title="Duplicate concurrent poll",
            content="Concurrent duplicate body",
            published_at=now - timedelta(hours=2),
        ),
        ExtractedArticle(
            url="https://example.com/race-report",
            title="Norris wins dramatic Abu Dhabi showdown",
            content="Lando Norris controlled the closing stint to seal victory.",
            published_at=now - timedelta(hours=1),
        ),
    ]

    with caplog.at_level(logging.INFO, logger=news_scraper_task.__name__):
        saved, skipped_old, errors = news_scraper_task._save_extracted_articles(session, source, batch)

    assert saved == 1
    assert skipped_old == 1
    assert errors == ["https://example.com/broken: missing content"]
    # Validity and max-age branches ran before policy classification.
    assert "https://example.com/too-old" not in policy_seen_urls
    assert "https://example.com/video" not in policy_seen_urls
    assert "https://example.com/broken" not in policy_seen_urls

    poll_row = session.query(ScrapedArticle).filter_by(article_url="https://example.com/media-poll").one()
    assert poll_row.status == ArticleStatus.skipped
    assert poll_row.scraped_content == raw_secret_body

    broken_row = session.query(ScrapedArticle).filter_by(article_url="https://example.com/broken").one()
    assert broken_row.status == ArticleStatus.skipped

    good_row = session.query(ScrapedArticle).filter_by(article_url="https://example.com/race-report").one()
    assert good_row.status == ArticleStatus.scraped
    assert delayed_ids == [good_row.id]

    assert "fan_poll" in caplog.text
    assert str(source.id) in caplog.text
    assert str(poll_row.id) in caplog.text
    assert raw_secret_body not in caplog.text


def test_copywrite_article_skips_previously_scraped_disallowed_article_before_subscribers_or_ai(
    db_ctx,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    session, _ = db_ctx
    fp, source = _seed_fanpage_and_source(session, editorial_gate=True)

    # Another fanpage already had a historical PublishJob on this article — must stay untouched.
    other_fp = TargetFanpage(name="Other FP", repliz_account_id="rep-other", is_connected=True, is_active=True)
    session.add(other_fp)
    session.flush()

    raw_body = "RAW_POLICY_EXCLUDED_BODY_XYZ"
    article = ScrapedArticle(
        news_source_id=source.id,
        article_url="https://example.com/watch-valencia",
        scraped_title="MotoGP Valencia test: Live stream, TV schedule and how to watch",
        scraped_content=raw_body,
        status=ArticleStatus.scraped,
        scraped_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10),
    )
    session.add(article)
    session.flush()

    existing_job = PublishJob(
        fanpage_id=other_fp.id,
        source_article_id=article.id,
        content_type=ContentType.news_content,
        design_title="Old title",
        status=PublishJobStatus.published,
    )
    session.add(existing_job)
    session.commit()

    fake_redis = FakeRedis()
    monkeypatch.setattr(news_copywriter_task, "_redis", lambda: fake_redis)
    _install_policy_stub(monkeypatch, lambda title, content, url=None: "watch_guide")

    def _boom(*a, **kw):
        raise AssertionError("Downstream subscriber/editorial/dedup/AI/render must not run")

    monkeypatch.setattr(news_copywriter_task, "_subscribed_fanpages", _boom)
    monkeypatch.setattr("app.services.editorial_gate.evaluate_article", _boom)
    monkeypatch.setattr("app.services.news_dedup.find_duplicate_job", _boom)
    monkeypatch.setattr("app.services.news_copywriter.generate_news_copy", _boom)
    monkeypatch.setattr("app.tasks.design_renderer.render_design.apply_async", _boom)
    monkeypatch.setattr(news_copywriter_task.copywrite_article, "retry", _boom)

    with caplog.at_level(logging.INFO, logger=news_copywriter_task.__name__):
        news_copywriter_task.copywrite_article(article.id)

    session.expire_all()
    refreshed = session.query(ScrapedArticle).filter_by(id=article.id).one()
    assert refreshed.status == ArticleStatus.skipped
    assert refreshed.is_processed is True
    assert news_copywriter_task._article_lock_key(article.id) not in fake_redis.store

    # Existing job untouched, and no new job created for fp.
    jobs = session.query(PublishJob).filter_by(source_article_id=article.id).all()
    assert len(jobs) == 1
    assert jobs[0].id == existing_job.id
    assert jobs[0].status == PublishJobStatus.published

    # Sweep ignores now-skipped article.
    dispatched: list[int] = []
    monkeypatch.setattr(news_copywriter_task.copywrite_article, "delay", lambda aid: dispatched.append(aid))
    news_copywriter_task.copywrite_pending_articles()
    assert dispatched == []

    assert "watch_guide" in caplog.text
    assert str(article.id) in caplog.text
    assert str(source.id) in caplog.text
    assert raw_body not in caplog.text


def test_copywrite_article_proceeds_for_allowed_article_and_exits_early_when_already_skipped(
    db_ctx,
    monkeypatch: pytest.MonkeyPatch,
):
    session, _ = db_ctx
    fp, source = _seed_fanpage_and_source(session)

    allowed = ScrapedArticle(
        news_source_id=source.id,
        article_url="https://example.com/motogp-official-vote",
        scraped_title="Get ready to vote: Rider of the Race is back for 2026",
        scraped_content="Official MotoGP Rider of the Race voting opens on motogp.com.",
        status=ArticleStatus.scraped,
    )
    already_skipped = ScrapedArticle(
        news_source_id=source.id,
        article_url="https://example.com/already-skipped",
        scraped_title="How to watch sprint",
        scraped_content="TV guide",
        status=ArticleStatus.skipped,
    )
    session.add_all([allowed, already_skipped])
    session.commit()

    fake_redis = FakeRedis()
    monkeypatch.setattr(news_copywriter_task, "_redis", lambda: fake_redis)

    policy_calls: list[int] = []

    def stub_policy(title: str, content: str, url: str | None = None):
        policy_calls.append(1)
        return None

    _install_policy_stub(monkeypatch, stub_policy)

    rendered_jobs: list[int] = []
    monkeypatch.setattr("app.services.news_dedup.find_duplicate_job", lambda *a, **kw: None)
    monkeypatch.setattr(
        "app.services.news_copywriter.generate_news_copy",
        lambda *_a, **_kw: NewsCopy(
            category="news",
            title="Rider of the Race returns for **2026 season**",
            subtitle="MotoGP",
            caption="Official voting returns.",
            is_breaking=False,
            provider="router",
        ),
    )
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: None)
    monkeypatch.setattr("app.tasks.design_renderer.render_design.apply_async", lambda args, **kw: rendered_jobs.append(args[0]))

    news_copywriter_task.copywrite_article(allowed.id)

    session.expire_all()
    refreshed = session.query(ScrapedArticle).filter_by(id=allowed.id).one()
    assert refreshed.status == ArticleStatus.copywritten
    assert refreshed.is_processed is True
    assert len(rendered_jobs) == 1
    assert len(policy_calls) == 1
    assert news_copywriter_task._article_lock_key(allowed.id) not in fake_redis.store

    # Already skipped article must exit at status guard before policy check.
    news_copywriter_task.copywrite_article(already_skipped.id)
    assert len(policy_calls) == 1
    assert news_copywriter_task._article_lock_key(already_skipped.id) not in fake_redis.store


def test_integrated_real_classifier_blocks_guides_and_polls_across_ingest_and_copywrite(
    db_ctx,
    monkeypatch: pytest.MonkeyPatch,
):
    policy_mod = pytest.importorskip("app.services.news_article_policy")
    assert callable(policy_mod.mode2_article_skip_reason)

    session, _ = db_ctx
    _, source = _seed_fanpage_and_source(session)

    fake_redis = FakeRedis()
    monkeypatch.setattr(news_copywriter_task, "_redis", lambda: fake_redis)
    delayed: list[int] = []
    monkeypatch.setattr(news_copywriter_task.copywrite_article, "delay", lambda aid: delayed.append(aid))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    watch_guide = ExtractedArticle(
        url="https://www.autosport.com/f1/news/how-to-watch-f1-abu-dhabi-gp/10000001/",
        title="How to watch F1 Abu Dhabi GP: Live stream, TV channel and start times",
        content=(
            "Everything you need to know about how to watch the Formula 1 Abu Dhabi Grand Prix, "
            "including UK TV coverage on Sky Sports F1, F1 TV Pro streaming, and session start times."
        ),
        published_at=now - timedelta(hours=1),
    )
    publisher_poll = ExtractedArticle(
        url="https://www.crash.net/motogp/news/10000002/1/poll-who-will-win-valencia-gp",
        title="POLL: Who will win the MotoGP Valencia Grand Prix? Have your say",
        content=(
            "Vote in our Crash.net reader poll below to tell us which rider you think will win Sunday's race. "
            "Share your prediction in our fan poll."
        ),
        published_at=now - timedelta(hours=1),
    )

    saved, skipped_old, errors = news_scraper_task._save_extracted_articles(
        session, source, [watch_guide, publisher_poll]
    )
    assert saved == 0
    assert skipped_old == 0
    assert errors == []
    assert delayed == []

    watch_row = session.query(ScrapedArticle).filter_by(article_url=watch_guide.url).one()
    poll_row = session.query(ScrapedArticle).filter_by(article_url=publisher_poll.url).one()
    assert watch_row.status == ArticleStatus.skipped
    assert poll_row.status == ArticleStatus.skipped

    # Also verify previously scraped backlog row gets skipped before subscriber/AI work.
    backlog_guide = ScrapedArticle(
        news_source_id=source.id,
        article_url="https://www.motorsport.com/motogp/news/how-to-watch-motogp-valencia-test/999999/",
        scraped_title="How to watch MotoGP Valencia test: Live stream and TV guide",
        scraped_content="Find out how to watch the MotoGP Valencia test live on TNT Sports and MotoGP VideoPass.",
        status=ArticleStatus.scraped,
    )
    session.add(backlog_guide)
    session.commit()

    def _no_ai(*a, **kw):
        raise AssertionError("AI/subscriber path must not run for policy-skipped backlog article")

    monkeypatch.setattr(news_copywriter_task, "_subscribed_fanpages", _no_ai)
    monkeypatch.setattr("app.services.news_copywriter.generate_news_copy", _no_ai)

    news_copywriter_task.copywrite_article(backlog_guide.id)
    session.expire_all()
    assert session.query(ScrapedArticle).filter_by(id=backlog_guide.id).one().status == ArticleStatus.skipped


def test_integrated_real_classifier_allows_official_f1_motogp_votes_and_race_report(
    db_ctx,
    monkeypatch: pytest.MonkeyPatch,
):
    policy_mod = pytest.importorskip("app.services.news_article_policy")
    assert callable(policy_mod.mode2_article_skip_reason)

    session, _ = db_ctx
    _, source = _seed_fanpage_and_source(session)

    fake_redis = FakeRedis()
    monkeypatch.setattr(news_copywriter_task, "_redis", lambda: fake_redis)
    delayed: list[int] = []
    monkeypatch.setattr(news_copywriter_task.copywrite_article, "delay", lambda aid: delayed.append(aid))

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    items = [
        ExtractedArticle(
            url="https://www.formula1.com/en/results/2026/awards/driver-of-the-day",
            title="Formula 1 Driver of the Day 2026 results",
            content="Official Formula 1 Driver of the Day fan vote results for the 2026 season.",
            published_at=now - timedelta(hours=1),
        ),
        ExtractedArticle(
            url="https://www.motogp.com/en/news/2026/02/25/get-ready-to-vote-rider-of-the-race-is-back-for-2026/879007",
            title="Get ready to vote: Rider of the Race is back for 2026!",
            content="MotoGP's official Rider of the Race fan vote returns for the 2026 championship.",
            published_at=now - timedelta(hours=1),
        ),
        ExtractedArticle(
            url="https://www.motorsport.com/f1/news/abu-dhabi-gp-race-report/10000003/",
            title="Piastri claims Abu Dhabi GP victory after late safety car restart",
            content="Oscar Piastri won the Abu Dhabi Grand Prix ahead of Charles Leclerc after a late restart.",
            published_at=now - timedelta(hours=1),
        ),
    ]

    saved, skipped_old, errors = news_scraper_task._save_extracted_articles(session, source, items)
    assert saved == 3
    assert skipped_old == 0
    assert errors == []
    assert len(delayed) == 3

    monkeypatch.setattr("app.services.news_dedup.find_duplicate_job", lambda *a, **kw: None)
    monkeypatch.setattr(
        "app.services.news_copywriter.generate_news_copy",
        lambda *_a, **_kw: NewsCopy(
            category="news",
            title="Official vote and race **headline**",
            subtitle="Motorsport",
            caption="Official motorsport update.",
            is_breaking=False,
            provider="router",
        ),
    )
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: None)
    monkeypatch.setattr("app.tasks.design_renderer.render_design.apply_async", lambda *a, **kw: None)

    for article_id in delayed:
        news_copywriter_task.copywrite_article(article_id)
        session.expire_all()
        row = session.query(ScrapedArticle).filter_by(id=article_id).one()
        assert row.status == ArticleStatus.copywritten
        job = session.query(PublishJob).filter_by(source_article_id=article_id).one()
        assert job.status == PublishJobStatus.pending_design
