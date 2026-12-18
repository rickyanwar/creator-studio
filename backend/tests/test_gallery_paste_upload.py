"""Tests for reviewer paste-upload, dedup pixel hashing, and upload hardening."""

import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt as _bcrypt
import pytest
from fastapi.testclient import TestClient
from jose import jwt
from PIL import Image, PngImagePlugin
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import gallery as gallery_api
from app.api.deps import get_db
from app.config import get_settings
from app.main import app
from app.models.api_tokens import ApiToken
from app.models.auth_events import AuthEvent
from app.models.gallery import GalleryImage, GalleryKeyword
from app.models.users import User
from app.services import image_downloader
from app.services.muse_labeler import merge_label_attributes

sqlite3.register_adapter(list, json.dumps)
sqlite3.register_adapter(dict, json.dumps)
SQLiteTypeCompiler.visit_ARRAY = lambda self, type_, **kw: "TEXT"
SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"


def _make_token(username: str) -> str:
    settings = get_settings()
    payload = {
        "sub": username,
        "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def _auth_headers(username: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_token(username)}"}


def _create_user(db_session, *, username: str, role: str = "gallery_editor", is_active: bool = True) -> User:
    password_hash = _bcrypt.hashpw(b"valid-pass-123", _bcrypt.gensalt()).decode("utf-8")
    user = User(username=username, password_hash=password_hash, role=role, is_active=is_active)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _png_bytes(
    width: int = 600,
    height: int = 600,
    *,
    mode: str = "RGB",
    color: tuple[int, ...] = (30, 90, 180),
    compress_level: int = 6,
    png_text: str | None = None,
) -> bytes:
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    pnginfo = None
    if png_text:
        pnginfo = PngImagePlugin.PngInfo()
        pnginfo.add_text("Comment", png_text)
    img.save(buf, format="PNG", compress_level=compress_level, pnginfo=pnginfo)
    return buf.getvalue()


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

    for model in (User, ApiToken, AuthEvent, GalleryKeyword, GalleryImage):
        model.__table__.create(engine)

    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


