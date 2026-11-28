"""Tests for per-brand prompt engine selection (TASK-C)."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.ai_video import VideoIdea, VideoJob
from app.models.settings import Settings
from app.models.target_fanpages import TargetFanpage
from app.services.ai_video_prepare import prepare_idea
from app.services.gptcli_client import GptcliConfig
from app.services.prompt_polish import (
    PolishConfig,
    PolishResult,
    _ask,
    polish_config_for_fanpage,
)

GPTCLI_CFG = GptcliConfig(
    enabled=True,
    base_url="http://gpt:8099",
    token="gpt-token",
    fanpage_ids=(1,),
    thread="polish",
    size="1024x1024",
    day_start="05:30",
)

CFG_DEFAULT = PolishConfig(
    base_url="http://argon:8098",
    token="argon-token",
    model="gemini-argon",
    chatgpt=GPTCLI_CFG,
)


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data or {}
        self.text = text or json.dumps(self._json_data)
        self.headers = {}

    def json(self):
        return self._json_data


@pytest.fixture(autouse=True)
def setup_mocks(monkeypatch):
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(
            base_url="http://router/v1",
            api_key="k",
            enabled=True,
            model="auto",
            discussion_model="FlashFast",
        ),
    )
    monkeypatch.setattr(
        "app.services.prompt_polish.gptcli_text_unavailable_until",
        lambda: None,
    )
    monkeypatch.setattr(
        "app.services.codex_budget.codex_resting",
        lambda db, now: False,
    )
    mock_session = MagicMock()
    monkeypatch.setattr("app.database.SessionLocal", lambda: mock_session)


# 1. Default config (engine not set) -> order chatgpt, codex, argon
def test_default_config_engine_is_chatgpt_codex():
    assert CFG_DEFAULT.engine == "chatgpt_codex"


def test_default_config_order_chatgpt_then_codex_then_argon():
    called = []

    def _post_chatgpt(url, headers=None, json=None, timeout=None):
        called.append(url)
        return FakeResponse(200, {"text": "chatgpt answer", "gptcli": {"profile": "p"}})

    resp = _ask(CFG_DEFAULT, "p", http_post=_post_chatgpt)
    assert resp.account == "chatgpt:p"
    assert len(called) == 1
    assert "/v1/text" in called[0]

    called.clear()

    def _post_codex(url, headers=None, json=None, timeout=None):
        called.append(url)
        if "/v1/text" in url:
            return FakeResponse(503, {"error": "busy"})
        if "/chat/completions" in url:
            return FakeResponse(200, {"choices": [{"message": {"content": "codex answer"}}]})
        return FakeResponse(500)

    resp = _ask(CFG_DEFAULT, "p", http_post=_post_codex)
    assert resp.account == "codex:cx/gpt-6.1-sol"
    assert "/v1/text" in called[0]
    assert "/chat/completions" in called[1]

    called.clear()

    def _post_argon(url, headers=None, json=None, timeout=None):
        called.append(url)
        if "/v1/text" in url:
            return FakeResponse(503, {"error": "busy"})
        if "/chat/completions" in url:
            return FakeResponse(500, {"error": "down"})
        if "/v1/generate" in url:
            return FakeResponse(200, {"text": "argon answer"})
        return FakeResponse(500)

    resp = _ask(CFG_DEFAULT, "p", http_post=_post_argon)
    assert resp.json()["text"] == "argon answer"
    assert any("/v1/text" in u for u in called)
    assert any("/chat/completions" in u for u in called)
    assert any("/v1/generate" in u for u in called)


# 2. engine="codex_chatgpt" -> codex first. When codex fails -> chatgpt. When both fail -> argon.
def test_codex_chatgpt_engine_order():
    cfg = PolishConfig(
        base_url="http://argon:8098",
        token="argon-token",
        model="gemini-argon",
        chatgpt=GPTCLI_CFG,
        engine="codex_chatgpt",
    )

    # Codex answers first (ChatGPT not called)
    called = []

    def _post_codex_first(url, headers=None, json=None, timeout=None):
        called.append(url)
        if "/chat/completions" in url:
            return FakeResponse(200, {"choices": [{"message": {"content": "codex answer"}}]})
        return FakeResponse(500)

    resp = _ask(cfg, "p", http_post=_post_codex_first)
    assert resp.account == "codex:cx/gpt-6.1-sol"
    assert len(called) == 1
    assert "/chat/completions" in called[0]
    assert not any("/v1/text" in u for u in called)

    # When Codex fails, ChatGPT answers
    called.clear()

    def _post_codex_fails(url, headers=None, json=None, timeout=None):
        called.append(url)
        if "/chat/completions" in url:
            return FakeResponse(500, {"error": "codex down"})
        if "/v1/text" in url:
            return FakeResponse(200, {"text": "chatgpt answer", "gptcli": {"profile": "p"}})
        return FakeResponse(500)

    resp = _ask(cfg, "p", http_post=_post_codex_fails)
    assert resp.account == "chatgpt:p"
    assert any("/chat/completions" in u for u in called)
    assert any("/v1/text" in u for u in called)
    assert not any("/v1/generate" in u for u in called)
    codex_idx = next(i for i, u in enumerate(called) if "/chat/completions" in u)
    chatgpt_idx = next(i for i, u in enumerate(called) if "/v1/text" in u)
    assert codex_idx < chatgpt_idx

    # When both fail, Argon is used
    called.clear()

    def _post_both_fail(url, headers=None, json=None, timeout=None):
        called.append(url)
        if "/chat/completions" in url:
            return FakeResponse(500, {"error": "codex down"})
        if "/v1/text" in url:
            return FakeResponse(503, {"error": "chatgpt down"})
        if "/v1/generate" in url:
            return FakeResponse(200, {"text": "argon answer"})
        return FakeResponse(500)

    resp = _ask(cfg, "p", http_post=_post_both_fail)
    assert resp.json()["text"] == "argon answer"
    assert any("/v1/generate" in u for u in called)


# 3. engine="antigravity"
def test_antigravity_answers():
    cfg = PolishConfig(
        base_url="http://argon:8098",
        token="argon-token",
        model="gemini-argon",
        chatgpt=GPTCLI_CFG,
        engine="antigravity",
    )
    called = []

    def _post(url, headers=None, json=None, timeout=None):
        called.append((url, json.get("model") if json else None))
        if "/chat/completions" in url:
            return FakeResponse(200, {"choices": [{"message": {"content": "antigravity answer"}}]})
        return FakeResponse(500)

    resp = _ask(cfg, "p", http_post=_post)
    assert resp.account.startswith("antigravity:")
    assert resp.account == "antigravity:FlashFast"
    assert resp.text == "antigravity answer"
    assert len(called) == 1
    assert called[0][1] == "FlashFast"


@pytest.mark.parametrize("luna_available", [True, False])
def test_antigravity_account_error_tries_luna_before_argon(luna_available):
    cfg = PolishConfig(
        base_url="http://argon:8098",
        token="argon-token",
        model="gemini-argon",
        chatgpt=GPTCLI_CFG,
        engine="antigravity",
    )
    called = []

    def _post(url, headers=None, json=None, timeout=None):
        called.append((url, json.get("model") if json else None))
        if "/chat/completions" in url:
            if json["model"] == "cx/gpt-6-luna" and luna_available:
                return FakeResponse(200, {"choices": [{"message": {"content": "luna answer"}}]})
            return FakeResponse(403, text="PERMISSION_DENIED: account blocked")
        if "/v1/generate" in url:
            return FakeResponse(200, {"text": "argon answer"})
        return FakeResponse(500)

    resp = _ask(cfg, "p", http_post=_post)
    router_calls = [c for c in called if "/chat/completions" in c[0]]
    assert [model for _, model in router_calls] == ["FlashFast", "cx/gpt-6-luna"]
    argon_calls = [c for c in called if "/v1/generate" in c[0]]
    if luna_available:
        assert resp.account == "codex:cx/gpt-6-luna"
        assert resp.text == "luna answer"
        assert not argon_calls
    else:
        assert resp.json()["text"] == "argon answer"
        assert len(argon_calls) == 1


def test_antigravity_capacity_fallback_to_second_model():
    cfg = PolishConfig(
        base_url="http://argon:8098",
        token="argon-token",
        model="gemini-argon",
        chatgpt=GPTCLI_CFG,
        engine="antigravity",
    )
    called = []

    def _post(url, headers=None, json=None, timeout=None):
        called.append((url, json.get("model") if json else None))
        if "/chat/completions" in url:
            model = json.get("model")
            if model == "FlashFast":
                return FakeResponse(503, text="No capacity available")
            if model == "ag/gemini-3.8-flash-medium":
                return FakeResponse(200, {"choices": [{"message": {"content": "flash medium answer"}}]})
        return FakeResponse(500)

    resp = _ask(cfg, "p", http_post=_post)
    assert resp.account == "antigravity:ag/gemini-3.8-flash-medium"
    assert resp.text == "flash medium answer"
    router_models = [c[1] for c in called if "/chat/completions" in c[0]]
    assert router_models == ["FlashFast", "ag/gemini-3.8-flash-medium"]


# 4. polish_config_for_fanpage
def test_polish_config_for_fanpage_none_returns_none():
    assert polish_config_for_fanpage(None, None, 1) is None


def test_polish_config_for_fanpage_copies_engine_from_get_engines(monkeypatch):
    monkeypatch.setattr(
        "app.services.ai_video_engines.get_engines",
        lambda db, fanpage_id: {"check_engine": "codex", "prompt_engine": "antigravity"},
    )
    cfg = PolishConfig(
        base_url="http://argon:8098",
        token="tok",
        model="gemini-argon",
        chatgpt=GPTCLI_CFG,
    )
    new_cfg = polish_config_for_fanpage(None, cfg, 42)
    assert new_cfg is not cfg
    assert new_cfg.engine == "antigravity"
    assert new_cfg.base_url == "http://argon:8098"
    assert new_cfg.token == "tok"
    assert new_cfg.model == "gemini-argon"
    assert new_cfg.chatgpt == GPTCLI_CFG


# 5. prepare_idea passes the brand engine on
try:
    @compiles(ARRAY, "sqlite")
    def _compile_array(element, compiler, **kw):
        return "TEXT"
except Exception:
    pass

try:
    @compiles(JSONB, "sqlite")
    def _compile_jsonb(element, compiler, **kw):
        return "TEXT"
except Exception:
    pass

test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

_clips_col = VideoJob.__table__.columns["clips_done"]
_orig_clips = _clips_col.server_default
_clips_col.server_default = None

for _tbl in [
    TargetFanpage.__table__,
    VideoIdea.__table__,
    VideoJob.__table__,
    Settings.__table__,
]:
    _tbl.create(test_engine, checkfirst=True)

_clips_col.server_default = _orig_clips

TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


@pytest.fixture
def db():
    session = TestSessionLocal()
    fanpage_ids = []
    try:
        yield session, fanpage_ids
    finally:
        session.rollback()
        if fanpage_ids:
            session.query(VideoJob).filter(VideoJob.fanpage_id.in_(fanpage_ids)).delete(synchronize_session=False)
            session.query(VideoIdea).filter(VideoIdea.fanpage_id.in_(fanpage_ids)).delete(synchronize_session=False)
            session.query(TargetFanpage).filter(TargetFanpage.id.in_(fanpage_ids)).delete(synchronize_session=False)
            session.commit()
        session.close()


def _fanpage(session, fanpage_ids, **kwargs):
    fp_kwargs = dict(
        repliz_account_id=f"rep-{uuid4().hex[:12]}",
        name=f"Fanpage {uuid4().hex[:8]}",
        is_active=True,
        is_connected=True,
        ai_video_enabled=True,
        ai_video_daily_count=2,
        ai_video_min_score=None,
        ai_video_clips=2,
        ai_video_prompt_polish_enabled=True,
    )
    fp_kwargs.update(kwargs)
    fanpage = TargetFanpage(**fp_kwargs)
    session.add(fanpage)
    session.flush()
    fanpage_ids.append(fanpage.id)
    return fanpage


def _idea(session, fanpage, topic="explainer", **kwargs):
    i_kwargs = dict(
        fanpage_id=fanpage.id,
        template_key="motorsport_tech_explainer",
        topic=topic,
        status="approved",
        score=90,
        rationale="r",
    )
    i_kwargs.update(kwargs)
    idea = VideoIdea(**i_kwargs)
    session.add(idea)
    session.flush()
    return idea


def test_prepare_idea_passes_brand_engine(db, monkeypatch):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="brake cooling", clips=1)
    session.commit()

    monkeypatch.setattr(
        "app.services.ai_video_engines.get_engines",
        lambda db_, f_id: {"check_engine": "codex", "prompt_engine": "antigravity"},
    )

    captured_config = []

    def fake_polish(*args, **kwargs):
        captured_config.append(kwargs.get("config"))
        return PolishResult(ok=True, clips=[{"index": 1, "mode": "t2v", "prompt": "Polished"}])

    rendered = [{"index": 1, "mode": "t2v", "prompt": "Prompt 1"}]

    with patch("app.services.ai_video_prepare.fill_idea", return_value=({"part": "b"}, "T", "C", rendered, "gemini")), \
         patch("app.services.ai_video_prepare.polish_clips", side_effect=fake_polish):
        outcome = prepare_idea(session, idea, fp, CFG_DEFAULT)

    assert outcome == "prepared"
    assert len(captured_config) == 1
    assert captured_config[0].engine == "antigravity"
