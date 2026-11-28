"""Test that Mode 8 preparation uses the standard prompt route for legacy brand settings."""

from unittest.mock import patch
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
from app.services.prompt_polish import PolishConfig, PolishResult

GPTCLI_CFG = GptcliConfig(
    enabled=True,
    base_url="http://gpt:8099",
    token="gpt-token",
    fanpage_ids=(1,),
    thread="polish",
    size="1024x1024",
    day_start="05:30",
)

CFG_DEFAULT = PolishConfig(chatgpt=GPTCLI_CFG)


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


def test_prepare_idea_uses_the_shared_config_for_legacy_brands(db, monkeypatch):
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
    assert captured_config == [CFG_DEFAULT]
