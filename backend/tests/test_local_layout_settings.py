"""Tests for local layout settings, fanpage/brand image_format_key, migration, and lane sync."""

import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import DefaultClause

from app.api.deps import get_current_user, get_db
from app.database import Base
from app.main import app
from app.models.settings import Settings
from app.models.social_publishing import SocialDestination
from app.models.target_fanpages import TargetFanpage
from app.services.fb_share import lanes

sqlite3.register_adapter(list, json.dumps)


@compiles(ARRAY, "sqlite")
def _compile_array(type_, compiler, **kw):
    return "TEXT"


@compiles(JSONB, "sqlite")
def _compile_jsonb(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        Base.metadata.tables[name]
        for name in (
            "settings",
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
            "destination_device_assignments",
            "phone_devices",
            "publish_jobs",
            "publish_deliveries",
            "fb_share_brand_settings",
            "fb_share_lanes",
            "fb_share_group_jobs",
        )
    ]
    with patch.object(SocialDestination.__table__.c.supported_media, "server_default", DefaultClause(text("'[]'"))):
        Base.metadata.create_all(engine, tables=tables)
    with sessionmaker(bind=engine)() as session:
        session.add(
            Settings(
                id=1,
                crawl_interval_minutes=30,
                max_post_age_days=2,
                ai_provider_primary="gemini",
                ai_provider_fallback="groq",
                ai_fallback_after_failures=3,
                ai_fallback_reset_after_minutes=15,
            )
        )
        session.add(TargetFanpage(id=1, name="Brand F1", is_active=True, accent_color="#FF0000"))
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def client(db):
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: "testuser"
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def test_migration_single_head_and_upgrade_downgrade():
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    ancestry = {rev.revision for rev in script.walk_revisions("base", heads[0])}
    assert "c80000000065" in ancestry

    migration = script.get_revision("c80000000065").module
    assert migration.down_revision == "c80000000064"

    # Execute upgrade/downgrade against a real SQLite schema created from pre-migration tables.
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE settings (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE target_fanpages (id INTEGER PRIMARY KEY)"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            migration.upgrade()
        insp = inspect(conn)
        settings_cols = {c["name"]: c for c in insp.get_columns("settings")}
        fanpage_cols = {c["name"]: c for c in insp.get_columns("target_fanpages")}
        assert "local_layout_enabled" in settings_cols
        assert settings_cols["local_layout_enabled"]["nullable"] is False
        assert "image_format_key" in fanpage_cols
        assert fanpage_cols["image_format_key"]["nullable"] is True

        with Operations.context(ctx):
            migration.downgrade()
        insp = inspect(conn)
        assert "local_layout_enabled" not in {c["name"] for c in insp.get_columns("settings")}
        assert "image_format_key" not in {c["name"] for c in insp.get_columns("target_fanpages")}
    engine.dispose()

    # Also verify PostgreSQL lock_timeout guard.
    with patch.object(migration.op, "get_bind", return_value=SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))), \
         patch.object(migration.op, "execute") as execute, \
         patch.object(migration.op, "add_column") as add_column, \
         patch.object(migration.op, "drop_column") as drop_column:
        migration.upgrade()
        migration.downgrade()
    assert execute.call_args_list == [
        (("SET lock_timeout = '15s'",),),
        (("SET lock_timeout = '15s'",),),
    ]
    assert add_column.call_count == 2
    assert drop_column.call_count == 2


def test_settings_local_layout_enabled_round_trip(client, db):
    res = client.get("/settings")
    assert res.status_code == 200
    assert res.json()["local_layout_enabled"] is False

    patch_res = client.patch("/settings", json={"local_layout_enabled": True})
    assert patch_res.status_code == 200
    assert patch_res.json()["local_layout_enabled"] is True

    db.expire_all()
    assert db.query(Settings).filter_by(id=1).one().local_layout_enabled is True
    assert client.get("/settings").json()["local_layout_enabled"] is True

    put_res = client.put("/settings", json={"local_layout_enabled": False})
    assert put_res.status_code == 200
    assert put_res.json()["local_layout_enabled"] is False
    db.expire_all()
    assert db.query(Settings).filter_by(id=1).one().local_layout_enabled is False


