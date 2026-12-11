"""Regression tests for STB fallback telemetry across /logs and /dashboard/stats."""

from datetime import datetime, timezone
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import bcrypt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import DefaultClause

from app import database as app_database
from app.api.deps import get_current_user, get_db
from app.main import app
from app.models.ai_copy_events import AICopyEvent
from app.models.auth_events import AuthEvent
from app.models.gallery_fetch_events import GalleryFetchEvent
from app.models.log_handled import LogHandled
from app.models.posts import Post
from app.models.publish_jobs import PublishJob
from app.models.social_publishing import DeliveryEvent, PublishDelivery, SocialDestination
from app.models.target_fanpages import TargetFanpage
from app.models.users import User
from app.services import news_copywriter, stb_copywriter
from app.services.stb_copywriter import StbCopywriterUnavailable


sqlite3.register_adapter(list, json.dumps)


@compiles(ARRAY, "sqlite")
def _compile_array(type_, compiler, **kw):
    return "TEXT"


@compiles(JSONB, "sqlite")
def _compile_jsonb(type_, compiler, **kw):
    return "JSON"


SocialDestination.__table__.columns["supported_media"].server_default = DefaultClause(
    text("'[\"image\", \"album\", \"video\"]'")
)


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        User.__table__,
        TargetFanpage.__table__,
        SocialDestination.__table__,
        PublishDelivery.__table__,
        DeliveryEvent.__table__,
        Post.__table__,
        PublishJob.__table__,
        AICopyEvent.__table__,
        GalleryFetchEvent.__table__,
        AuthEvent.__table__,
        LogHandled.__table__,
    ]
    de_col = DeliveryEvent.__table__.columns["details"]
    orig_de_default = de_col.server_default
    de_col.server_default = None
    try:
        for table in tables:
            table.create(bind=engine)
    finally:
        de_col.server_default = orig_de_default

    Session = sessionmaker(bind=engine)
    session = Session()

    pw_hash = bcrypt.hashpw(b"secret123", bcrypt.gensalt()).decode()
    user = User(username="admin", password_hash=pw_hash, is_active=True)
    session.add(user)
    session.commit()

    try:
        yield session, Session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db_session):
    session, _ = db_session
    app.dependency_overrides[get_db] = lambda: session
    user = session.query(User).filter_by(username="admin").first()
    app.dependency_overrides[get_current_user] = lambda: user
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_stb_failure_with_router_fallback_is_nonterminal_and_scores_once(db_session, client, monkeypatch):
    session, SessionFactory = db_session

    fp = TargetFanpage(name="Formula News", timezone="Europe/London", is_active=True)
    session.add(fp)
    session.commit()

    article = SimpleNamespace(id=None)
    stb_ep = SimpleNamespace(url="http://stb.local/v1/chat/completions")

    monkeypatch.setattr(app_database, "SessionLocal", SessionFactory)
    monkeypatch.setattr(stb_copywriter, "get_stb_copywriter_endpoint", lambda: stb_ep)
    monkeypatch.setattr(
        stb_copywriter,
        "generate_stb_copy",
        MagicMock(side_effect=StbCopywriterUnavailable("busy", "STB copywriter is busy (HTTP 429)")),
    )
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(discussion_model="FlashFast"),
    )
    monkeypatch.setattr(
        news_copywriter,
        "generate_caption",
        lambda *args, **kwargs: (
            '{"type":"news","is_breaking":false,"title":"Router **Headline**","subtitle":"Sub","caption":"Router caption"}',
            "router",
        ),
    )

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "prompt",
        None,
        fanpage=fp,
        article=article,
        context="news_copy",
        endpoint=None,
        thread=None,
        db=session,
    )

    assert parsed[2] == "Router **Headline**"
    assert provider == "router"

    events = session.query(AICopyEvent).order_by(AICopyEvent.id.asc()).all()
    assert len(events) == 2
    assert events[0].context == "news_copy_stb"
    assert events[0].outcome == "fallback"
    assert events[0].final_provider is None
    assert events[0].error_message == "busy"
    assert events[1].context == "news_copy"
    assert events[1].outcome == "success"
    assert events[1].final_provider == "router"

    # /logs: STB fallback is a nonterminal warning, not an error, and AI stats score only the final result
    logs_res = client.get("/logs?category=all")
    assert logs_res.status_code == 200
    logs_data = logs_res.json()
    assert logs_data["error_count"] == 0
    assert logs_data["warning_count"] == 1
    assert logs_data["ai_stats"] == {
        "total": 1,
        "success": 1,
        "recovered": 0,
        "failed": 0,
        "success_rate": 100.0,
    }
    assert len(logs_data["logs"]) == 1
    warn_entry = logs_data["logs"][0]
    assert warn_entry["category"] == "ai"
    assert warn_entry["type"] == "stb_fallback"
    assert warn_entry["severity"] == "warning"
    assert warn_entry["entry_kind"] == "ai"
    assert warn_entry["entry_id"] == events[0].id
    assert "fallback" in warn_entry["title"].lower()
    assert "fallback" in warn_entry["message"].lower()
    assert "busy" in warn_entry["message"].lower()
    assert "no post was lost" not in warn_entry["message"].lower()
    assert "succeeded" not in warn_entry["message"].lower()

    # /dashboard/stats: excludes outcome=="fallback" from denominator and failure counts
    dash_res = client.get("/dashboard/stats")
    assert dash_res.status_code == 200
    assert dash_res.json()["ai_stats"] == {
        "total": 1,
        "success": 1,
        "recovered": 0,
        "failed": 0,
        "success_rate": 100.0,
    }

    # Ordinary terminal failure still appears in terminal error counts and AI failure stats
    terminal_fail = AICopyEvent(
        context="news_copy",
        fanpage_id=fp.id,
        outcome="failed",
        models_tried="router,gemini",
        final_provider=None,
        error_message="All providers exhausted",
        created_at=datetime.now(timezone.utc),
    )
    session.add(terminal_fail)
    session.commit()

    logs_after_fail = client.get("/logs?category=ai").json()
    assert logs_after_fail["error_count"] == 1
    assert logs_after_fail["warning_count"] == 1
    assert logs_after_fail["ai_stats"] == {
        "total": 2,
        "success": 1,
        "recovered": 0,
        "failed": 1,
        "success_rate": 50.0,
    }
    types_by_sev = {(item["type"], item["severity"]) for item in logs_after_fail["logs"]}
    assert ("stb_fallback", "warning") in types_by_sev
    assert ("ai_failed", "error") in types_by_sev

    dash_after_fail = client.get("/dashboard/stats").json()
    assert dash_after_fail["ai_stats"] == {
        "total": 2,
        "success": 1,
        "recovered": 0,
        "failed": 1,
        "success_rate": 50.0,
    }

    # Marking the stb_fallback warning handled updates warning_count without affecting error_count
    handled_res = client.post("/logs/handled", json={"entry_kind": "ai", "entry_id": events[0].id})
    assert handled_res.status_code == 200
    logs_after_handle = client.get("/logs?category=ai").json()
    assert logs_after_handle["warning_count"] == 0
    assert logs_after_handle["error_count"] == 1


def test_only_stb_fallback_events_yields_null_success_rate_and_zero_failures(db_session, client):
    session, _ = db_session
    fp = TargetFanpage(name="MotoGP Hub", timezone="Europe/London", is_active=True)
    session.add(fp)
    session.commit()

    session.add(
        AICopyEvent(
            context="news_copy_stb",
            fanpage_id=fp.id,
            outcome="fallback",
            models_tried="stb:auto",
            final_provider=None,
            error_message="invalid_url",
            created_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    logs_data = client.get("/logs?category=ai").json()
    assert logs_data["error_count"] == 0
    assert logs_data["warning_count"] == 1
    assert logs_data["ai_stats"] == {
        "total": 0,
        "success": 0,
        "recovered": 0,
        "failed": 0,
        "success_rate": None,
    }

    dash_data = client.get("/dashboard/stats").json()
    assert dash_data["ai_stats"] == {
        "total": 0,
        "success": 0,
        "recovered": 0,
        "failed": 0,
        "success_rate": None,
    }
