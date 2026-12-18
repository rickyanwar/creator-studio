"""Access control, user management, gallery curation, and migration tests."""

import importlib.util
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt as _bcrypt
import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db, get_gallery_user
from app.config import get_settings
from app.main import app
from app.models.api_tokens import ApiToken
from app.models.auth_events import AuthEvent
from app.models.gallery import GalleryImage, GalleryKeyword
from app.models.publish_jobs import PublishJob
from app.models.social_publishing import PublishDelivery
from app.models.users import User

sqlite3.register_adapter(list, json.dumps)
sqlite3.register_adapter(dict, json.dumps)
SQLiteTypeCompiler.visit_ARRAY = lambda self, type_, **kw: "TEXT"
SQLiteTypeCompiler.visit_JSONB = lambda self, type_, **kw: "TEXT"

EDITOR_ROUTES = {
    ("GET", "/auth/me"),
    ("GET", "/gallery/images"),
    ("GET", "/gallery/people"),
    ("GET", "/gallery/niches"),
    ("PUT", "/gallery/images/{image_id}/favorite"),
    ("POST", "/gallery/images/bulk-favorite"),
    ("POST", "/gallery/images/bulk-review"),
    ("POST", "/gallery/images/upload"),
    ("DELETE", "/gallery/images/{image_id}"),
    ("POST", "/gallery/images/bulk-delete"),
}

PUBLIC_ROUTES = {
    "/health": "Public Docker/nginx health check",
    "/auth/login": "Public credential login endpoint",
    "/media/thumb": "Public media thumbnail endpoint",
    "/openapi.json": "FastAPI OpenAPI schema",
    "/docs": "FastAPI Swagger UI",
    "/docs/oauth2-redirect": "FastAPI Swagger OAuth2 redirect",
    "/redoc": "FastAPI ReDoc UI",
}


def _hash_password(password: str) -> str:
    return _bcrypt.hashpw(password.encode("utf-8"), _bcrypt.gensalt()).decode("utf-8")


def _make_token(username: str, extra_claims: dict | None = None) -> str:
    settings = get_settings()
    payload = {
        "sub": username,
        "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def _auth_headers(username: str, extra_claims: dict | None = None) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_token(username, extra_claims=extra_claims)}"}


def _dependant_uses_call(dependant, target) -> bool:
    if dependant.call is target:
        return True
    return any(_dependant_uses_call(sub, target) for sub in dependant.dependencies)


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # SQLite wants parentheses around a function default: DEFAULT (CURRENT_TIMESTAMP), not DEFAULT now().
    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _sqlite_now(_conn, _cursor, statement, parameters, _context, _many):
        return statement.replace("DEFAULT now()", "DEFAULT CURRENT_TIMESTAMP"), parameters

    for model in (User, ApiToken, AuthEvent, GalleryKeyword, GalleryImage, PublishJob, PublishDelivery):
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


