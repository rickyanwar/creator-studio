"""Tests for per-brand AI video engine settings and QC engine records."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.main import app
from app.models.ai_video_engines import AiVideoEngineSettings, VideoClipQcEngine
from app.models.target_fanpages import TargetFanpage
from app.services.ai_video_engines import (
    CHECK_ENGINES,
    DEFAULT_CHECK_ENGINE,
    DEFAULT_PROMPT_ENGINE,
    PROMPT_ENGINES,
    get_engines,
    qc_engines_for,
    record_qc_engines,
    set_engines,
)


@compiles(ARRAY, "sqlite")
def _compile_array(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def db_session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.connect() as connection:
        connection.execute(text("PRAGMA foreign_keys=ON"))

    for model in (TargetFanpage, AiVideoEngineSettings, VideoClipQcEngine):
        model.__table__.create(engine, checkfirst=True)

    with sessionmaker(bind=engine)() as session:
        session.add_all([
            TargetFanpage(id=1, name="Brand One"),
            TargetFanpage(id=2, name="Brand Two"),
        ])
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def client(db_session):
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_current_user] = lambda: "admin_user"
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


# ============================================================================
# Service Tests
# ============================================================================

def test_get_engines_defaults_without_row(db_session):
    engines = get_engines(db_session, 1)
    assert engines == {
        "check_engine": DEFAULT_CHECK_ENGINE,
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }


def test_get_engines_none_fanpage_id(db_session):
    engines = get_engines(db_session, None)
    assert engines == {
        "check_engine": DEFAULT_CHECK_ENGINE,
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }


def test_set_and_get_engines(db_session):
    updated = set_engines(db_session, 1, "codex", "codex_chatgpt")
    assert updated == {
        "check_engine": "codex",
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }

    stored = get_engines(db_session, 1)
    assert stored == {
        "check_engine": "codex",
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }

    # Updating existing row
    updated_again = set_engines(db_session, 1, "antigravity", "antigravity")
    assert updated_again == {
        "check_engine": "antigravity",
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }
    assert get_engines(db_session, 1) == {
        "check_engine": "antigravity",
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }


def test_set_engines_invalid_value_raises(db_session):
    with pytest.raises(ValueError, match="Invalid check_engine"):
        set_engines(db_session, 1, "invalid_engine", DEFAULT_PROMPT_ENGINE)

    with pytest.raises(ValueError, match="Invalid prompt_engine"):
        set_engines(db_session, 1, DEFAULT_CHECK_ENGINE, "invalid_prompt")


def test_get_engines_stored_garbage_falls_back_to_defaults(db_session):
    row = AiVideoEngineSettings(
        fanpage_id=1,
        check_engine="unsupported_check",
        prompt_engine="unsupported_prompt",
    )
    db_session.add(row)
    db_session.commit()

    engines = get_engines(db_session, 1)
    assert engines == {
        "check_engine": DEFAULT_CHECK_ENGINE,
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }


def test_get_engines_db_error_returns_defaults(monkeypatch, db_session):
    def failing_get(*args, **kwargs):
        raise RuntimeError("database connection lost")

    monkeypatch.setattr(db_session, "get", failing_get)
    engines = get_engines(db_session, 1)
    assert engines == {
        "check_engine": DEFAULT_CHECK_ENGINE,
        "prompt_engine": DEFAULT_PROMPT_ENGINE,
    }


def test_record_qc_engines_partial_updates(db_session):
    # Initial insert with check_engine only
    record_qc_engines(db_session, 10, check_engine="codex")
    row = db_session.get(VideoClipQcEngine, 10)
    assert row is not None
    assert row.check_engine == "codex"
    assert row.prompt_engine is None

    # Partial update: prompt_engine only, check_engine remains
    record_qc_engines(db_session, 10, prompt_engine="antigravity")
    row = db_session.get(VideoClipQcEngine, 10)
    assert row.check_engine == "codex"
    assert row.prompt_engine == "antigravity"

    # Partial update: check_engine overwrite
    record_qc_engines(db_session, 10, check_engine="antigravity")
    row = db_session.get(VideoClipQcEngine, 10)
    assert row.check_engine == "antigravity"
    assert row.prompt_engine == "antigravity"


def test_qc_engines_for(db_session):
    assert qc_engines_for(db_session, []) == {}
    assert qc_engines_for(db_session, None) == {}

    record_qc_engines(db_session, 100, check_engine="antigravity", prompt_engine="chatgpt_codex")
    record_qc_engines(db_session, 101, check_engine="codex", prompt_engine="codex_chatgpt")

    result = qc_engines_for(db_session, [100, 101, 102])
    assert result == {
        100: {"check_engine": "antigravity", "prompt_engine": "chatgpt_codex"},
        101: {"check_engine": "codex", "prompt_engine": "codex_chatgpt"},
    }


# ============================================================================
# API Tests
# ============================================================================

def test_api_get_engines_defaults_200(client):
    response = client.get("/fanpages/1/ai-video-engines")
    assert response.status_code == 200
    assert response.json() == {
        "check_engine": "antigravity",
        "prompt_engine": "chatgpt_codex",
    }


def test_api_put_engines_valid_200(client):
    body = {"check_engine": "codex", "prompt_engine": "chatgpt_codex"}
    response = client.put("/fanpages/1/ai-video-engines", json=body)
    assert response.status_code == 200
    assert response.json() == body

    # Verify subsequent GET returns the persisted data
    get_res = client.get("/fanpages/1/ai-video-engines")
    assert get_res.status_code == 200
    assert get_res.json() == body


def test_api_put_engines_invalid_422(client):
    # Invalid check_engine
    res1 = client.put("/fanpages/1/ai-video-engines", json={"check_engine": "other", "prompt_engine": "codex_chatgpt"})
    assert res1.status_code == 422

    # Invalid prompt_engine
    res2 = client.put("/fanpages/1/ai-video-engines", json={"check_engine": "codex", "prompt_engine": "other"})
    assert res2.status_code == 422


def test_api_unknown_fanpage_404(client):
    get_res = client.get("/fanpages/999/ai-video-engines")
    assert get_res.status_code == 404

    put_res = client.put(
        "/fanpages/999/ai-video-engines",
        json={"check_engine": "codex", "prompt_engine": "chatgpt_codex"},
    )
    assert put_res.status_code == 404
