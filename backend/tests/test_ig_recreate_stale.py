"""Tests for expiring stale ig_recreate pending_design jobs."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.models.design_templates import DesignTemplate
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.scraped_articles import ScrapedArticle
from app.models.target_fanpages import PublishMode, TargetFanpage
from app.services.visual_fair_queue import (
    IG_RECREATE_STALE_DAYS,
    expire_stale_pending_design_jobs,
    pick_next_news_job,
)
from backend.tests.test_visual_fair_queue import FakeRedis


@compiles(ARRAY, "sqlite")
def _compile_array(type_, compiler, **kw):
    return "TEXT"


@compiles(JSONB, "sqlite")
def _compile_jsonb(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    PublishJob.__table__.create(bind=engine)
    TargetFanpage.__table__.create(bind=engine)
    ScrapedArticle.__table__.create(bind=engine)
    DesignTemplate.__table__.create(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


def _make_fanpage(db, fid: int, is_active: bool) -> TargetFanpage:
    fp = TargetFanpage(
        id=fid,
        name=f"Page {fid}",
        is_active=is_active,
        mode2_publish_mode=PublishMode.auto,
    )
    db.add(fp)
    db.commit()
    return fp


def _make_job(
    db,
    jid: int,
    fanpage_id: int,
    content_type: ContentType,
    created_at: datetime,
    status: PublishJobStatus = PublishJobStatus.pending_design,
) -> PublishJob:
    job = PublishJob(
        id=jid,
        fanpage_id=fanpage_id,
        content_type=content_type,
        status=status,
        created_at=created_at,
        last_error="no distinct photo found" if content_type == ContentType.ig_recreate else None,
    )
    db.add(job)
    db.commit()
    return job


def test_old_ig_recreate_skipped(db_session):
    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    now_naive = now.replace(tzinfo=None)
    fp = _make_fanpage(db_session, 1, is_active=True)
    old_job = _make_job(
        db_session,
        101,
        fp.id,
        ContentType.ig_recreate,
        now_naive - timedelta(days=IG_RECREATE_STALE_DAYS + 1),
    )

    expired = expire_stale_pending_design_jobs(db_session, now)
    db_session.refresh(old_job)

    assert expired == 1
    assert old_job.status == PublishJobStatus.skipped
    assert old_job.last_error == "stale: IG recreate pending over 14 days"


def test_13_day_old_ig_recreate_kept(db_session):
    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    now_naive = now.replace(tzinfo=None)
    fp = _make_fanpage(db_session, 1, is_active=True)
    recent_ig = _make_job(
        db_session,
        102,
        fp.id,
        ContentType.ig_recreate,
        now_naive - timedelta(days=13),
    )

    expired = expire_stale_pending_design_jobs(db_session, now)
    db_session.refresh(recent_ig)

    assert expired == 0
    assert recent_ig.status == PublishJobStatus.pending_design


def test_inactive_page_recent_job_not_skipped(db_session):
    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    now_naive = now.replace(tzinfo=None)
    fp = _make_fanpage(db_session, 2, is_active=False)
    inactive_news = _make_job(
        db_session,
        103,
        fp.id,
        ContentType.news_content,
        now_naive - timedelta(days=3),
    )
    inactive_ig = _make_job(
        db_session,
        107,
        fp.id,
        ContentType.ig_recreate,
        now_naive - timedelta(days=13),
    )

    expired = expire_stale_pending_design_jobs(db_session, now)
    db_session.refresh(inactive_news)
    db_session.refresh(inactive_ig)

    assert expired == 0
    assert inactive_news.status == PublishJobStatus.pending_design
    assert inactive_ig.status == PublishJobStatus.pending_design


def test_active_page_recent_job_kept_via_pick_next_news_job(db_session):
    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    now_naive = now.replace(tzinfo=None)
    fp_active = _make_fanpage(db_session, 1, is_active=True)
    fp_inactive = _make_fanpage(db_session, 2, is_active=False)

    recent_active = _make_job(
        db_session,
        104,
        fp_active.id,
        ContentType.news_content,
        now_naive - timedelta(hours=3),
    )
    old_ig = _make_job(
        db_session,
        105,
        fp_active.id,
        ContentType.ig_recreate,
        now_naive - timedelta(days=15),
    )
    inactive_recent = _make_job(
        db_session,
        106,
        fp_inactive.id,
        ContentType.ig_recreate,
        now_naive - timedelta(days=3),
    )

    pick_next_news_job(db_session, FakeRedis(), now)
    db_session.refresh(recent_active)
    db_session.refresh(old_ig)
    db_session.refresh(inactive_recent)

    assert recent_active.status == PublishJobStatus.pending_design
    assert old_ig.status == PublishJobStatus.skipped
    assert old_ig.last_error == "stale: IG recreate pending over 14 days"
    assert inactive_recent.status == PublishJobStatus.pending_design
