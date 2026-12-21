"""Tests for Getty bot-check detection, Redis pause/block state, and /gallery/source-status."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import bcrypt as _bcrypt
import pytest
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.config import get_settings
from app.main import app
from app.models.gallery import GalleryImage, GalleryKeyword
from app.models.users import User
from app.services.image_downloader import (
    DownloadedImage,
    GETTY_BLOCK_KEY,
    GETTY_BLOCK_PAUSE_SECONDS,
    GETTY_PAUSE_KEY,
    SourceBlocked,
    _9router_fetch,
    _is_bot_check_page,
    download_images,
    getty_block,
    getty_paused,
)

sqlite3.register_adapter(list, json.dumps)
sqlite3.register_adapter(dict, json.dumps)
SQLiteTypeCompiler.visit_ARRAY = lambda self, type_, **kw: "TEXT"
SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    def get(self, key: str):
        return self.data.get(key)

    def set(self, key: str, value: str, ex: int | None = None):
        self.data[key] = value
        self.ttls[key] = ex
        return True

    def delete(self, *keys: str):
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                self.ttls.pop(key, None)
                removed += 1
        return removed

    def exists(self, key: str) -> int:
        return 1 if key in self.data else 0


class BrokenRedis:
    def get(self, key: str):
        raise ConnectionError("redis down")

    def set(self, key: str, value: str, ex: int | None = None):
        raise ConnectionError("redis down")

    def delete(self, *keys: str):
        raise ConnectionError("redis down")

    def exists(self, key: str):
        raise ConnectionError("redis down")


def _fake_router_response(text: str) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"content": {"text": text}}
    return resp


def _router_cfg():
    return SimpleNamespace(base_url="http://router.local/v1", api_key="test-key")


# ---------------------------------------------------------------------------
# 1. Getty bot-check detection and Redis pause/block lifecycle
# ---------------------------------------------------------------------------

def test_getty_bot_check_sets_keys_logs_error_and_pauses_subsequent_calls():
    fake = FakeRedis()
    wall = "Title: Just a moment...\n\nPerforming security verification"
    getty_url = "https://www.gettyimages.com/search/2/image?phrase=charles+leclerc&page=1"

    with patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.nine_router.get_nine_router_config", return_value=_router_cfg()), \
         patch("app.services.image_downloader.httpx.post", return_value=_fake_router_response(wall)) as mock_post, \
         patch("app.services.image_downloader._log_fetch_event") as mock_log:
        with pytest.raises(SourceBlocked):
            _9router_fetch(getty_url, context="gallery", keyword="charles leclerc")

        assert mock_post.call_count == 1
        assert mock_log.call_count == 1
        assert mock_log.call_args[0][4] is not None
        assert "bot check page" in mock_log.call_args[0][4]

        assert GETTY_BLOCK_KEY in fake.data
        assert fake.data[GETTY_PAUSE_KEY] == "1"
        assert fake.ttls[GETTY_PAUSE_KEY] == GETTY_BLOCK_PAUSE_SECONDS
        assert fake.ttls[GETTY_BLOCK_KEY] == 14 * 24 * 3600
        assert getty_paused() is True
        block = getty_block()
        assert block is not None and "since" in block and "last_seen" in block

        # Second call while paused: no HTTP call and no fetch event logged
        mock_post.reset_mock()
        mock_log.reset_mock()
        with pytest.raises(SourceBlocked):
            _9router_fetch(getty_url, context="gallery", keyword="charles leclerc")
        mock_post.assert_not_called()
        mock_log.assert_not_called()


def test_getty_since_is_kept_on_second_detection_and_cleared_on_normal_page():
    fake = FakeRedis()
    first_since = "2026-11-14T08:00:00+00:00"
    fake.set(
        GETTY_BLOCK_KEY,
        json.dumps({"since": first_since, "last_seen": first_since}),
        ex=14 * 24 * 3600,
    )
    getty_url = "https://www.gettyimages.com/search/2/image?phrase=lando+norris"
    wall = "Title: Just a moment...\nPlease wait"

    with patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.nine_router.get_nine_router_config", return_value=_router_cfg()), \
         patch("app.services.image_downloader._log_fetch_event"):
        with patch("app.services.image_downloader.httpx.post", return_value=_fake_router_response(wall)):
            with pytest.raises(SourceBlocked):
                _9router_fetch(getty_url, context="gallery", keyword="lando norris")

        updated = getty_block()
        assert updated is not None
        assert updated["since"] == first_since
        assert updated["last_seen"] != first_since

        # Pause expires, next probe returns a normal Getty page -> clears both keys
        fake.delete(GETTY_PAUSE_KEY)
        normal_md = "![Lando](https://media.gettyimages.com/id/123/photo/lando.jpg)"
        with patch("app.services.image_downloader.httpx.post", return_value=_fake_router_response(normal_md)):
            text = _9router_fetch(getty_url, context="gallery", keyword="lando norris")

        assert text == normal_md
        assert GETTY_BLOCK_KEY not in fake.data
        assert GETTY_PAUSE_KEY not in fake.data
        assert getty_block() is None
        assert getty_paused() is False


def test_non_getty_host_with_bot_check_text_returns_unchanged_and_sets_no_pause_keys():
    fake = FakeRedis()
    wall = "Title: Just a moment...\nPerforming security verification"
    flickr_url = "https://www.flickr.com/search/?text=test"

    with patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.nine_router.get_nine_router_config", return_value=_router_cfg()), \
         patch("app.services.image_downloader.httpx.post", return_value=_fake_router_response(wall)), \
         patch("app.services.image_downloader._log_fetch_event") as mock_log:
        text = _9router_fetch(flickr_url, context="gallery", keyword="test")

    assert text == wall
    assert fake.data == {}
    assert mock_log.call_args[0][4] is None


def test_redis_down_behaves_as_not_blocked():
    getty_url = "https://www.gettyimages.com/search/2/image?phrase=test"
    normal_md = "![Photo](https://media.gettyimages.com/id/1/photo/a.jpg)"
    wall = "Performing security verification"

    with patch("app.services.image_downloader._redis", return_value=BrokenRedis()), \
         patch("app.services.nine_router.get_nine_router_config", return_value=_router_cfg()), \
         patch("app.services.image_downloader._log_fetch_event"):
        assert getty_paused() is False
        assert getty_block() is None

        with patch("app.services.image_downloader.httpx.post", return_value=_fake_router_response(normal_md)):
            assert _9router_fetch(getty_url, context="gallery") == normal_md

        with patch("app.services.image_downloader.httpx.post", return_value=_fake_router_response(wall)):
            with pytest.raises(SourceBlocked):
                _9router_fetch(getty_url, context="gallery")


def test_long_normal_page_mentioning_just_a_moment_is_not_blocked():
    long_text = "Title: Just a moment\n" + ("article content " * 250)
    assert len(long_text) >= 3000
    assert _is_bot_check_page(long_text) is False

    getty_url = "https://www.gettyimages.com/search/2/image?phrase=test"
    with patch("app.services.image_downloader._redis", return_value=FakeRedis()), \
         patch("app.services.nine_router.get_nine_router_config", return_value=_router_cfg()), \
         patch("app.services.image_downloader.httpx.post", return_value=_fake_router_response(long_text)), \
         patch("app.services.image_downloader._log_fetch_event"):
        assert _9router_fetch(getty_url, context="gallery") == long_text


# ---------------------------------------------------------------------------
# 2. download_images gives Flickr full max_num while Getty is paused
# ---------------------------------------------------------------------------

def _fake_downloaded(engine: str, n: int) -> list[DownloadedImage]:
    return [
        DownloadedImage(
            source_url=f"https://example.com/{engine}/{i}",
            local_path=f"/tmp/{engine}_{i}.jpg",
            filename=f"{engine}_{i}.jpg",
            width=800,
            height=600,
            engine=engine,
        )
        for i in range(n)
    ]


@pytest.mark.parametrize("paused,expected_flickr_max", [(True, 6), (False, 3)])
def test_download_images_flickr_budget_depends_on_getty_pause(tmp_path, paused, expected_flickr_max):
    flickr_urls = [f"https://live.staticflickr.com/65535/{i}_abc_b.jpg" for i in range(10)]
    store_calls: list[tuple[str, int]] = []

    def fake_store(urls, dest_dir, max_num, min_size, skip_urls, engine, **kwargs):
        store_calls.append((engine, max_num))
        return _fake_downloaded(engine, min(max_num, len(urls)))

    with patch("app.services.image_downloader.getty_paused", return_value=paused), \
         patch("app.services.image_downloader._collect_urls_flickr", return_value=(flickr_urls, {})) as mock_flickr, \
         patch("app.services.image_downloader._collect_urls_9router", return_value=([], {})), \
         patch("app.services.image_downloader._fetch_and_store", side_effect=fake_store):
        results = download_images("test", tmp_path, max_num=6)

    assert mock_flickr.call_args[0][1] == expected_flickr_max * 2
    assert store_calls[0] == ("flickr", expected_flickr_max)
    assert len(results) == expected_flickr_max


# ---------------------------------------------------------------------------
# 3. GET /gallery/source-status
# ---------------------------------------------------------------------------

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

    for model in (User, GalleryKeyword, GalleryImage):
        model.__table__.create(engine)

    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


@pytest.fixture
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _create_user(db_session, username: str, role: str) -> User:
    password_hash = _bcrypt.hashpw(b"valid-pass-123", _bcrypt.gensalt()).decode("utf-8")
    user = User(username=username, password_hash=password_hash, role=role, is_active=True)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _auth_headers(username: str) -> dict[str, str]:
    settings = get_settings()
    token = jwt.encode(
        {"sub": username, "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())},
        settings.secret_key,
        algorithm=settings.jwt_algorithm,
    )
    return {"Authorization": f"Bearer {token}"}


def test_gallery_source_status_endpoint(client, db_session, tmp_path):
    admin = _create_user(db_session, "status_admin", "admin")
    editor = _create_user(db_session, "status_editor", "gallery_editor")
    admin_headers = _auth_headers(admin.username)
    editor_headers = _auth_headers(editor.username)

    assert client.get("/gallery/source-status", headers=editor_headers).status_code == 403

    with patch("app.services.image_downloader.getty_block", return_value=None):
        resp = client.get("/gallery/source-status", headers=admin_headers)
    assert resp.status_code == 200
    assert resp.json() == {
        "getty_blocked": False,
        "getty_blocked_since": None,
        "last_getty_photo_at": None,
    }

    getty_dt = datetime(2026, 11, 13, 15, 30, 0)
    flickr_dt = datetime(2026, 11, 15, 9, 0, 0)
    db_session.add_all([
        GalleryImage(
            keyword="charles leclerc",
            extra_keywords=[],
            source_image_url="https://media.gettyimages.com/id/1/photo/a.jpg",
            local_path=str(tmp_path / "g.jpg"),
            public_url="http://localhost/media/gallery/g.jpg",
            width=800,
            height=600,
            source_engine="9router",
            downloaded_at=getty_dt,
        ),
        GalleryImage(
            keyword="charles leclerc",
            extra_keywords=[],
            source_image_url="https://live.staticflickr.com/65535/1_a_b.jpg",
            local_path=str(tmp_path / "f.jpg"),
            public_url="http://localhost/media/gallery/f.jpg",
            width=800,
            height=600,
            source_engine="flickr",
            downloaded_at=flickr_dt,
        ),
    ])
    db_session.commit()

    since_iso = "2026-11-14T10:00:00+00:00"
    with patch(
        "app.services.image_downloader.getty_block",
        return_value={"since": since_iso, "last_seen": since_iso},
    ):
        resp = client.get("/gallery/source-status", headers=admin_headers)

    assert resp.status_code == 200
    assert resp.json() == {
        "getty_blocked": True,
        "getty_blocked_since": since_iso,
        "last_getty_photo_at": getty_dt.replace(tzinfo=timezone.utc).isoformat(),
    }


def test_web_fetch_payment_required_cools_down_only_the_affected_provider():
    import httpx
    from app.services.image_downloader import WebFetchBalanceUnavailable, WEB_FETCH_BALANCE_PAUSE_SECONDS

    fake = FakeRedis()
    request = httpx.Request("POST", "http://router.local/v1/web/fetch")
    payment_required = httpx.Response(402, request=request)
    url = "https://example.com/photos"
    with patch("app.services.image_downloader._redis", return_value=fake), \
         patch("app.services.nine_router.get_nine_router_config", return_value=_router_cfg()), \
         patch("app.services.image_downloader.httpx.post", side_effect=[payment_required, _fake_router_response("other"), _fake_router_response("recovered")]) as post, \
         patch("app.services.image_downloader._log_fetch_event") as fetch_log:
        with pytest.raises(WebFetchBalanceUnavailable, match="402"):
            _9router_fetch(url, provider="jina-reader")
        assert len(fake.data) == 1
        key = next(iter(fake.data))
        assert fake.ttls[key] == WEB_FETCH_BALANCE_PAUSE_SECONDS
        with pytest.raises(WebFetchBalanceUnavailable, match="402"):
            _9router_fetch(url, provider="jina-reader")
        assert post.call_count == fetch_log.call_count == 1
        assert _9router_fetch(url, provider="tinyfish") == "other"
        fake.delete(key)  # Redis expires the cooldown automatically in production.
        assert _9router_fetch(url, provider="jina-reader") == "recovered"
        assert post.call_count == fetch_log.call_count == 3
