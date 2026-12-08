"""API tests for media library endpoints and fanpage yt_clip_enhance round-trip."""

import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import DefaultClause

from app.api import media_library
from app.api.deps import get_current_user, get_db
from app.database import Base
from app.main import app
from app.models.media_library import MediaLibraryItem
from app.models.social_publishing import SocialDestination
from app.models.target_fanpages import TargetFanpage
from app.schemas.yt_clip_enhance import LANGUAGES
from app.services.tts_voices import TTS_VOICES

sqlite3.register_adapter(list, json.dumps)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(SQLiteTypeCompiler, "visit_ARRAY", lambda self, type_, **kw: "TEXT", raising=False)
    monkeypatch.setattr(SQLiteTypeCompiler, "visit_JSONB", lambda self, type_, **kw: "TEXT", raising=False)
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    tables = [
        Base.metadata.tables[name]
        for name in (
            "media_library_items",
            "target_fanpages",
            "fanpage_sources",
            "fanpage_news_sources",
            "discussion_topics",
            "discussion_content_ideas",
            "pinterest_sources",
            "pinterest_content_ideas",
            "facebook_photo_sources",
            "facebook_photo_ideas",
            "yt_clip_sources",
            "social_destinations",
            "fb_share_brand_settings",
            "fb_share_lanes",
            "fb_share_group_jobs",
        )
    ]
    with patch.object(SocialDestination.__table__.c.supported_media, "server_default", DefaultClause(text("'[]'"))):
        Base.metadata.create_all(engine, tables=tables)
    with sessionmaker(bind=engine)() as session:
        session.add(TargetFanpage(id=1, name="Brand F1", accent_color="#111111"))
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def client(db, tmp_path, monkeypatch):
    monkeypatch.setattr(
        media_library,
        "get_settings",
        lambda: SimpleNamespace(
            storage_base_path=str(tmp_path),
            storage_base_url="http://localhost/media/",
        ),
    )
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: "admin"
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def test_upload_music_and_overlay_success(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(media_library, "_probe_media", lambda p: (45.2, {"audio"}))
    resp = client.post(
        "/media-library",
        data={"kind": "music", "name": "Driving Synth"},
        files={"file": ("../../evil name.mp3", b"fake-mp3-bytes", "audio/mpeg")},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "music"
    assert body["name"] == "Driving Synth"
    assert body["duration_s"] == pytest.approx(45.2)
    assert body["size_bytes"] == len(b"fake-mp3-bytes")
    assert body["url"].startswith("http://localhost/media/library/music/")
    assert body["url"].endswith(".mp3")
    assert "evil" not in body["url"]

    stored_row = db.get(MediaLibraryItem, body["id"])
    assert stored_row is not None
    assert Path(stored_row.file_path).is_file()
    assert Path(stored_row.file_path).parent == tmp_path / "library" / "music"
    assert (Path(stored_row.file_path).stat().st_mode & 0o777) == 0o644

    monkeypatch.setattr(media_library, "_probe_media", lambda p: (8.5, {"video", "audio"}))
    resp2 = client.post(
        "/media-library",
        data={"kind": "overlay", "name": "Subscribe Green Screen"},
        files={"file": ("sub.mp4", b"fake-mp4-bytes", "video/mp4")},
    )
    assert resp2.status_code == 201, resp2.text
    body2 = resp2.json()
    assert body2["kind"] == "overlay"
    assert body2["url"].startswith("http://localhost/media/library/overlay/")
    assert body2["url"].endswith(".mp4")


def test_upload_bad_extension_returns_422(client, monkeypatch):
    monkeypatch.setattr(media_library, "_probe_media", lambda p: (30.0, {"audio"}))
    resp = client.post(
        "/media-library",
        data={"kind": "music", "name": "Bad Ext"},
        files={"file": ("track.txt", b"hello", "text/plain")},
    )
    assert resp.status_code == 422

    resp_overlay = client.post(
        "/media-library",
        data={"kind": "overlay", "name": "Wrong Kind Ext"},
        files={"file": ("track.mp3", b"hello", "audio/mpeg")},
    )
    assert resp_overlay.status_code == 422


def test_upload_too_large_returns_413_and_cleans_temp_file(client, tmp_path, monkeypatch):
    monkeypatch.setitem(media_library._KIND_RULES["music"], "max_bytes", 100)
    try:
        resp = client.post(
            "/media-library",
            data={"kind": "music", "name": "Too Big"},
            files={"file": ("big.mp3", b"x" * 101, "audio/mpeg")},
        )
    finally:
        monkeypatch.undo()
    assert resp.status_code == 413
    music_dir = tmp_path / "library" / "music"
    assert list(music_dir.glob("*")) == []


def test_upload_overlay_without_video_stream_returns_422(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media_library, "_probe_media", lambda p: (5.0, {"audio"}))
    resp = client.post(
        "/media-library",
        data={"kind": "overlay", "name": "Audio Only"},
        files={"file": ("audio.mp4", b"fake-mp4", "video/mp4")},
    )
    assert resp.status_code == 422
    assert list((tmp_path / "library" / "overlay").glob("*")) == []


def test_upload_duration_out_of_range_and_probe_failure_return_422(client, monkeypatch):
    monkeypatch.setattr(media_library, "_probe_media", lambda p: (3.0, {"audio"}))
    short_music = client.post(
        "/media-library",
        data={"kind": "music", "name": "Too Short"},
        files={"file": ("short.mp3", b"abc", "audio/mpeg")},
    )
    assert short_music.status_code == 422

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="invalid data")

    monkeypatch.setattr(media_library.subprocess, "run", fake_run)
    bad_probe = client.post(
        "/media-library",
        data={"kind": "music", "name": "Corrupt"},
        files={"file": ("bad.mp3", b"abc", "audio/mpeg")},
    )
    assert bad_probe.status_code == 422


def test_list_filter_by_kind_newest_first(client, monkeypatch):
    monkeypatch.setattr(media_library, "_probe_media", lambda p: (20.0, {"audio"}))
    m1 = client.post(
        "/media-library",
        data={"kind": "music", "name": "First Track"},
        files={"file": ("1.mp3", b"111", "audio/mpeg")},
    ).json()
    m2 = client.post(
        "/media-library",
        data={"kind": "music", "name": "Second Track"},
        files={"file": ("2.mp3", b"222", "audio/mpeg")},
    ).json()

    monkeypatch.setattr(media_library, "_probe_media", lambda p: (4.0, {"video"}))
    o1 = client.post(
        "/media-library",
        data={"kind": "overlay", "name": "Overlay One"},
        files={"file": ("o1.mp4", b"333", "video/mp4")},
    ).json()

    all_items = client.get("/media-library")
    assert all_items.status_code == 200
    assert [x["id"] for x in all_items.json()] == [o1["id"], m2["id"], m1["id"]]

    music_items = client.get("/media-library?kind=music")
    assert music_items.status_code == 200
    assert [x["id"] for x in music_items.json()] == [m2["id"], m1["id"]]

    overlay_items = client.get("/media-library?kind=overlay")
    assert overlay_items.status_code == 200
    assert [x["id"] for x in overlay_items.json()] == [o1["id"]]

    assert client.get("/media-library?kind=invalid").status_code == 422


def test_delete_removes_row_and_file(client, db, monkeypatch):
    monkeypatch.setattr(media_library, "_probe_media", lambda p: (20.0, {"audio"}))
    created = client.post(
        "/media-library",
        data={"kind": "music", "name": "Disposable"},
        files={"file": ("bye.wav", b"wav-bytes", "audio/wav")},
    ).json()
    row = db.get(MediaLibraryItem, created["id"])
    file_path = Path(row.file_path)
    assert file_path.is_file()

    del_resp = client.delete(f"/media-library/{created['id']}")
    assert del_resp.status_code == 204
    assert not file_path.exists()
    assert db.get(MediaLibraryItem, created["id"]) is None

    assert client.delete(f"/media-library/{created['id']}").status_code == 404


def test_delete_outside_library_keeps_file_and_deletes_row(client, db, tmp_path):
    outside = tmp_path / "outside_secret.mp3"
    outside.write_bytes(b"keep-me")
    outside_item = MediaLibraryItem(
        kind="music",
        name="Outside",
        file_path=str(outside),
        url="http://localhost/media/outside_secret.mp3",
        duration_s=20.0,
        size_bytes=7,
    )
    lib_dir = tmp_path / "library" / "music"
    lib_dir.mkdir(parents=True, exist_ok=True)
    symlink_path = lib_dir / "link.mp3"
    symlink_path.symlink_to(outside)
    symlink_item = MediaLibraryItem(
        kind="music",
        name="Symlink",
        file_path=str(symlink_path),
        url="http://localhost/media/library/music/link.mp3",
        duration_s=20.0,
        size_bytes=7,
    )
    db.add_all([outside_item, symlink_item])
    db.commit()

    resp1 = client.delete(f"/media-library/{outside_item.id}")
    assert resp1.status_code == 204
    assert outside.exists()
    assert db.get(MediaLibraryItem, outside_item.id) is None

    resp2 = client.delete(f"/media-library/{symlink_item.id}")
    assert resp2.status_code == 204
    assert symlink_path.is_symlink()
    assert outside.exists()
    assert db.get(MediaLibraryItem, symlink_item.id) is None


def test_enhance_options_contains_languages_and_voices(client):
    resp = client.get("/media-library/enhance-options")
    assert resp.status_code == 200
    data = resp.json()
    assert data["languages"] == list(LANGUAGES)
    assert len(data["languages"]) == 15
    assert [v["name"] for v in data["voices"]] == list(TTS_VOICES.keys())
    assert all({"name", "gender", "label"} <= set(v.keys()) for v in data["voices"])
    assert data["original_audio"] == ["mute", "low"]
    assert data["music_modes"] == ["off", "random", "track"]
    assert data["glitch_modes"] == ["off", "cuts", "intro"]
    assert data["overlay_positions"] == ["full", "top", "bottom"]
    assert data["overlay_timings"] == ["start", "end", "loop"]


def test_fanpage_put_then_get_round_trips_yt_clip_enhance(client, db):
    initial = client.get("/fanpages/1")
    assert initial.status_code == 200
    assert initial.json()["yt_clip_enhance"] is None

    payload = {
        "yt_clip_enhance": {
            "voiceover": {
                "enabled": True,
                "language": "Indonesian",
                "voice": "Iapetus",
                "original_audio": "low",
            },
            "music": {"mode": "track", "asset_id": 5, "volume": 18},
            "glitch": "cuts",
            "overlay": {"asset_id": 12, "position": "top", "timing": "loop"},
        }
    }
    put_resp = client.put("/fanpages/1", json=payload)
    assert put_resp.status_code == 200, put_resp.text
    assert put_resp.json()["yt_clip_enhance"] == payload["yt_clip_enhance"]

    db.expire_all()
    fp = db.get(TargetFanpage, 1)
    assert isinstance(fp.yt_clip_enhance, dict)
    assert fp.yt_clip_enhance == payload["yt_clip_enhance"]

    get_resp = client.get("/fanpages/1")
    assert get_resp.status_code == 200
    assert get_resp.json()["yt_clip_enhance"] == payload["yt_clip_enhance"]

    clear_resp = client.put("/fanpages/1", json={"yt_clip_enhance": None})
    assert clear_resp.status_code == 200
    assert clear_resp.json()["yt_clip_enhance"] is None
