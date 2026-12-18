"""Deterministic tests for owner demand-limited gallery scheduling."""

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.gallery import GalleryImage, GalleryKeyword
from app.models.scraped_articles import ScrapedArticle
from app.models.settings import Settings
from app.tasks import gallery_downloader

sqlite3.register_adapter(list, json.dumps)
sqlite3.register_adapter(dict, json.dumps)
SQLiteTypeCompiler.visit_ARRAY = lambda self, type_, **kw: "TEXT"
SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"


class _NonClosingSession:
    def __init__(self, session):
        self._session = session

    def close(self):
        pass

    def __getattr__(self, name):
        return getattr(self._session, name)


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.data:
            return False
        self.data[key] = value
        self.ttls[key] = ex
        return True

    def delete(self, *keys: str):
        for k in keys:
            self.data.pop(k, None)
            self.ttls.pop(k, None)


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _sqlite_now(_conn, _cursor, statement, parameters, _context, _many):
        return statement.replace("DEFAULT now()", "DEFAULT CURRENT_TIMESTAMP"), parameters

    for model in (Settings, GalleryKeyword, GalleryImage, ScrapedArticle):
        model.__table__.create(engine)

    with sessionmaker(bind=engine)() as session:
        session.add(Settings(id=1, gallery_scraping_paused=False))
        session.commit()
        yield session
    engine.dispose()


def _add_images(db, keyword: str, count: int, *, fresh: bool = True, favorite: bool = False, reviewed: bool = False, idx_start: int = 0):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    last_used = None if fresh else now - timedelta(days=1)
    reviewed_at = now - timedelta(days=1) if reviewed else None
    for i in range(idx_start, idx_start + count):
        db.add(
            GalleryImage(
                keyword=keyword,
                extra_keywords=[],
                source_image_url=f"https://media.gettyimages.com/id/{keyword.replace(' ', '_')}_{i}/photo/p.jpg",
                local_path=f"/tmp/{keyword}_{i}.jpg",
                public_url=f"http://localhost/media/{keyword}_{i}.jpg",
                width=800,
                height=600,
                source_engine="9router",
                last_used_at=last_used,
                is_favorite=favorite,
                reviewed_at=reviewed_at,
                downloaded_at=now - timedelta(days=100 - (i % 90)),
            )
        )
    db.commit()


def _mention_keyword(db, keyword: str):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db.add(
        ScrapedArticle(
            news_source_id=1,
            article_url=f"https://example.com/{keyword.replace(' ', '-')}-{now.timestamp()}",
            scraped_title=f"Breaking news about {keyword}",
            scraped_content=f"Article mentioning {keyword} today",
            scraped_at=now - timedelta(hours=1),
        )
    )
    db.commit()


def test_browser_schedule_skips_outside_event_when_fresh_pool_sufficient_even_if_mentioned(db_session):
    kw = GalleryKeyword(keyword="charles leclerc", niche="F1", is_active=True)
    db_session.add(kw)
    db_session.commit()
    _mention_keyword(db_session, "charles leclerc")
    # Default floor target is 8; 8 fresh photos is sufficient even though mentioned.
    _add_images(db_session, "charles leclerc", 8, fresh=True)

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=True), \
         patch("app.services.image_downloader._redis", return_value=FakeRedis()), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay:
        gallery_downloader.download_all_keywords.run()

    mock_delay.assert_not_called()


def test_browser_schedule_shortage_caps_needed_and_preserves_quiet_and_active_ceilings(db_session):
    # Keyword 1: mentioned (active ceiling 500), target=30 (14 recent picks -> 14/(30/7)*3 = 9.8 -> 10, wait: 35 picks -> 35/(30/7)*3 = 24.5 -> 25),
    # fresh=5 -> shortage=20, capped to 12 per sweep.
    kw_mentioned = GalleryKeyword(keyword="lando norris", niche="F1", is_active=True)
    # Keyword 2: quiet (ceiling 60), 57 active (57 used recently -> fresh=0, active=57, room=3, target>=8 -> min(shortage, room=3, 12)=3).
    kw_quiet = GalleryKeyword(keyword="alex albon", niche="F1", is_active=True)
    db_session.add_all([kw_mentioned, kw_quiet])
    db_session.commit()

    _mention_keyword(db_session, "lando norris")
    _add_images(db_session, "lando norris", 35, fresh=False, idx_start=0)
    _add_images(db_session, "lando norris", 5, fresh=True, idx_start=35)

    _add_images(db_session, "alex albon", 57, fresh=False, idx_start=0)

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=True), \
         patch("app.services.image_downloader._redis", return_value=FakeRedis()), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay:
        gallery_downloader.download_all_keywords.run()

    assert mock_delay.call_count == 2
    calls = {c.args[0]: c.kwargs for c in mock_delay.call_args_list}
    assert calls[kw_mentioned.id] == {"max_num": 12, "allow_topup": False}
    assert calls[kw_quiet.id] == {"max_num": 3, "allow_topup": False}


