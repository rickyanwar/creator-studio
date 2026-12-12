"""Tests for release_read_tx and ensuring read transactions close before slow network/AI calls."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import DefaultClause, JSON, create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import release_read_tx
from app.models.design_templates import DesignTemplate
from app.models.fanpage_sources import FanpageSource
from app.models.gallery import GalleryImage
from app.models.ig_sources import IGSource
from app.models.news_sources import NewsSource
from app.models.posts import Post
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.radar import RadarAccount, RadarPost
from app.models.scraped_articles import ArticleStatus, ScrapedArticle
from app.models.settings import Settings as DBSettings
from app.models.social_publishing import SocialDestination
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services import gptcli_client, news_copywriter
from app.services.gptcli_client import GptcliTextEndpoint
from app.services.pro_poster.types import (
    ArtDirection,
    EventContext,
    PhotoSelection,
    PosterBrief,
    ProPosterResult,
    QAResult,
    Subject,
)
from app.services.prompt_polish import PolishUnavailable
from app.tasks import crawler, design_renderer, radar_crawl


@compiles(ARRAY, "sqlite")
def _compile_array(type_, compiler, **kw):
    return "JSON"


@compiles(JSONB, "sqlite")
def _compile_jsonb(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def sqlite_session():
    tables = (
        DBSettings.__table__,
        TargetFanpage.__table__,
        IGSource.__table__,
        FanpageSource.__table__,
        RadarAccount.__table__,
        RadarPost.__table__,
        Post.__table__,
        GalleryImage.__table__,
        NewsSource.__table__,
        ScrapedArticle.__table__,
        DesignTemplate.__table__,
        PublishJob.__table__,
        SocialDestination.__table__,
    )
    saved_cols = []
    for tbl in tables:
        for col in tbl.columns:
            if isinstance(col.type, ARRAY):
                saved_cols.append((col, col.type, col.server_default))
                col.type = JSON()
                col.server_default = DefaultClause("[]") if not col.nullable else None
            elif isinstance(col.type, JSONB):
                saved_cols.append((col, col.type, col.server_default))
                col.type = JSON()
            elif tbl is SocialDestination.__table__ and col.name == "supported_media":
                saved_cols.append((col, col.type, col.server_default))
                col.server_default = DefaultClause("[]")

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in tables:
        tbl.create(bind=engine, checkfirst=True)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()
        for col, orig_type, orig_default in saved_cols:
            col.type = orig_type
            col.server_default = orig_default


def test_release_read_tx_releases_read_only_transaction(sqlite_session):
    fp = TargetFanpage(name="F1 Hub", is_active=True)
    sqlite_session.add(fp)
    sqlite_session.commit()
    assert sqlite_session.in_transaction() is False

    loaded = sqlite_session.query(TargetFanpage).filter_by(id=fp.id).first()
    assert sqlite_session.in_transaction() is True

    assert release_read_tx(sqlite_session) is True
    assert sqlite_session.in_transaction() is False
    # Expired object reloads cleanly on next access
    assert loaded.name == "F1 Hub"


def test_release_read_tx_keeps_pending_new_dirty_and_deleted(sqlite_session):
    fp = TargetFanpage(name="MotoGP Hub", is_active=True)
    sqlite_session.add(fp)
    sqlite_session.commit()

    # Pending new
    new_fp = TargetFanpage(name="New Hub", is_active=True)
    sqlite_session.add(new_fp)
    assert sqlite_session.in_transaction() is True
    assert release_read_tx(sqlite_session) is False
    assert sqlite_session.in_transaction() is True
    assert new_fp in sqlite_session.new
    sqlite_session.rollback()

    # Pending dirty
    loaded = sqlite_session.query(TargetFanpage).filter_by(id=fp.id).first()
    loaded.name = "Updated Hub"
    assert release_read_tx(sqlite_session) is False
    assert sqlite_session.in_transaction() is True
    assert loaded in sqlite_session.dirty
    assert loaded.name == "Updated Hub"
    sqlite_session.rollback()

    # Pending deleted
    tpl = DesignTemplate(name="Tmp Tpl", category="news")
    sqlite_session.add(tpl)
    sqlite_session.commit()
    loaded_tpl = sqlite_session.query(DesignTemplate).filter_by(id=tpl.id).first()
    sqlite_session.delete(loaded_tpl)
    assert release_read_tx(sqlite_session) is False
    assert sqlite_session.in_transaction() is True
    assert loaded_tpl in sqlite_session.deleted
    sqlite_session.rollback()


def test_release_read_tx_not_in_transaction_returns_false(sqlite_session):
    assert sqlite_session.in_transaction() is False
    assert release_read_tx(sqlite_session) is False
    assert release_read_tx(None) is False


def test_radar_crawl_releases_tx_before_fetch(sqlite_session, monkeypatch):
    fp = TargetFanpage(name="Radar F1", is_active=True, radar_enabled=True, radar_niches=["f1"])
    acc = RadarAccount(ig_username="f1_radar_src", is_active=True, niche="f1", leader_score=0.0)
    sqlite_session.add_all([fp, acc])
    sqlite_session.commit()

    fake_redis = MagicMock()
    fake_redis.hget.return_value = None
    db_settings = SimpleNamespace(
        radar_very_hot_interval_min=8,
        radar_hot_window_h=24,
        radar_hot_interval_min=12,
        radar_cold_interval_min=60,
    )

    seen = {}

    def fake_fetch(usernames, amount=12):
        seen["in_transaction"] = sqlite_session.in_transaction()
        seen["usernames"] = usernames
        return {u: [] for u in usernames}

    monkeypatch.setattr("app.services.ig_viewer_scraper.fetch_many_recent_posts", fake_fetch)

    radar_crawl._process_radar_tick(sqlite_session, fake_redis, db_settings)

    assert seen["usernames"] == ["f1_radar_src"]
    assert seen["in_transaction"] is False


def test_crawler_releases_tx_before_fetch(sqlite_session, monkeypatch):
    fp = TargetFanpage(
        name="Repost Page",
        is_active=True,
        mode1_ig_repost_enabled=True,
        is_connected=True,
        repliz_account_id="rep-1",
    )
    src = IGSource(ig_username="crawl_target", is_active=True)
    sqlite_session.add_all([fp, src])
    sqlite_session.flush()
    sqlite_session.add(FanpageSource(fanpage_id=fp.id, ig_source_id=src.id, is_active=True))
    sqlite_session.commit()

    seen = {}

    def fake_fetch(username, amount=12):
        seen["in_transaction"] = sqlite_session.in_transaction()
        seen["username"] = username
        return []

    monkeypatch.setattr("app.services.ig_viewer_scraper.fetch_recent_posts", fake_fetch)

    crawler._crawl_source(sqlite_session, src.id)

    assert seen["username"] == "crawl_target"
    assert seen["in_transaction"] is False
    assert src.last_checked_at is not None
    assert src.last_crawl_error is None


def test_news_copywriter_releases_tx_before_gptcli_and_router(sqlite_session, monkeypatch):
    fp = TargetFanpage(name="F1 News", is_active=True, mode2_gallery_niches=["F1"])
    ns = NewsSource(name="Crash.net", category_url="https://example.com/rss")
    sqlite_session.add_all([fp, ns])
    sqlite_session.commit()

    art = ScrapedArticle(
        news_source_id=ns.id,
        article_url="https://example.com/story-1",
        scraped_title="Driver wins race",
        scraped_content="Full story text",
    )
    sqlite_session.add(art)
    sqlite_session.commit()

    loaded_fp = sqlite_session.query(TargetFanpage).filter_by(id=fp.id).first()
    loaded_art = sqlite_session.query(ScrapedArticle).filter_by(id=art.id).first()
    assert sqlite_session.in_transaction() is True

    seen_tx = []

    def fake_generate_text(*args, **kwargs):
        seen_tx.append(("gptcli", sqlite_session.in_transaction()))
        raise PolishUnavailable("chatgpt_busy", "busy")

    def fake_generate_caption(*args, **kwargs):
        seen_tx.append(("router", sqlite_session.in_transaction()))
        return ('{"type":"news","is_breaking":false,"title":"Title","subtitle":"Sub","caption":"Caption"}', "router")

    monkeypatch.setattr(gptcli_client, "generate_text", fake_generate_text)
    monkeypatch.setattr(news_copywriter, "generate_caption", fake_generate_caption)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", lambda **kwargs: None)
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(discussion_model="FlashFast"),
    )

    endpoint = GptcliTextEndpoint("http://localhost:8101", "tok", "kedua")
    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt",
        None,
        fanpage=loaded_fp,
        article=loaded_art,
        context="news_copy",
        endpoint=endpoint,
        thread="news-copy-f1",
    )

    assert parsed[2] == "Title"
    assert provider == "router"
    assert seen_tx == [("gptcli", False), ("router", False)]
    assert loaded_fp.name == "F1 News"
    assert loaded_art.scraped_title == "Driver wins race"


def _seed_render_job(sqlite_session, *, pro_poster_enabled: bool, design_not_before=None, url_suffix: str):
    db_settings = DBSettings(
        id=1,
        pro_poster_enabled=pro_poster_enabled,
        pro_poster_fanpage_ids=[] if pro_poster_enabled else None,
    )
    fp = TargetFanpage(
        name="Render Page",
        is_active=True,
        mode2_publish_mode=PublishMode.manual_review,
        mode2_gallery_niches=["F1"],
    )
    tpl = DesignTemplate(
        name="News Template",
        category="news",
        canvas_width=1080,
        canvas_height=1350,
        is_default=True,
        template_json={"objects": [{"placeholderRole": "title", "text": ""}]},
    )
    ns = NewsSource(name="Motorsport", category_url=f"https://example.com/feed-{url_suffix}")
    sqlite_session.add_all([db_settings, fp, tpl, ns])
    sqlite_session.commit()

    art = ScrapedArticle(
        news_source_id=ns.id,
        article_url=f"https://example.com/article-{url_suffix}",
        scraped_title="Headline",
        scraped_content="Body",
        status=ArticleStatus.copywritten,
    )
    sqlite_session.add(art)
    sqlite_session.commit()

    job = PublishJob(
        fanpage_id=fp.id,
        source_article_id=art.id,
        content_type=ContentType.news_content,
        status=PublishJobStatus.pending_design,
        design_title="Headline",
        design_subtitle="Sub",
        design_template_id=tpl.id,
        design_not_before=design_not_before,
    )
    sqlite_session.add(job)
    sqlite_session.commit()
    return art, job


def _patch_render_env(monkeypatch, sqlite_session, tmp_path, seen):
    def fake_prepare_design_images(session, tj, *args, **kwargs):
        seen["prepare_design_images"] = sqlite_session.in_transaction()
        return dict(tj), ["data:image/jpeg;base64,/9j/4AAQ"]

    def fake_httpx_post(*args, **kwargs):
        seen["httpx_post"] = sqlite_session.in_transaction()
        return SimpleNamespace(content=b"rendered-png", raise_for_status=lambda: None)

    monkeypatch.setattr(sqlite_session, "close", lambda: None)
    monkeypatch.setattr(design_renderer, "SessionLocal", lambda: sqlite_session)
    monkeypatch.setattr(design_renderer, "_release_queued_lock", lambda *a, **k: None)
    monkeypatch.setattr(design_renderer.settings, "storage_base_path", str(tmp_path))
    monkeypatch.setattr("app.services.design_images.prepare_design_images", fake_prepare_design_images)
    monkeypatch.setattr("app.services.design_images.focus_points_for", lambda *a, **k: [])
    monkeypatch.setattr("app.services.fb_share.group_jobs.is_group_only", lambda *a, **k: False)
    monkeypatch.setattr(design_renderer.httpx, "post", fake_httpx_post)


def test_design_renderer_releases_tx_before_slow_calls(sqlite_session, tmp_path, monkeypatch):
    art, job = _seed_render_job(sqlite_session, pro_poster_enabled=False, url_suffix="1")
    seen = {}

    def fake_source_news_main(*args, **kwargs):
        seen["source_news_main"] = sqlite_session.in_transaction()
        return "data:image/jpeg;base64,/9j/4AAQ", None

    _patch_render_env(monkeypatch, sqlite_session, tmp_path, seen)
    monkeypatch.setattr("app.services.design_images.source_news_main", fake_source_news_main)
    monkeypatch.setattr("app.services.design_images.single_photo_face_fits", lambda *a, **k: True)
    monkeypatch.setattr("app.services.design_images.fix_unsafe_single_photo_face", lambda *a, **k: None)

    design_renderer.render_design(job.id)

    assert seen == {
        "source_news_main": False,
        "prepare_design_images": False,
        "httpx_post": False,
    }
    sqlite_session.expire_all()
    assert sqlite_session.query(PublishJob).filter_by(id=job.id).one().status == PublishJobStatus.pending_publish
    assert sqlite_session.query(ScrapedArticle).filter_by(id=art.id).one().status == ArticleStatus.designed


def test_design_renderer_pro_poster_releases_tx_before_compose_and_render(sqlite_session, tmp_path, monkeypatch):
    _, job = _seed_render_job(
        sqlite_session,
        pro_poster_enabled=True,
        design_not_before=datetime(2026, 1, 1, tzinfo=timezone.utc).replace(tzinfo=None),
        url_suffix="2",
    )
    seen = {}

    def fake_compose(db, fanpage, j, article):
        seen["compose_pro_poster"] = sqlite_session.in_transaction()
        return ProPosterResult(
            image=b"poster-png",
            brief=PosterBrief(
                job_id=j.id,
                subjects=(Subject(name="Max Verstappen", role="hero"),),
                event=EventContext(series="Formula 1", vehicle="Formula 1 car", circuit="Monza"),
                story_type="result",
                mood="happy",
                badge_label="F1 NEWS",
                accent_colors=("#FF8000",),
            ),
            selection=PhotoSelection(hero=None),
            direction=ArtDirection(layout="hero_solo", prompt="p", refs=()),
            qa=QAResult(passed=True, scores={"event": 5}, issues=()),
            engine="gptcli",
            attempts=1,
            fallback_reason=None,
        )

    _patch_render_env(monkeypatch, sqlite_session, tmp_path, seen)
    monkeypatch.setattr("app.services.pro_poster.pipeline.compose_pro_poster", fake_compose)

    design_renderer.render_design(job.id)

    assert seen == {
        "compose_pro_poster": False,
        "prepare_design_images": False,
        "httpx_post": False,
    }
    sqlite_session.expire_all()
    refreshed = sqlite_session.query(PublishJob).filter_by(id=job.id).one()
    assert refreshed.status == PublishJobStatus.pending_publish
    assert refreshed.design_not_before is None
    assert refreshed.design_analysis_json["pro_poster_qa"]["passed"] is True
