"""Tests for the gallery_block_f1_cars setting, migration, classifier, and all labeling paths."""

import importlib.util
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bcrypt as _bcrypt
import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from jose import jwt
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.sqlite.base import SQLiteTypeCompiler
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.config import get_settings
from app.main import app
from app.models.api_tokens import ApiToken
from app.models.auth_events import AuthEvent
from app.models.gallery import GalleryImage, GalleryKeyword
from app.models.pinterest_content_ideas import PinterestContentIdea
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.settings import Settings
from app.models.users import User
from app.services import muse_labeler
from app.services.gallery_f1_cars import is_f1_car_photo, reject_f1_car
from app.services.image_downloader import DownloadedImage
from app.tasks import gallery_downloader, gallery_labels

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


def _make_token(username: str) -> str:
    cfg = get_settings()
    payload = {
        "sub": username,
        "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
    }
    return jwt.encode(payload, cfg.secret_key, algorithm=cfg.jwt_algorithm)


def _auth_headers(username: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_token(username)}"}


def _f1_car_attrs(**overrides) -> dict:
    attrs = {
        "sport": "motorsport",
        "shot_type": "car_on_track",
        "expression": "not_visible",
        "caption": "Red Bull car speeding through corner",
        "event": {"series": "Formula 1", "event_name": "Italian GP", "year": 2026, "session": "race"},
    }
    attrs.update(overrides)
    return attrs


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

    for model in (
        User,
        ApiToken,
        AuthEvent,
        GalleryKeyword,
        GalleryImage,
        Settings,
        PinterestContentIdea,
        PublishJob,
    ):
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


def _seed_settings(db_session, *, block_f1: bool = True, labeler: str = "app") -> Settings:
    row = db_session.query(Settings).filter_by(id=1).first()
    if row is None:
        row = Settings(
            id=1,
            gallery_block_f1_cars=block_f1,
            gallery_labeling_enabled=True,
            gallery_new_labeler=labeler,
            gallery_labeling_since=datetime(2026, 1, 1, 0, 0, 0),
        )
        db_session.add(row)
    else:
        row.gallery_block_f1_cars = block_f1
        row.gallery_new_labeler = labeler
    db_session.commit()
    db_session.refresh(row)
    return row


def _make_image(
    db_session,
    tmp_path: Path,
    *,
    name: str = "car.jpg",
    keyword: str = "max verstappen",
    source_engine: str = "9router",
    label: str | None = "action",
    attributes: dict | None = None,
    is_favorite: bool = False,
    is_used: bool = False,
    last_used_at: datetime | None = None,
    label_pending: bool = False,
    labeled_at: datetime | None = None,
    downloaded_at: datetime | None = None,
) -> tuple[GalleryImage, Path]:
    file_path = tmp_path / name
    file_path.write_bytes(b"fake-jpeg-data")
    img = GalleryImage(
        keyword=keyword,
        extra_keywords=[],
        source_image_url=f"https://example.com/{name}",
        local_path=str(file_path),
        public_url=f"http://localhost/media/gallery/{name}",
        width=1000,
        height=800,
        source_engine=source_engine,
        label=label,
        attributes=attributes,
        is_favorite=is_favorite,
        is_used=is_used,
        last_used_at=last_used_at,
        label_pending=label_pending,
        labeled_at=labeled_at,
        downloaded_at=downloaded_at or datetime(2026, 6, 1, 12, 0, 0),
    )
    db_session.add(img)
    db_session.commit()
    db_session.refresh(img)
    return img, file_path