def test_browser_schedule_event_window_tops_up_even_when_fresh_sufficient_and_keeps_eviction_protections(db_session):
    today_wib = datetime.now(gallery_downloader._WIB).date()

    # Keyword 1: in event window, plenty of fresh stock (20 >= 8), below 500 -> still tops up (capped at 12)
    kw_event_room = GalleryKeyword(keyword="marc marquez", niche="MotoGP", is_active=True, next_event_date=today_wib)
    # Keyword 2: in event window, at 500 ceiling, 470 protected (favorite) + 30 evictable -> evicts only 12, requests 12
    kw_event_cap = GalleryKeyword(keyword="pecco bagnaia", niche="MotoGP", is_active=True, next_event_date=today_wib)
    # Keyword 3: in event window, at 500 ceiling, ALL 500 protected -> evicts 0, skipped (does not consume slot)
    kw_event_locked = GalleryKeyword(keyword="jorge martin", niche="MotoGP", is_active=True, next_event_date=today_wib)
    db_session.add_all([kw_event_room, kw_event_cap, kw_event_locked])
    db_session.commit()

    _add_images(db_session, "marc marquez", 20, fresh=True)
    _add_images(db_session, "pecco bagnaia", 470, fresh=True, favorite=True, idx_start=0)
    _add_images(db_session, "pecco bagnaia", 30, fresh=True, favorite=False, reviewed=False, idx_start=470)
    _add_images(db_session, "jorge martin", 500, fresh=True, reviewed=True)

    # Order: kw_event_locked (id=3) would sort last anyway, so reverse IDs by giving locked oldest timestamp
    kw_event_locked.last_downloaded_at = None
    kw_event_room.last_downloaded_at = datetime(2026, 12, 10, 0, 0)
    kw_event_cap.last_downloaded_at = datetime(2026, 12, 11, 0, 0)
    db_session.commit()

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=True), \
         patch("app.services.image_downloader._redis", return_value=FakeRedis()), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay:
        gallery_downloader.download_all_keywords.run()

    # kw_event_locked had 0 evictable -> skipped without consuming one of the 2 dispatch slots!
    assert mock_delay.call_count == 2
    assert [c.args[0] for c in mock_delay.call_args_list] == [kw_event_room.id, kw_event_cap.id]
    assert mock_delay.call_args_list[0].kwargs == {"max_num": 12, "allow_topup": False}
    assert mock_delay.call_args_list[1].kwargs == {"max_num": 12, "allow_topup": False}
    # Capped eviction: only 12 evicted (not 30) and all 470 favorites preserved for pecco bagnaia
    evicted_count = db_session.query(GalleryImage).filter_by(keyword="pecco bagnaia", is_deleted=True).count()
    fav_remaining = db_session.query(GalleryImage).filter_by(keyword="pecco bagnaia", is_deleted=False, is_favorite=True).count()
    assert evicted_count == 12
    assert fav_remaining == 470


