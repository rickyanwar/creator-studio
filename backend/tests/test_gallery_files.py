"""A gallery file stays on disk while a post needs it; posts with an unknown result leave the Ready queue."""
import json
import sqlite3
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.gallery import GalleryImage
from app.models.publish_jobs import PublishJob, PublishJobStatus as S
from app.models.social_publishing import PublishDelivery
from app.services.gallery_files import remove_files
from app.tasks import cleanup

sqlite3.register_adapter(list, json.dumps)
sqlite3.register_adapter(dict, json.dumps)
SQLiteTypeCompiler.visit_ARRAY = lambda self, type_, **kw: "TEXT"
SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"
NOW = datetime.utcnow()


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _sqlite_now(_conn, _cursor, statement, parameters, _context, _many):
        return statement.replace("DEFAULT now()", "DEFAULT CURRENT_TIMESTAMP"), parameters

    for model in (GalleryImage, PublishJob, PublishDelivery):
        model.__table__.create(engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


def _photo(db, tmp_path, image_id=1):
    path = tmp_path / f"{image_id}.jpg"
    path.write_bytes(b"x")
    image = GalleryImage(id=image_id, keyword="lotus 79", local_path=str(path), public_url="u", source_image_url=f"s{image_id}",
                         width=100, height=100, source_engine="pinterest")
    db.add(image)
    return image, path


def _job(db, job_id, status, age_h=1, **kw):
    db.add(PublishJob(id=job_id, fanpage_id=1, status=status, is_deleted=False, created_at=NOW - timedelta(hours=age_h), **kw))


def _delivery(db, delivery_id, job_id, state, **kw):
    db.add(PublishDelivery(id=delivery_id, publish_job_id=job_id, destination_id=delivery_id, state=state, **kw))


@pytest.mark.parametrize("status, state, go_live_h, is_kept", [
    (S.published, "repliz_scheduled", 5, True),      # handed to Repliz, not live yet: the bug of 2026-12-18
    (S.published, "published", -30, False),          # live since yesterday
    (S.pending_design, None, None, True),            # the card still has to be made from this photo
    (S.skipped, None, None, False),
])
def test_file_of_a_waiting_post_is_not_removed(factory, tmp_path, status, state, go_live_h, is_kept):
    db = factory()
    image, path = _photo(db, tmp_path)
    go_live = NOW + timedelta(hours=go_live_h) if go_live_h is not None else None
    _job(db, 10, status, age_h=90, source_gallery_image_id=1, scheduled_for=go_live)
    if state:
        _delivery(db, 20, 10, state, scheduled_for=go_live)
    db.commit()
    assert remove_files(db, [image]) == ([1] if is_kept else [])
    assert path.exists() is is_kept


def test_file_is_found_by_path_and_unused_files_go(factory, tmp_path):
    db = factory()
    used, used_path = _photo(db, tmp_path, 1)
    free, free_path = _photo(db, tmp_path, 2)
    _job(db, 10, S.published, design_image_path=str(used_path), scheduled_for=NOW + timedelta(hours=2))
    db.commit()
    assert remove_files(db, [used, free]) == [1]
    assert used_path.exists() and not free_path.exists()


def test_only_old_unknown_results_leave_the_ready_queue(factory, monkeypatch):
    monkeypatch.setattr(cleanup, "SessionLocal", factory)
    db = factory()
    old, recent = NOW - timedelta(days=8), NOW - timedelta(days=2)
    for job_id, deliveries in {
        1: [("uncertain", old)],
        2: [("uncertain", recent)],                       # the Repliz check may still settle it
        3: [("uncertain", old), ("scheduled", None)],     # another copy is still to be posted
        4: [],                                            # not sent yet
    }.items():
        _job(db, job_id, S.pending_publish, age_h=300)
        for n, (state, since) in enumerate(deliveries):
            _delivery(db, job_id * 10 + n, job_id, state, uncertain_since=since)
    db.commit()
    assert cleanup.close_stale_uncertain_jobs() == 1
    db.expire_all()
    assert [j.status for j in db.query(PublishJob).order_by(PublishJob.id)] == [S.skipped] + [S.pending_publish] * 3
    assert db.get(PublishDelivery, 10).state == "uncertain"