def test_migration_0069_single_head_and_settings_api(client, db_session):
    backend_dir = Path(__file__).parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    assert len(script.get_heads()) == 1

    migration_path = backend_dir / "alembic/versions/c80000000069_gallery_block_f1_cars.py"
    spec = importlib.util.spec_from_file_location("gallery_block_f1_cars_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE settings (id INTEGER PRIMARY KEY)"))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        cols = {c["name"]: c for c in inspect(connection).get_columns("settings")}
        assert "gallery_block_f1_cars" in cols
        assert cols["gallery_block_f1_cars"]["nullable"] is False

        migration.downgrade()
        assert "gallery_block_f1_cars" not in {c["name"] for c in inspect(connection).get_columns("settings")}
    engine.dispose()

    admin = User(
        username="admin_cfg",
        password_hash=_bcrypt.hashpw(b"valid-pass-123", _bcrypt.gensalt()).decode("utf-8"),
        role="admin",
        is_active=True,
    )
    db_session.add(admin)
    db_session.commit()
    headers = _auth_headers("admin_cfg")

    get_resp = client.get("/settings", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["gallery_block_f1_cars"] is True

    put_resp = client.put("/settings", headers=headers, json={"gallery_block_f1_cars": False})
    assert put_resp.status_code == 200
    assert put_resp.json()["gallery_block_f1_cars"] is False


def test_is_f1_car_photo_rules():
    assert is_f1_car_photo(_f1_car_attrs(), "action", "F1") is True
    assert is_f1_car_photo(_f1_car_attrs(shot_type="car_static", event={"series": "F1"}), "other", None) is True
    assert is_f1_car_photo(_f1_car_attrs(event={"series": "unknown"}, caption="Formula One car on grid"), "action", None) is True
    assert is_f1_car_photo(_f1_car_attrs(event={}, caption="Car on circuit"), "action", "F1") is True

    # Non-car / visible person / wrong series / unclear -> False (fail open)
    assert is_f1_car_photo(_f1_car_attrs(), "face", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(expression="smiling"), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(caption="Driver waving from the car"), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(caption="Helmet visible in cockpit"), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(caption="Mechanic standing by the car"), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(event={"series": "MotoGP"}), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(event={"series": "F2"}), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(event={}, caption="F2 car on track"), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(event={}, caption="Porsche GT3 car"), "action", "F1") is False
    assert is_f1_car_photo(_f1_car_attrs(event={}, caption="Car on track"), "action", "MotoGP") is False
    assert is_f1_car_photo(None, "action", "F1") is False


def test_reject_f1_car_blocks_and_protects_exceptions(db_session, tmp_path):
    db_session.add(GalleryKeyword(keyword="max verstappen", niche="F1"))
    db_session.add(GalleryKeyword(keyword="marc marquez", niche="MotoGP"))
    db_session.commit()

    settings_on = _seed_settings(db_session, block_f1=True)

    # 1. F1 car -> blocked and file removed
    img_block, path_block = _make_image(db_session, tmp_path, name="block.jpg", attributes=_f1_car_attrs())
    assert reject_f1_car(db_session, img_block, settings_on) is True
    db_session.commit()
    assert path_block.exists() is False
    assert img_block.is_deleted is True
    assert img_block.deleted_at is not None and img_block.deleted_at.tzinfo is None
    assert img_block.label_pending is False
    assert img_block.label_error == "blocked: F1 car photo"
    assert img_block.deleted_by is None

    # 2. Switch off -> kept
    settings_on.gallery_block_f1_cars = False
    img_off, path_off = _make_image(db_session, tmp_path, name="off.jpg", attributes=_f1_car_attrs())
    assert reject_f1_car(db_session, img_off, settings_on) is False
    assert path_off.is_file() is True
    settings_on.gallery_block_f1_cars = True

    # 3. Protected cases -> all kept
    kept_cases = [
        ("face.jpg", dict(label="face", attributes=_f1_car_attrs())),
        ("waving.jpg", dict(attributes=_f1_car_attrs(caption="Driver waving to crowd"))),
        ("motogp.jpg", dict(keyword="marc marquez", attributes=_f1_car_attrs(event={"series": "MotoGP"}))),
        ("f2.jpg", dict(attributes=_f1_car_attrs(event={"series": "F2"}))),
        ("unclear.jpg", dict(keyword="other subject", attributes=_f1_car_attrs(event={}, caption="Car parked"))),
        ("manual.jpg", dict(source_engine="manual", attributes=_f1_car_attrs())),
        ("live.jpg", dict(source_engine="9router-live", attributes=_f1_car_attrs())),
        ("fav.jpg", dict(is_favorite=True, attributes=_f1_car_attrs())),
        ("used.jpg", dict(is_used=True, attributes=_f1_car_attrs())),
        ("manual_fields.jpg", dict(attributes=_f1_car_attrs(manual_fields=["shot_type"]))),
    ]
    for fname, kwargs in kept_cases:
        img, fpath = _make_image(db_session, tmp_path, name=fname, **kwargs)
        assert reject_f1_car(db_session, img, settings_on) is False, fname
        assert img.is_deleted is False
        assert fpath.is_file() is True

    # 4. Referenced by PinterestContentIdea or PublishJob -> kept
    img_pin, path_pin = _make_image(db_session, tmp_path, name="pin.jpg", attributes=_f1_car_attrs())
    db_session.add(
        PinterestContentIdea(
            fanpage_id=1,
            gallery_image_id=img_pin.id,
            title="Pin",
            description="Desc",
            source_type="curated",
            status="pending",
        )
    )
    img_job, path_job = _make_image(db_session, tmp_path, name="job.jpg", attributes=_f1_car_attrs())
    db_session.add(
        PublishJob(
            fanpage_id=1,
            content_type=ContentType.pinterest_content,
            source_gallery_image_id=img_job.id,
            status=PublishJobStatus.pending_design,
        )
    )
    db_session.commit()

    assert reject_f1_car(db_session, img_pin, settings_on) is False
    assert path_pin.is_file() is True
    assert reject_f1_car(db_session, img_job, settings_on) is False
    assert path_job.is_file() is True


def test_path_agy_standalone_and_relabel_skips(db_session, tmp_path, monkeypatch):
    db_session.add(GalleryKeyword(keyword="charles leclerc", niche="F1"))
    db_session.commit()
    settings_row = _seed_settings(db_session, block_f1=True, labeler="agy")

    monkeypatch.setattr(muse_labeler, "acquire_lease", lambda *_a, **_kw: True)
    monkeypatch.setattr(muse_labeler, "release_lease", lambda *_a, **_kw: True)
    monkeypatch.setattr(gallery_labels, "reserve", lambda *_a, **_kw: True)
    monkeypatch.setattr(gallery_labels, "release", lambda *_a, **_kw: None)
    monkeypatch.setattr(gallery_labels, "label_image", lambda *_a, **_kw: _f1_car_attrs())

    img_new, path_new = _make_image(db_session, tmp_path, name="agy_new.jpg", keyword="charles leclerc", attributes=None)
    outcome = gallery_labels._label_agy_standalone_image(db_session, settings_row, img_new, object())
    assert outcome == "labeled"
    db_session.refresh(img_new)
    assert img_new.is_deleted is True
    assert img_new.label_error == "blocked: F1 car photo"
    assert path_new.exists() is False

    # Relabeling an already-labeled image must NOT delete it
    monkeypatch.setattr(gallery_labels, "RELABEL_AND_BACKFILL_ENABLED", True)
    img_old, path_old = _make_image(
        db_session,
        tmp_path,
        name="agy_relabel.jpg",
        keyword="charles leclerc",
        labeled_at=datetime(2026, 5, 1, 0, 0, 0),
        attributes={"people": [{"name": "Charles Leclerc", "confidence": 0.8, "source": "keyword"}]},
    )
    outcome_relabel = gallery_labels._label_agy_standalone_image(
        db_session, settings_row, img_old, object(), force=True, relabel=True
    )
    assert outcome_relabel == "labeled"
    db_session.refresh(img_old)
    assert img_old.is_deleted is False
    assert path_old.is_file() is True


def test_path_label_gallery_image_router_and_relabel_skips(db_session, tmp_path, monkeypatch):
    db_session.add(GalleryKeyword(keyword="lewis hamilton", niche="F1"))
    db_session.commit()
    _seed_settings(db_session, block_f1=True, labeler="app")

    monkeypatch.setattr(gallery_labels, "SessionLocal", lambda: _NonClosingSession(db_session))
    monkeypatch.setattr(gallery_labels, "reserve", lambda *_a, **_kw: True)
    monkeypatch.setattr(gallery_labels, "label_image", lambda *_a, **_kw: _f1_car_attrs())

    img_new, path_new = _make_image(db_session, tmp_path, name="router_new.jpg", keyword="lewis hamilton", attributes=None)
    gallery_labels.label_gallery_image(img_new.id)
    db_session.refresh(img_new)
    assert img_new.is_deleted is True
    assert img_new.label_error == "blocked: F1 car photo"
    assert path_new.exists() is False

    monkeypatch.setattr(gallery_labels, "RELABEL_AND_BACKFILL_ENABLED", True)
    img_old, path_old = _make_image(
        db_session,
        tmp_path,
        name="router_old.jpg",
        keyword="lewis hamilton",
        labeled_at=datetime(2026, 5, 1, 0, 0, 0),
        attributes=None,
    )
    gallery_labels.label_gallery_image(img_old.id, force=True, relabel=True)
    db_session.refresh(img_old)
    assert img_old.is_deleted is False
    assert path_old.is_file() is True


def test_path_fallback_pending_images(db_session, tmp_path, monkeypatch):
    db_session.add(GalleryKeyword(keyword="lando norris", niche="F1"))
    db_session.commit()
    settings_row = _seed_settings(db_session, block_f1=True, labeler="muse")

    monkeypatch.setattr(muse_labeler, "redis_client", lambda: object())
    monkeypatch.setattr(muse_labeler, "acquire_lease", lambda *_a, **_kw: True)
    monkeypatch.setattr(muse_labeler, "release_lease", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        "app.services.gallery_labeler.gate_and_label_image",
        lambda *_a, **_kw: ("action", True, _f1_car_attrs()),
    )

    old_time = datetime(2026, 5, 1, 0, 0, 0)
    img, path = _make_image(
        db_session,
        tmp_path,
        name="fallback.jpg",
        keyword="lando norris",
        label_pending=True,
        downloaded_at=old_time,
        attributes={"pending_gate": {"allow_low_quality": False}},
    )
    processed, deferred = gallery_labels._fallback_pending_images(
        db_session, settings_row, datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    )
    assert processed == 1
    assert deferred is False
    db_session.refresh(img)
    assert img.is_deleted is True
    assert img.label_pending is False
    assert img.label_error == "blocked: F1 car photo"
    assert path.exists() is False


def test_path_muse_process_results(db_session, tmp_path):
    db_session.add(GalleryKeyword(keyword="george russell", niche="F1"))
    db_session.commit()
    _seed_settings(db_session, block_f1=True, labeler="muse")

    img, path = _make_image(
        db_session,
        tmp_path,
        name="muse.jpg",
        keyword="george russell",
        label=None,
        label_pending=True,
        attributes={"pending_gate": {"allow_low_quality": False}},
    )

    class FakeRedis:
        def get(self, _key):
            return "muse-worker"

        def delete(self, _key):
            return 1

    payload = {
        "results": [
            {
                "id": img.id,
                "label": "action",
                "usable": True,
                "sport": "motorsport",
                "venue": {"type": "circuit", "visible": True},
                "shot_type": "car_on_track",
                "people_count": 0,
                "activity": "driving",
                "expression": "not_visible",
                "context": {"session": "race", "rain": False, "night": False, "circuit_visible": True},
                "quality": {"blurry": False, "obstructed": False},
                "caption": "Mercedes F1 car on track",
                "event": {"series": "Formula 1", "event_name": "Monaco GP", "year": 2026, "session": "race"},
                "people": [],
                "keyword_mismatch": True,
            }
        ]
    }
    res = muse_labeler.process_results(db_session, payload, worker="muse-worker", client=FakeRedis())
    assert res["saved"] == 1
    assert res["failed"] == 0
    db_session.refresh(img)
    assert img.is_deleted is True
    assert img.label_pending is False
    assert img.label_error == "blocked: F1 car photo"
    assert path.exists() is False


def test_path_gallery_downloader_keeps_deleted_row_and_removes_file(db_session, tmp_path, monkeypatch):
    kw = GalleryKeyword(keyword="oscar piastri", niche="F1", is_active=True, max_images=50)
    db_session.add(kw)
    db_session.commit()
    db_session.refresh(kw)
    _seed_settings(db_session, block_f1=True, labeler="app")

    img_dir = tmp_path / "gallery" / "oscar_piastri"
    img_dir.mkdir(parents=True, exist_ok=True)
    img_file = img_dir / "f1car.jpg"
    img_file.write_bytes(b"car-bytes")

    monkeypatch.setattr(gallery_downloader, "SessionLocal", lambda: _NonClosingSession(db_session))
    monkeypatch.setattr(gallery_downloader.settings, "storage_base_path", str(tmp_path))
    monkeypatch.setattr(gallery_downloader.settings, "storage_base_url", "http://localhost/media")
    monkeypatch.setattr(
        "app.services.image_downloader.download_images",
        lambda **_kw: [
            DownloadedImage(
                source_url="https://example.com/oscar-car.jpg",
                local_path=str(img_file),
                filename="f1car.jpg",
                width=900,
                height=700,
                engine="9router",
                label="action",
                attributes=_f1_car_attrs(),
            )
        ],
    )

    gallery_downloader.download_keyword.run(kw.id)

    row = db_session.query(GalleryImage).filter_by(source_image_url="https://example.com/oscar-car.jpg").one()
    assert row.is_deleted is True
    assert row.deleted_by is None
    assert row.label_error == "blocked: F1 car photo"
    assert img_file.exists() is False


@pytest.mark.parametrize(
    ("niche", "block", "expected"),
    [("F1", True, False), ("F1", False, True), ("MotoGP", True, True)],
)
def test_download_keyword_skips_old_flickr_photos_only_for_blocked_f1(db_session, monkeypatch, niche, block, expected):
    from app.services import image_downloader
    from app.tasks import gallery_downloader

    seen = {}
    monkeypatch.setattr(gallery_downloader, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(image_downloader, "download_images", lambda **kwargs: seen.update(kwargs) or [])
    monkeypatch.setattr(db_session, "close", lambda: None)
    db_session.query(Settings).delete()
    kw = GalleryKeyword(keyword=f"driver {niche} {block}", niche=niche)
    db_session.add_all([Settings(id=1, gallery_block_f1_cars=block), kw])
    db_session.commit()

    gallery_downloader.download_keyword.run(kw.id)

    assert seen["flickr_fallback"] is expected