def _create_user(
    db_session,
    *,
    username: str,
    password: str = "valid-pass-123",
    role: str = "admin",
    is_active: bool = True,
) -> User:
    user = User(
        username=username,
        password_hash=_hash_password(password),
        role=role,
        is_active=is_active,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _create_image(
    db_session,
    *,
    keyword: str,
    local_path: str,
    suffix: str,
    shot_type: str | None = None,
    is_deleted: bool = False,
    deleted_at: datetime | None = None,
    deleted_by: str | None = None,
    is_favorite: bool = False,
    reviewed_at: datetime | None = None,
    reviewed_by: str | None = None,
) -> GalleryImage:
    attrs = {"shot_type": shot_type} if shot_type else None
    img = GalleryImage(
        keyword=keyword,
        extra_keywords=[],
        source_image_url=f"https://example.com/{suffix}.jpg",
        local_path=local_path,
        public_url=f"http://localhost/media/gallery/{suffix}.jpg",
        width=1080,
        height=1350,
        source_engine="manual",
        is_deleted=is_deleted,
        deleted_at=deleted_at,
        deleted_by=deleted_by,
        is_favorite=is_favorite,
        reviewed_at=reviewed_at,
        reviewed_by=reviewed_by,
        attributes=attrs,
    )
    db_session.add(img)
    db_session.commit()
    db_session.refresh(img)
    return img


def test_editor_blocked_on_all_non_editor_routes(client, db_session):
    _create_user(db_session, username="editor_walker", role="gallery_editor")
    headers = _auth_headers("editor_walker")

    discovered_editor_routes: set[tuple[str, str]] = set()
    checked_non_editor = 0

    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        methods = [m for m in (route.methods or set()) if m not in ("HEAD", "OPTIONS")]
        for method in methods:
            if _dependant_uses_call(route.dependant, get_gallery_user):
                discovered_editor_routes.add((method, route.path))
            if route.path in PUBLIC_ROUTES or (method, route.path) in EDITOR_ROUTES:
                continue

            concrete_path = re.sub(r"\{[^}]+\}", "1", route.path)
            resp = client.request(method, concrete_path, headers=headers)
            assert resp.status_code in (401, 403), (
                f"Route {method} {route.path} returned {resp.status_code} for gallery_editor"
            )
            checked_non_editor += 1

    assert discovered_editor_routes == EDITOR_ROUTES
    assert checked_non_editor > 0


def test_auth_db_checks_and_role_from_db(client, db_session):
    admin = _create_user(db_session, username="owner_admin", password="admin-password-1", role="admin")
    editor = _create_user(db_session, username="curator_one", password="editor-password-1", role="gallery_editor")
    inactive = _create_user(db_session, username="disabled_user", role="admin", is_active=False)

    login_admin = client.post("/auth/login", json={"username": admin.username, "password": "admin-password-1"})
    assert login_admin.status_code == 200
    assert login_admin.json()["role"] == "admin"

    login_editor = client.post("/auth/login", json={"username": editor.username, "password": "editor-password-1"})
    assert login_editor.status_code == 200
    assert login_editor.json()["role"] == "gallery_editor"

    # /auth/me works for both roles
    assert client.get("/auth/me", headers=_auth_headers(admin.username)).json() == {
        "username": admin.username,
        "role": "admin",
    }
    assert client.get("/auth/me", headers=_auth_headers(editor.username)).json() == {
        "username": editor.username,
        "role": "gallery_editor",
    }

    # Inactive or unknown user -> 401
    for bad_username in (inactive.username, "ghost_user"):
        for path in ("/auth/me", "/gallery/images", "/users"):
            resp = client.get(path, headers=_auth_headers(bad_username))
            assert resp.status_code == 401

    # Admin can access admin endpoints
    assert client.get("/users", headers=_auth_headers(admin.username)).status_code == 200

    # Role is read from the DB, never from JWT claims
    forged_editor_headers = _auth_headers(editor.username, extra_claims={"role": "admin"})
    assert client.get("/users", headers=forged_editor_headers).status_code == 403
    assert client.get("/auth/me", headers=forged_editor_headers).json()["role"] == "gallery_editor"

    # Demoting or disabling in DB takes effect on existing tokens immediately
    admin_headers = _auth_headers(admin.username)
    admin.role = "gallery_editor"
    db_session.commit()
    assert client.get("/users", headers=admin_headers).status_code == 403
    assert client.get("/auth/me", headers=admin_headers).json()["role"] == "gallery_editor"

    editor_headers = _auth_headers(editor.username)
    editor.is_active = False
    db_session.commit()
    assert client.get("/auth/me", headers=editor_headers).status_code == 401


def test_gallery_curator_endpoints_and_delete_restore(client, db_session, tmp_path):
    admin = _create_user(db_session, username="boss_admin", role="admin")
    editor = _create_user(db_session, username="curator_bob", role="gallery_editor")
    admin_headers = _auth_headers(admin.username)
    editor_headers = _auth_headers(editor.username)

    db_session.add_all([
        GalleryKeyword(keyword="charles leclerc", niche="F1"),
        GalleryKeyword(keyword="marc marquez", niche="MotoGP"),
    ])
    db_session.commit()

    f1 = tmp_path / "f1.jpg"
    f2 = tmp_path / "f2.jpg"
    f3 = tmp_path / "f3.jpg"
    f4 = tmp_path / "f4.jpg"
    for f in (f1, f2, f3, f4):
        f.write_bytes(b"jpg-bytes")

    img1 = _create_image(db_session, keyword="charles leclerc", local_path=str(f1), suffix="1", shot_type="face_closeup")
    img2 = _create_image(db_session, keyword="marc marquez", local_path=str(f2), suffix="2", shot_type="action")
    img3 = _create_image(db_session, keyword="charles leclerc", local_path=str(f3), suffix="3", shot_type="face_closeup")
    img_missing = _create_image(
        db_session,
        keyword="marc marquez",
        local_path=str(tmp_path / "gone.jpg"),
        suffix="missing",
        is_deleted=True,
        deleted_at=datetime(2026, 1, 1, 0, 0, 0),
        deleted_by="curator_bob",
    )

    # Niches & people
    niches_resp = client.get("/gallery/niches", headers=editor_headers)
    assert niches_resp.status_code == 200
    assert niches_resp.json() == ["F1", "MotoGP"]

    people_resp = client.get("/gallery/people", headers=editor_headers)
    assert people_resp.status_code == 200
    assert people_resp.json() == [
        {"keyword": "charles leclerc", "niche": "F1", "count": 2},
        {"keyword": "marc marquez", "niche": "MotoGP", "count": 1},
    ]
    assert client.get("/gallery/people?niche=MotoGP", headers=editor_headers).json() == [
        {"keyword": "marc marquez", "niche": "MotoGP", "count": 1},
    ]

    # Favorite toggle sets and clears all three columns; 404 on deleted image
    fav_resp = client.put(f"/gallery/images/{img1.id}/favorite", json={"is_favorite": True}, headers=editor_headers)
    assert fav_resp.status_code == 200
    assert fav_resp.json() == {"id": img1.id, "is_favorite": True}
    db_session.refresh(img1)
    assert img1.is_favorite is True
    assert img1.favorited_at is not None and img1.favorited_at.tzinfo is None
    assert img1.favorited_by == "curator_bob"

    fav_list = client.get("/gallery/images?favorite=true", headers=editor_headers).json()
    assert [item["id"] for item in fav_list["images"]] == [img1.id]
    assert fav_list["images"][0]["is_favorite"] is True

    shot_list = client.get("/gallery/images?shot_type=face_closeup", headers=editor_headers).json()
    assert {item["id"] for item in shot_list["images"]} == {img1.id, img3.id}

    unfav_resp = client.put(f"/gallery/images/{img1.id}/favorite", json={"is_favorite": False}, headers=editor_headers)
    assert unfav_resp.status_code == 200
    db_session.refresh(img1)
    assert img1.is_favorite is False
    assert img1.favorited_at is None
    assert img1.favorited_by is None

    assert client.put(
        f"/gallery/images/{img_missing.id}/favorite",
        json={"is_favorite": True},
        headers=editor_headers,
    ).status_code == 404

    # Re-favorite img1, then delete as editor: file stays on disk, is_favorite cleared, deleted_by set
    client.put(f"/gallery/images/{img1.id}/favorite", json={"is_favorite": True}, headers=editor_headers)
    del_editor = client.delete(f"/gallery/images/{img1.id}", headers=editor_headers)
    assert del_editor.status_code == 200
    db_session.refresh(img1)
    assert img1.is_deleted is True
    assert img1.deleted_by == "curator_bob"
    assert img1.is_favorite is False
    assert f1.is_file() is True

    # Editor cannot query deleted=true or restore
    assert client.get("/gallery/images?deleted=true", headers=editor_headers).status_code == 403
    assert client.post(f"/gallery/images/{img1.id}/restore", headers=editor_headers).status_code == 403

    # Admin deleted=true lists only rows with files on disk; total keeps SQL count
    deleted_list = client.get("/gallery/images?deleted=true", headers=admin_headers).json()
    assert deleted_list["total"] == 2
    assert [item["id"] for item in deleted_list["images"]] == [img1.id]
    assert deleted_list["images"][0]["deleted_by"] == "curator_bob"
    assert deleted_list["images"][0]["file_available"] is True

    # Restore works when file exists, 409 when missing
    assert client.post(f"/gallery/images/{img_missing.id}/restore", headers=admin_headers).status_code == 409
    assert client.post(f"/gallery/images/{img1.id}/restore", headers=admin_headers).status_code == 200
    db_session.refresh(img1)
    assert img1.is_deleted is False
    assert img1.deleted_at is None
    assert img1.deleted_by is None

    # Admin delete removes file from disk and sets deleted_by
    assert client.delete(f"/gallery/images/{img2.id}", headers=admin_headers).status_code == 200
    db_session.refresh(img2)
    assert img2.is_deleted is True
    assert img2.deleted_by == "boss_admin"
    assert f2.exists() is False

    # Bulk delete: editor > 100 ids -> 400; editor <= 100 keeps file; admin > 100 allowed and unlinks
    assert client.post(
        "/gallery/images/bulk-delete",
        json={"image_ids": list(range(1, 102))},
        headers=editor_headers,
    ).status_code == 400

    bulk_editor = client.post(
        "/gallery/images/bulk-delete",
        json={"image_ids": [img3.id]},
        headers=editor_headers,
    )
    assert bulk_editor.status_code == 200
    assert bulk_editor.json() == {"deleted": 1}
    db_session.refresh(img3)
    assert img3.deleted_by == "curator_bob"
    assert f3.is_file() is True

    img4 = _create_image(db_session, keyword="charles leclerc", local_path=str(f4), suffix="4")
    bulk_admin = client.post(
        "/gallery/images/bulk-delete",
        json={"image_ids": [img4.id, *range(1000, 1105)]},
        headers=admin_headers,
    )
    assert bulk_admin.status_code == 200
    assert bulk_admin.json() == {"deleted": 1}
    db_session.refresh(img4)
    assert img4.deleted_by == "boss_admin"
    assert f4.exists() is False


def test_bulk_favorite_images(client, db_session, tmp_path):
    admin = _create_user(db_session, username="fav_admin", role="admin")
    editor = _create_user(db_session, username="fav_editor", role="gallery_editor")
    admin_headers = _auth_headers(admin.username)
    editor_headers = _auth_headers(editor.username)

    img1 = _create_image(db_session, keyword="charles leclerc", local_path=str(tmp_path / "a.jpg"), suffix="a")
    img2 = _create_image(db_session, keyword="marc marquez", local_path=str(tmp_path / "b.jpg"), suffix="b")
    img_already_fav = _create_image(
        db_session,
        keyword="lando norris",
        local_path=str(tmp_path / "c.jpg"),
        suffix="c",
        is_favorite=True,
    )
    original_fav_at = datetime(2026, 5, 1, 10, 30, 0)
    img_already_fav.favorited_at = original_fav_at
    img_already_fav.favorited_by = "fav_admin"
    img_deleted = _create_image(
        db_session,
        keyword="lando norris",
        local_path=str(tmp_path / "d.jpg"),
        suffix="d",
        is_deleted=True,
        deleted_at=datetime(2026, 5, 2, 0, 0, 0),
        deleted_by="fav_editor",
    )
    db_session.commit()

    # Empty list -> 400
    assert client.post(
        "/gallery/images/bulk-favorite",
        json={"image_ids": [], "is_favorite": True},
        headers=editor_headers,
    ).status_code == 400

    # Editor > 100 -> 400
    assert client.post(
        "/gallery/images/bulk-favorite",
        json={"image_ids": list(range(1, 102)), "is_favorite": True},
        headers=editor_headers,
    ).status_code == 400

    # Admin > 500 -> 400; admin > 100 and <= 500 -> 200
    assert client.post(
        "/gallery/images/bulk-favorite",
        json={"image_ids": list(range(1, 502)), "is_favorite": True},
        headers=admin_headers,
    ).status_code == 400
    admin_ok = client.post(
        "/gallery/images/bulk-favorite",
        json={"image_ids": [img1.id, *range(1000, 1105)], "is_favorite": True},
        headers=admin_headers,
    )
    assert admin_ok.status_code == 200
    assert admin_ok.json() == {"updated": 1, "ids": [img1.id]}

    # Reset img1 so editor marks img1, img2, img_already_fav, and deleted row
    img1.is_favorite = False
    img1.favorited_at = None
    img1.favorited_by = None
    db_session.commit()

    mark_resp = client.post(
        "/gallery/images/bulk-favorite",
        json={"image_ids": [img1.id, img2.id, img_already_fav.id, img_deleted.id], "is_favorite": True},
        headers=editor_headers,
    )
    assert mark_resp.status_code == 200
    mark_data = mark_resp.json()
    assert mark_data["updated"] == 3
    assert set(mark_data["ids"]) == {img1.id, img2.id, img_already_fav.id}

    db_session.refresh(img1)
    db_session.refresh(img2)
    db_session.refresh(img_already_fav)
    db_session.refresh(img_deleted)
    assert img1.is_favorite is True and img1.favorited_by == "fav_editor" and img1.favorited_at is not None
    assert img2.is_favorite is True and img2.favorited_by == "fav_editor" and img2.favorited_at is not None
    assert img_already_fav.is_favorite is True
    assert img_already_fav.favorited_at == original_fav_at
    assert img_already_fav.favorited_by == "fav_admin"
    assert img_deleted.is_favorite is False

    # Editor unmarks several; deleted rows skipped
    unmark_resp = client.post(
        "/gallery/images/bulk-favorite",
        json={"image_ids": [img1.id, img_already_fav.id, img_deleted.id], "is_favorite": False},
        headers=editor_headers,
    )
    assert unmark_resp.status_code == 200
    unmark_data = unmark_resp.json()
    assert unmark_data["updated"] == 2
    assert set(unmark_data["ids"]) == {img1.id, img_already_fav.id}

    db_session.refresh(img1)
    db_session.refresh(img_already_fav)
    assert img1.is_favorite is False and img1.favorited_at is None and img1.favorited_by is None
    assert img_already_fav.is_favorite is False and img_already_fav.favorited_at is None and img_already_fav.favorited_by is None
    # Removing favorite leaves reviewed state intact (the admin's earlier favorite checked img1 first)
    assert img1.reviewed_at is not None and img1.reviewed_by == "fav_admin"


def test_bulk_review_favorite_upload_and_list_filter(client, db_session, tmp_path, monkeypatch):
    import io
    from PIL import Image
    from app.api import gallery as gallery_api

    admin = _create_user(db_session, username="rev_admin", role="admin")
    editor = _create_user(db_session, username="rev_editor", role="gallery_editor")
    admin_headers = _auth_headers(admin.username)
    editor_headers = _auth_headers(editor.username)

    original_rev_at = datetime(2026, 6, 1, 9, 0, 0)
    img1 = _create_image(db_session, keyword="charles leclerc", local_path=str(tmp_path / "r1.jpg"), suffix="r1")
    img2 = _create_image(db_session, keyword="marc marquez", local_path=str(tmp_path / "r2.jpg"), suffix="r2")
    img_checked = _create_image(
        db_session,
        keyword="lando norris",
        local_path=str(tmp_path / "r3.jpg"),
        suffix="r3",
        reviewed_at=original_rev_at,
        reviewed_by="rev_admin",
    )
    img_deleted = _create_image(
        db_session,
        keyword="lando norris",
        local_path=str(tmp_path / "r4.jpg"),
        suffix="r4",
        is_deleted=True,
        deleted_at=datetime(2026, 6, 2, 0, 0, 0),
        deleted_by="rev_editor",
    )

    # Validation limits
    assert client.post("/gallery/images/bulk-review", json={"image_ids": [], "is_reviewed": True}, headers=editor_headers).status_code == 400
    assert client.post("/gallery/images/bulk-review", json={"image_ids": list(range(1, 102)), "is_reviewed": True}, headers=editor_headers).status_code == 400
    assert client.post("/gallery/images/bulk-review", json={"image_ids": list(range(1, 502)), "is_reviewed": True}, headers=admin_headers).status_code == 400

    admin_ok = client.post(
        "/gallery/images/bulk-review",
        json={"image_ids": [img1.id, *range(1000, 1105)], "is_reviewed": True},
        headers=admin_headers,
    )
    assert admin_ok.status_code == 200
    assert admin_ok.json() == {"updated": 1, "ids": [img1.id]}

    # Reset img1 then test editor bulk-review keeping existing reviewed_at/reviewed_by and skipping deleted rows
    img1.reviewed_at = None
    img1.reviewed_by = None
    db_session.commit()

    mark_resp = client.post(
        "/gallery/images/bulk-review",
        json={"image_ids": [img1.id, img_checked.id, img_deleted.id], "is_reviewed": True},
        headers=editor_headers,
    )
    assert mark_resp.status_code == 200
    assert mark_resp.json()["updated"] == 2
    assert set(mark_resp.json()["ids"]) == {img1.id, img_checked.id}

    db_session.refresh(img1)
    db_session.refresh(img_checked)
    db_session.refresh(img_deleted)
    assert img1.reviewed_at is not None and img1.reviewed_by == "rev_editor"
    assert img_checked.reviewed_at == original_rev_at and img_checked.reviewed_by == "rev_admin"
    assert img_deleted.reviewed_at is None

    # List filter reviewed=true / reviewed=false & serializer is_reviewed
    rev_true = client.get("/gallery/images?reviewed=true", headers=editor_headers).json()
    assert {item["id"] for item in rev_true["images"]} == {img1.id, img_checked.id}
    assert all(item["is_reviewed"] is True for item in rev_true["images"])

    rev_false = client.get("/gallery/images?reviewed=false", headers=editor_headers).json()
    assert [item["id"] for item in rev_false["images"]] == [img2.id]
    assert rev_false["images"][0]["is_reviewed"] is False

    # Unmark check
    unmark = client.post(
        "/gallery/images/bulk-review",
        json={"image_ids": [img1.id, img_deleted.id], "is_reviewed": False},
        headers=editor_headers,
    )
    assert unmark.status_code == 200
    assert unmark.json() == {"updated": 1, "ids": [img1.id]}
    db_session.refresh(img1)
    assert img1.reviewed_at is None and img1.reviewed_by is None

    # Single favorite marks checked (and unfavorite keeps check)
    assert client.put(f"/gallery/images/{img2.id}/favorite", json={"is_favorite": True}, headers=editor_headers).status_code == 200
    db_session.refresh(img2)
    assert img2.is_favorite is True and img2.reviewed_at is not None and img2.reviewed_by == "rev_editor"
    assert client.put(f"/gallery/images/{img2.id}/favorite", json={"is_favorite": False}, headers=editor_headers).status_code == 200
    db_session.refresh(img2)
    assert img2.is_favorite is False and img2.reviewed_at is not None

    # Upload stores the photo as checked by the uploader
    monkeypatch.setattr(gallery_api.settings, "storage_base_path", str(tmp_path))
    monkeypatch.setattr("app.tasks.gallery_labels.label_gallery_image.delay", lambda *a, **kw: None)
    buf = io.BytesIO()
    Image.new("RGB", (520, 520), color=(20, 40, 60)).save(buf, format="JPEG")
    buf.seek(0)
    upload_resp = client.post(
        "/gallery/images/upload",
        data={"keyword": "oscar piastri"},
        files={"file": ("photo.jpg", buf, "image/jpeg")},
        headers=editor_headers,
    )
    assert upload_resp.status_code == 200
    upload_data = upload_resp.json()
    assert upload_data["is_reviewed"] is True
    uploaded_row = db_session.query(GalleryImage).filter_by(id=upload_data["id"]).one()
    assert uploaded_row.reviewed_at is not None
    assert uploaded_row.reviewed_by == "rev_editor"


def test_user_management_endpoints(client, db_session):
    admin = _create_user(db_session, username="main_admin", role="admin")
    editor = _create_user(db_session, username="existing_editor", role="gallery_editor")
    admin_headers = _auth_headers(admin.username)
    editor_headers = _auth_headers(editor.username)

    # Editor blocked from /users
    assert client.get("/users", headers=editor_headers).status_code == 403
    assert client.post("/users", json={"username": "new_ed", "password": "valid-pass-123"}, headers=editor_headers).status_code == 403
    assert client.patch(f"/users/{editor.id}", json={"is_active": False}, headers=editor_headers).status_code == 403

    # Create valid editor
    created = client.post(
        "/users",
        json={"username": "new.editor_1", "password": "valid-password-1"},
        headers=admin_headers,
    )
    assert created.status_code == 200
    created_data = created.json()
    assert created_data["username"] == "new.editor_1"
    assert created_data["role"] == "gallery_editor"
    assert created_data["is_active"] is True
    assert "password" not in created_data
    assert "password_hash" not in created_data

    # Duplicate username (both editor and admin) -> 409
    assert client.post(
        "/users",
        json={"username": "new.editor_1", "password": "valid-password-1"},
        headers=admin_headers,
    ).status_code == 409
    assert client.post(
        "/users",
        json={"username": admin.username, "password": "valid-password-1"},
        headers=admin_headers,
    ).status_code == 409

    # Invalid usernames & passwords -> 422
    for bad_username in ("ab", "bad user", "user@example.com", "a" * 65):
        assert client.post(
            "/users",
            json={"username": bad_username, "password": "valid-password-1"},
            headers=admin_headers,
        ).status_code == 422

    for bad_password in ("short9ch!", "a" * 73, "é" * 37):  # 37 chars = 74 UTF-8 bytes
        assert client.post(
            "/users",
            json={"username": "good_user", "password": bad_password},
            headers=admin_headers,
        ).status_code == 422

    # List returns ONLY gallery_editor accounts and never hashes
    listed = client.get("/users", headers=admin_headers).json()
    assert [u["username"] for u in listed] == ["existing_editor", "new.editor_1"]
    for u in listed:
        assert u["role"] == "gallery_editor"
        assert "password" not in u
        assert "password_hash" not in u

    # Cannot patch admin account -> 404
    assert client.patch(f"/users/{admin.id}", json={"is_active": False}, headers=admin_headers).status_code == 404
    db_session.refresh(admin)
    assert admin.is_active is True

    # Can patch editor password and is_active
    new_id = created_data["id"]
    patched = client.patch(
        f"/users/{new_id}",
        json={"is_active": False, "password": "updated-password-1"},
        headers=admin_headers,
    )
    assert patched.status_code == 200
    patched_data = patched.json()
    assert patched_data["is_active"] is False
    assert "password" not in patched_data
    assert "password_hash" not in patched_data

    # Reactivate and verify new password works for login
    assert client.patch(f"/users/{new_id}", json={"is_active": True}, headers=admin_headers).status_code == 200
    login_new = client.post("/auth/login", json={"username": "new.editor_1", "password": "updated-password-1"})
    assert login_new.status_code == 200
    assert login_new.json()["role"] == "gallery_editor"


def test_alembic_single_head_and_migration_upgrade_downgrade():
    backend_dir = Path(__file__).parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1

    migration_path = backend_dir / "alembic/versions/c80000000068_gallery_curator.py"
    spec = importlib.util.spec_from_file_location("gallery_curator_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64))"))
        connection.execute(text("CREATE TABLE gallery_images (id INTEGER PRIMARY KEY, keyword VARCHAR(128))"))

        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()

        inspector = inspect(connection)
        user_cols = {c["name"]: c for c in inspector.get_columns("users")}
        assert "role" in user_cols
        assert user_cols["role"]["nullable"] is False

        img_cols = {c["name"]: c for c in inspector.get_columns("gallery_images")}
        assert {"is_favorite", "favorited_at", "favorited_by", "deleted_by"}.issubset(img_cols.keys())
        assert img_cols["is_favorite"]["nullable"] is False
        assert "ix_gallery_images_favorite_keyword" in {idx["name"] for idx in inspector.get_indexes("gallery_images")}

        migration.downgrade()
        inspector = inspect(connection)
        assert "role" not in {c["name"] for c in inspector.get_columns("users")}
        img_cols_after = {c["name"] for c in inspector.get_columns("gallery_images")}
        assert not ({"is_favorite", "favorited_at", "favorited_by", "deleted_by"} & img_cols_after)
        assert "ix_gallery_images_favorite_keyword" not in {idx["name"] for idx in inspector.get_indexes("gallery_images")}
    engine.dispose()