@pytest.fixture
def client(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(gallery_api.settings, "storage_base_path", str(tmp_path))
    monkeypatch.setattr(gallery_api.settings, "storage_base_url", "http://localhost/media")
    monkeypatch.setattr("app.tasks.gallery_labels.label_gallery_image.delay", lambda *a, **kw: None)
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def test_editor_can_upload_and_inactive_user_cannot(client, db_session, tmp_path, monkeypatch):
    editor = _create_user(db_session, username="curator_alice", role="gallery_editor")
    inactive = _create_user(db_session, username="inactive_ed", role="gallery_editor", is_active=False)

    queued = []
    monkeypatch.setattr(
        "app.tasks.gallery_labels.label_gallery_image.delay",
        lambda image_id, force=False: queued.append((image_id, force)),
    )

    payload = _png_bytes(600, 600, color=(10, 20, 30))
    resp = client.post(
        "/gallery/images/upload",
        headers=_auth_headers(editor.username),
        data={"keyword": "  Max   Verstappen  "},
        files={"file": ("paste.png", payload, "image/png")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["keyword"] == "max verstappen"
    assert body["source_engine"] == "manual"
    assert body["source_image_url"].startswith("manual:sha256:")
    assert body["attributes"]["uploaded_by"] == "curator_alice"
    assert queued == [(body["id"], True)]

    row = db_session.query(GalleryImage).filter_by(id=body["id"]).one()
    assert Path(row.local_path).is_file()

    denied = client.post(
        "/gallery/images/upload",
        headers=_auth_headers(inactive.username),
        data={"keyword": "max verstappen"},
        files={"file": ("paste.png", payload, "image/png")},
    )
    assert denied.status_code == 401


def test_upload_rejects_oversize_and_small_image(client, db_session):
    editor = _create_user(db_session, username="curator_size", role="gallery_editor")
    headers = _auth_headers(editor.username)

    oversized = b"x" * (gallery_api.MAX_UPLOAD_BYTES + 1)
    resp_413 = client.post(
        "/gallery/images/upload",
        headers=headers,
        data={"keyword": "leclerc"},
        files={"file": ("huge.png", oversized, "image/png")},
    )
    assert resp_413.status_code == 413

    small = _png_bytes(300, 168)
    resp_small = client.post(
        "/gallery/images/upload",
        headers=headers,
        data={"keyword": "leclerc"},
        files={"file": ("small.png", small, "image/png")},
    )
    assert resp_small.status_code == 400
    assert resp_small.json()["detail"] == (
        "Image is 300x168, below the minimum 500x500. Open the full-size photo first, then copy it."
    )

    for bad_keyword in ("   ", "...", "a" * 129):
        resp_kw = client.post(
            "/gallery/images/upload",
            headers=headers,
            data={"keyword": bad_keyword},
            files={"file": ("ok.png", _png_bytes(), "image/png")},
        )
        assert resp_kw.status_code == 400


def test_prepare_upload_rejects_over_the_pixel_limit_before_load(monkeypatch):
    loaded = {"called": False}

    class FakeImage:
        size = (10000, 5001)

        def load(self):
            loaded["called"] = True

    monkeypatch.setattr(image_downloader.Image, "open", lambda _buf: FakeImage())
    with pytest.raises(ValueError, match="40 megapixel"):
        image_downloader.prepare_upload_image(b"not-loaded")
    assert loaded["called"] is False


def test_duplicate_pixels_different_png_encodings_return_409_and_deleted_can_reupload(client, db_session, tmp_path):
    editor = _create_user(db_session, username="curator_dup", role="gallery_editor")
    headers = _auth_headers(editor.username)

    png_v1 = _png_bytes(550, 550, color=(45, 110, 200), compress_level=1, png_text="first-copy")
    png_v2 = _png_bytes(550, 550, color=(45, 110, 200), compress_level=9, png_text="second-copy")
    assert png_v1 != png_v2

    first = client.post(
        "/gallery/images/upload",
        headers=headers,
        data={"keyword": "lando norris"},
        files={"file": ("clip1.png", png_v1, "image/png")},
    )
    assert first.status_code == 200
    first_id = first.json()["id"]
    first_key = first.json()["source_image_url"]

    dup = client.post(
        "/gallery/images/upload",
        headers=headers,
        data={"keyword": "oscar piastri"},
        files={"file": ("clip2.png", png_v2, "image/png")},
    )
    assert dup.status_code == 409
    assert dup.json()["detail"] == "This photo is already in the gallery (lando norris)"

    # Soft-delete the first row, then re-uploading the same pixels succeeds and renames the old key.
    assert client.delete(f"/gallery/images/{first_id}", headers=headers).status_code == 200
    reupload = client.post(
        "/gallery/images/upload",
        headers=headers,
        data={"keyword": "oscar piastri"},
        files={"file": ("clip2.png", png_v2, "image/png")},
    )
    assert reupload.status_code == 200
    new_id = reupload.json()["id"]
    assert new_id != first_id
    assert reupload.json()["source_image_url"] == first_key

    old_row = db_session.query(GalleryImage).filter_by(id=first_id).one()
    assert old_row.source_image_url == f"{first_key}:replaced:{first_id}"


def test_keyword_path_traversal_stays_inside_gallery_dir(client, db_session, tmp_path):
    editor = _create_user(db_session, username="curator_path", role="gallery_editor")
    resp = client.post(
        "/gallery/images/upload",
        headers=_auth_headers(editor.username),
        data={"keyword": "../../etc"},
        files={"file": ("safe.png", _png_bytes(520, 520, color=(77, 88, 99)), "image/png")},
    )
    assert resp.status_code == 200
    row = db_session.query(GalleryImage).filter_by(id=resp.json()["id"]).one()
    gallery_root = (tmp_path / "gallery").resolve()
    saved_path = Path(row.local_path).resolve()
    assert saved_path.is_file()
    assert gallery_root in saved_path.parents


def test_transparent_png_gets_white_background(client, db_session):
    editor = _create_user(db_session, username="curator_alpha", role="gallery_editor")
    img = Image.new("RGBA", (520, 520), (0, 0, 0, 0))
    for x in range(200, 320):
        for y in range(200, 320):
            img.putpixel((x, y), (200, 20, 20, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    resp = client.post(
        "/gallery/images/upload",
        headers=_auth_headers(editor.username),
        data={"keyword": "alpha test"},
        files={"file": ("alpha.png", buf.getvalue(), "image/png")},
    )
    assert resp.status_code == 200
    row = db_session.query(GalleryImage).filter_by(id=resp.json()["id"]).one()
    with Image.open(row.local_path) as saved:
        assert saved.mode == "RGB"
        corner = saved.getpixel((5, 5))
        center = saved.getpixel((260, 260))
        assert corner[0] >= 250 and corner[1] >= 250 and corner[2] >= 250
        assert center[0] > 170 and center[1] < 50


def test_uploaded_by_preserved_across_label_merge(client, db_session):
    editor = _create_user(db_session, username="curator_keep", role="gallery_editor")
    resp = client.post(
        "/gallery/images/upload",
        headers=_auth_headers(editor.username),
        data={"keyword": "lewis hamilton", "note": "pit walk"},
        files={"file": ("ham.png", _png_bytes(520, 520, color=(15, 35, 55)), "image/png")},
    )
    assert resp.status_code == 200
    row = db_session.query(GalleryImage).filter_by(id=resp.json()["id"]).one()
    assert row.attributes["uploaded_by"] == "curator_keep"

    merged = merge_label_attributes(
        row.attributes,
        {
            "shot_type": "portrait",
            "caption": "Lewis Hamilton in pitlane",
            "uploaded_by": "someone_else",
        },
    )
    assert merged["uploaded_by"] == "curator_keep"
    assert merged["shot_type"] == "portrait"


def test_integrity_error_removes_written_file_and_returns_409(client, db_session, tmp_path, monkeypatch):
    editor = _create_user(db_session, username="curator_race", role="gallery_editor")
    original_commit = db_session.commit

    def _boom_commit():
        raise IntegrityError("INSERT", {}, Exception("unique violation"))

    monkeypatch.setattr(db_session, "commit", _boom_commit)
    try:
        resp = client.post(
            "/gallery/images/upload",
            headers=_auth_headers(editor.username),
            data={"keyword": "carlos sainz"},
            files={"file": ("race.png", _png_bytes(520, 520, color=(12, 34, 56)), "image/png")},
        )
    finally:
        monkeypatch.setattr(db_session, "commit", original_commit)

    assert resp.status_code == 409
    gallery_dir = tmp_path / "gallery" / "carlos_sainz"
    assert list(gallery_dir.glob("*.jpg")) == []