def test_browser_schedule_priority_sorting_and_2_keyword_cap(db_session):
    today_wib = datetime.now(gallery_downloader._WIB).date()
    old = datetime(2026, 12, 1, 0, 0)
    older = datetime(2026, 11, 20, 0, 0)

    # Non-event with None (oldest) — should come AFTER event keywords
    k_none_nonevent = GalleryKeyword(keyword="non_event_none", niche="F1", is_active=True, last_downloaded_at=None)
    # Event with timestamp
    k_event_dated = GalleryKeyword(keyword="event_dated", niche="F1", is_active=True, next_event_date=today_wib, last_downloaded_at=old)
    # Event with None (id higher)
    k_event_none_b = GalleryKeyword(keyword="event_none_b", niche="F1", is_active=True, next_event_date=today_wib, last_downloaded_at=None)
    # Event with None (id lower) — created after, wait: force id order by inserting in order:
    db_session.add_all([k_none_nonevent, k_event_dated, k_event_none_b])
    db_session.commit()

    # Add a 4th keyword: non-event older timestamp
    k_older_nonevent = GalleryKeyword(keyword="non_event_older", niche="F1", is_active=True, last_downloaded_at=older)
    db_session.add(k_older_nonevent)
    db_session.commit()

    # Add a 5th keyword: event with None and higher id than k_event_none_b
    k_event_none_c = GalleryKeyword(keyword="event_none_c", niche="F1", is_active=True, next_event_date=today_wib, last_downloaded_at=None)
    db_session.add(k_event_none_c)
    db_session.commit()

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=True), \
         patch("app.services.image_downloader._redis", return_value=FakeRedis()), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay:
        gallery_downloader.download_all_keywords.run()

    # Top 2 must be event + None sorted by id ascending (k_event_none_b, k_event_none_c)
    assert [c.args[0] for c in mock_delay.call_args_list] == [k_event_none_b.id, k_event_none_c.id]

    # Mark those two as recently downloaded and run next sweep -> next should be k_event_dated, then k_none_nonevent!
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    k_event_none_b.last_downloaded_at = now
    k_event_none_c.last_downloaded_at = now
    db_session.commit()

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=True), \
         patch("app.services.image_downloader._redis", return_value=FakeRedis()), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay2:
        gallery_downloader.download_all_keywords.run()

    assert [c.args[0] for c in mock_delay2.call_args_list] == [k_event_dated.id, k_none_nonevent.id]


def test_browser_schedule_paused_and_duplicate_sweep_claim(db_session):
    kw = GalleryKeyword(keyword="max verstappen", niche="F1", is_active=True)
    db_session.add(kw)
    db_session.commit()

    # 1. Global pause skips even in browser mode
    db_session.query(Settings).filter_by(id=1).update({"gallery_scraping_paused": True})
    db_session.commit()
    fake = FakeRedis()

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=True), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay:
        gallery_downloader.download_all_keywords.run()

    mock_delay.assert_not_called()
    assert fake.data == {}

    # 2. Unpaused: first sweep claims and dispatches; duplicate queued sweep is skipped
    db_session.query(Settings).filter_by(id=1).update({"gallery_scraping_paused": False})
    db_session.commit()

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=True), \
         patch("app.services.image_downloader._redis", return_value=fake), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay:
        gallery_downloader.download_all_keywords.run()
        gallery_downloader.download_all_keywords.run()

    assert mock_delay.call_count == 1
    assert gallery_downloader._BROWSER_SWEEP_CLAIM_KEY in fake.data


def test_manual_download_now_and_blank_config_legacy_unaffected(db_session, tmp_path):
    # Blank config legacy: 3 mentioned keywords outside event window with 8 fresh photos each ->
    # legacy STILL dispatches all 3 toward 500 with allow_topup=True!
    kws = []
    for name in ("driver one", "driver two", "driver three"):
        kw = GalleryKeyword(keyword=name, niche="F1", is_active=True)
        db_session.add(kw)
        db_session.commit()
        _mention_keyword(db_session, name)
        _add_images(db_session, name, 8, fresh=True)
        kws.append(kw)

    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch("app.services.image_downloader._getty_browser_configured", return_value=False), \
         patch.object(gallery_downloader.download_keyword, "delay") as mock_delay:
        gallery_downloader.download_all_keywords.run()

    assert mock_delay.call_count == 3
    for c in mock_delay.call_args_list:
        assert c.kwargs == {"max_num": 500 - 8, "allow_topup": True}

    # Manual "Download Now" (download_keyword.run with defaults) keeps full max_images room & allow_topup=True
    with patch.object(gallery_downloader, "SessionLocal", return_value=_NonClosingSession(db_session)), \
         patch.object(gallery_downloader, "settings", SimpleNamespace(storage_base_path=str(tmp_path), storage_base_url="http://localhost/media")), \
         patch("app.services.image_downloader.download_images", return_value=[]) as mock_dl:
        gallery_downloader.download_keyword.run(kws[0].id)

    mock_dl.assert_called_once()
    assert mock_dl.call_args.kwargs["max_num"] == 500 - 8
    assert mock_dl.call_args.kwargs["allow_topup"] is True