def test_fanpage_and_brand_image_format_key_round_trip(client, db):
    assert client.get("/fanpages/1").json()["image_format_key"] is None
    assert client.get("/social-media/brands/1").json()["image_format_key"] is None

    res = client.put("/fanpages/1", json={"image_format_key": "real_photo_v1"})
    assert res.status_code == 200, res.text
    assert res.json()["image_format_key"] == "real_photo_v1"

    db.expire_all()
    assert db.get(TargetFanpage, 1).image_format_key == "real_photo_v1"
    assert client.get("/fanpages/1").json()["image_format_key"] == "real_photo_v1"
    assert client.get("/fanpages").json()[0]["image_format_key"] == "real_photo_v1"
    assert client.get("/social-media/brands").json()[0]["image_format_key"] == "real_photo_v1"
    assert client.get("/social-media/brands/1").json()["image_format_key"] == "real_photo_v1"

    for blank in ("", "   ", None):
        client.put("/fanpages/1", json={"image_format_key": "real_photo_v1"})
        cleared = client.put("/fanpages/1", json={"image_format_key": blank})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["image_format_key"] is None
        db.expire_all()
        assert db.get(TargetFanpage, 1).image_format_key is None


@pytest.mark.parametrize("bad_value", ["unknown_format", "real_photo_v99", 123, True])
def test_fanpage_rejects_unknown_image_format_key(client, db, bad_value):
    client.put("/fanpages/1", json={"image_format_key": "real_photo_v1"})
    res = client.put("/fanpages/1", json={"image_format_key": bad_value})
    assert res.status_code in (400, 422)
    assert res.json()["detail"]

    db.expire_all()
    assert db.get(TargetFanpage, 1).image_format_key == "real_photo_v1"


def test_lane_syncs_image_format_key_and_lane_endpoints_cannot_set_it(client, db):
    assert "image_format_key" in lanes.LOOK_FIELDS

    brand = db.get(TargetFanpage, 1)
    brand.image_format_key = "real_photo_v1"
    db.commit()

    # Creating the lane with an attempted override keeps the brand's value (same as accent_color).
    created = client.post(
        "/fanpages/1/group-share/lane",
        json={"image_format_key": "other", "accent_color": "#000000"},
    )
    assert created.status_code == 200, created.text
    lane_id = created.json()["lane_fanpage_id"]

    db.expire_all()
    lane = db.get(TargetFanpage, lane_id)
    assert lane.image_format_key == "real_photo_v1"
    assert lane.accent_color == "#FF0000"

    # Group-share settings endpoint rejects look fields (same behaviour as accent_color).
    assert client.put(
        "/fanpages/1/group-share",
        json={"enabled": True, "settings": {}, "image_format_key": "real_photo_v1"},
    ).status_code == 422
    assert client.put(
        "/fanpages/1/group-share",
        json={"enabled": True, "settings": {"image_format_key": "real_photo_v1"}},
    ).status_code == 422
    assert client.put(
        "/fanpages/1/group-share",
        json={"enabled": True, "settings": {"accent_color": "#000000"}},
    ).status_code == 422

    # sync_lane_from_brand copies updates from brand -> lane, including clearing to NULL.
    brand = db.get(TargetFanpage, 1)
    brand.image_format_key = None
    lanes.sync_lane_from_brand(db, brand, lane)
    assert lane.image_format_key is None

    # Updating the brand via API syncs image_format_key onto its lane.
    res = client.put("/fanpages/1", json={"image_format_key": "real_photo_v1"})
    assert res.status_code == 200
    db.expire_all()
    assert db.get(TargetFanpage, lane_id).image_format_key == "real_photo_v1"
