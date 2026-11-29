"""Tests for Argon early prepare and plan integration (TASK-A5)."""

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from app.models.ai_video import VideoIdea, VideoJob
from app.models.settings import Settings
from app.models.target_fanpages import TargetFanpage
from app.services.ai_video_prepare import (
    MAX_IDEAS_PER_RUN,
    MAX_PREPARE_ROUNDS,
    PREPARED_AHEAD_MIN,
    PREPARED_VERSION,
    RETRY_AFTER_FAILED_MIN,
    candidate_ideas,
    idea_fingerprint,
    pick_run_ideas,
    planned_clip_count,
    polish_enabled,
    prepare_idea,
    valid_prepared,
)
from app.services.prompt_polish import PolishConfig, PolishResult, PolishUnavailable
from app.services.prompt_polish import PolishInterrupted
from app.services.video_templates import get_template, render_clips
import app.services.ai_video_fill as ai_video_fill
import app.tasks.ai_video_plan as ai_video_plan
import app.tasks.ai_video_prepare as ai_video_prepare

# SQLite compatibility for Postgres ARRAY/JSONB
@compiles(ARRAY, "sqlite")
def _compile_array(element, compiler, **kw):
    return "TEXT"


@compiles(JSONB, "sqlite")
def _compile_jsonb(element, compiler, **kw):
    return "TEXT"


test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)

# Strip Postgres server_defaults that SQLite cannot parse
_clips_col = VideoJob.__table__.columns["clips_done"]
_orig_clips = _clips_col.server_default
_clips_col.server_default = None

for _tbl in [
    TargetFanpage.__table__,
    VideoIdea.__table__,
    VideoJob.__table__,
    Settings.__table__,
]:
    _tbl.create(test_engine)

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
        ai_video_prompt_polish_enabled=False,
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


CFG = PolishConfig()


def test_prepare_accepts_direct_chatgpt_prompts_without_polishing(db):
    session, fanpage_ids = db
    fanpage = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fanpage)
    clips = [
        {"index": 1, "mode": "t2v", "prompt": "ChatGPT wrote the first clip."},
        {"index": 2, "mode": "i2v", "prompt": "ChatGPT wrote the second clip."},
    ]
    with patch("app.services.ai_video_prepare.fill_idea", return_value=({}, "Title", "Caption", clips, "chatgpt:main")), \
         patch("app.services.ai_video_prepare.polish_clips") as polish:
        assert prepare_idea(session, idea, fanpage, CFG) == "prepared"

    polish.assert_not_called()
    assert not idea.polish_attempts
    assert valid_prepared(idea)["clips"][0]["prompt_author"] == "chatgpt"
    assert "prompt_original" not in valid_prepared(idea)["clips"][0]


@pytest.mark.parametrize("chatgpt_available", [True, False])
def test_prepare_uses_flow_model_and_high_reasoning_for_clip_authoring(db, monkeypatch, chatgpt_available):
    session, fanpage_ids = db
    fanpage = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fanpage, template_key="health_3d_explainer", clips=2)
    template = get_template(idea.template_key)
    config = PolishConfig(chatgpt=SimpleNamespace(base_url="http://cli:8099", token="test"))
    answer = json.dumps({"variables": template.raw["example"]["variables"], "title": "Title", "caption": "Caption"})
    requests = []

    def post(url, *, json, headers, timeout):
        requests.append((url, json))
        if url.endswith("/v1/text"):
            text = answer if chatgpt_available else "invalid JSON"
            return SimpleNamespace(status_code=200, json=lambda: {"text": text, "gptcli": {"profile": "main"}})
        return SimpleNamespace(status_code=200, json=lambda: {"choices": [{"message": {"content": answer}}]})

    monkeypatch.setattr("app.services.prompt_polish.gptcli_text_unavailable_until", lambda: None)
    monkeypatch.setattr("app.services.prompt_polish.get_nine_router_config", lambda: SimpleNamespace(base_url="http://router/v1", api_key="test"))
    monkeypatch.setattr("app.services.codex_budget.codex_resting", lambda *_: False)
    monkeypatch.setattr("app.services.prompt_polish.httpx.post", post)
    monkeypatch.setattr("app.database.SessionLocal", TestSessionLocal)
    with patch("app.services.ai_video_prepare.polish_clips", side_effect=lambda clips, **_: PolishResult(ok=True, clips=clips)) as polish:
        assert prepare_idea(session, idea, fanpage, config) == "prepared"

    assert requests[0][1]["thinking"] == "high"
    assert f"Google Flow using model {template.model}" in requests[0][1]["prompt"]
    assert len(requests) == (1 if chatgpt_available else 2)
    assert polish.call_count == (0 if chatgpt_available else 1)
    if chatgpt_available:
        assert valid_prepared(idea)["account"] == "chatgpt:main"
    else:
        assert requests[1][1]["model"].startswith("cx/")


# ── Tests ──────────────────────────────────────────────────────────────────────

def test_1_prepare_idea_success(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="rear wing aerodynamics", clips=2)
    session.commit()

    orig_clips = [
        {"index": 1, "mode": "t2v", "prompt": "Prompt 1 original"},
        {"index": 2, "mode": "i2v", "prompt": "Prompt 2 original"},
    ]
    pol_clips = [
        {"index": 1, "mode": "t2v", "prompt": "Prompt 1 polished"},
        {"index": 2, "mode": "i2v", "prompt": "Prompt 2 polished"},
    ]
    fill_vars = {"part": "rear wing", "vehicle_preset": "f1"}
    with patch("app.services.ai_video_prepare.fill_idea", return_value=(fill_vars, "Polished Title", "Polished Caption", orig_clips, "gemini")), \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(
             ok=True,
             clips=pol_clips,
             changes=["smoothed motion"],
             voice_sentence="A calm voice sentence.",
             ambience_sentence="A calm ambience sentence.",
             attempts=1,
             account="acct-1",
             seconds=6.5,
         )):
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "prepared"
    session.refresh(idea)
    assert idea.status == "approved"  # unchanged
    assert idea.variables is None  # unchanged
    assert idea.polish_attempts == 1
    assert idea.polish_error is None
    assert idea.prepared_at is not None

    prep = idea.prepared
    assert isinstance(prep, dict)
    assert prep["version"] == PREPARED_VERSION
    assert prep["fingerprint"] == idea_fingerprint(idea)
    assert prep["clips_count"] == 2
    assert prep["polished"] is True
    assert prep["title"] == "Polished Title"
    assert prep["caption"] == "Polished Caption"
    assert prep["variables"] == fill_vars
    assert "cover" not in prep
    assert len(prep["clips"]) == 2
    assert prep["clips"][0]["prompt_original"] == "Prompt 1 original"
    assert prep["clips"][0]["prompt"] == "Prompt 1 polished"
    assert prep["clips"][1]["prompt_original"] == "Prompt 2 original"
    assert prep["clips"][1]["prompt"] == "Prompt 2 polished"


def test_2_polish_not_ok_retries_and_fails(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="turbo lag", clips=2)
    session.commit()

    orig_clips = [{"index": 1, "mode": "t2v", "prompt": "Orig"}]
    fill_return = ({"part": "turbo"}, "T", "C", orig_clips, "gemini")

    with patch("app.services.ai_video_prepare.fill_idea", return_value=fill_return), \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(ok=False, problems=["bad logic", "extra quote"])):

        # Round 1
        res1 = prepare_idea(session, idea, fp, CFG)
        assert res1 == "skipped"
        session.refresh(idea)
        assert idea.prepared is None
        assert idea.polish_error == "bad logic; extra quote"
        assert idea.polish_attempts == 1
        assert idea.prepared_at is not None
        assert idea.status == "approved"

        # Round 2
        res2 = prepare_idea(session, idea, fp, CFG)
        assert res2 == "skipped"
        session.refresh(idea)
        assert idea.polish_attempts == 2
        assert idea.prepared_at is not None
        assert idea.status == "approved"

        # Round 3
        res3 = prepare_idea(session, idea, fp, CFG)
        assert res3 == "failed"
        session.refresh(idea)
        assert idea.polish_attempts == 3
        assert idea.prepared_at is not None
        assert idea.status == "failed"
        assert idea.error.startswith("Prompt polish failed after 3 rounds:")
        assert "bad logic; extra quote" in idea.error


def test_render_fallback_for_timed_template(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, template_key="motorsport_tech_dive", topic="F1 carbon brakes", clips=1)
    session.commit()

    template = get_template("motorsport_tech_dive")
    fill_vars = dict(template.raw["example"]["variables"])
    fill_vars["livery"] = "graphite_violet"
    fill_vars["channel_name"] = "TEST"
    rendered = render_clips(template, fill_vars, 1)

    fill_return = (fill_vars, "Tech Dive Title", "Tech Dive Caption", rendered, "gemini")
    polish_problem = "clip 1: keep every timed-shot marker exactly and in order: ..."

    with patch("app.services.ai_video_prepare.fill_idea", return_value=fill_return), \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(ok=False, problems=[polish_problem])):
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "prepared"
    session.refresh(idea)
    assert idea.status == "approved"  # unchanged
    assert idea.polish_attempts == 1
    assert idea.polish_error == polish_problem
    assert idea.prepared_at is not None

    prep = idea.prepared
    assert isinstance(prep, dict)
    assert prep["version"] == PREPARED_VERSION
    assert prep["fingerprint"] == idea_fingerprint(idea)
    assert prep["template_key"] == "motorsport_tech_dive"
    assert prep["clips_count"] == 1
    assert prep["variables"] == fill_vars
    assert prep["title"] == "Tech Dive Title"
    assert prep["caption"] == "Tech Dive Caption"
    assert prep["provider"] == "gemini"
    assert prep["render_fallback"] is True
    assert prep["polished"] is False
    assert len(prep["clips"]) == 1
    assert prep["clips"][0]["prompt_original"] == rendered[0]["prompt"]
    assert prep["clips"][0]["prompt"] == rendered[0]["prompt"]
    assert prep["clips"][0]["voice_sentence"] is None
    assert prep["clips"][0]["ambience_sentence"] is None
    assert prep["clips"][0]["changes"] == []
    assert prep["clips"][0]["polish_problems"] == [polish_problem]

    assert valid_prepared(idea) is not None


def test_no_fallback_for_other_templates(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, template_key="motorsport_tech_explainer", topic="turbo lag", clips=2)
    session.commit()

    orig_clips = [{"index": 1, "mode": "t2v", "prompt": "Orig"}]
    fill_return = ({"part": "turbo"}, "T", "C", orig_clips, "gemini")
    polish_problem = "clip 1: keep every timed-shot marker exactly and in order: ..."

    with patch("app.services.ai_video_prepare.fill_idea", return_value=fill_return), \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(ok=False, problems=[polish_problem])):
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "skipped"
    session.refresh(idea)
    assert idea.prepared is None
    assert idea.polish_error == polish_problem
    assert valid_prepared(idea) is None
    assert idea.status == "approved"


def test_3_filler_value_error_fails_and_runtime_error_skips(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea_val = _idea(session, fp, topic="bad content", clips=2)
    idea_run = _idea(session, fp, topic="router down", clips=2)
    session.commit()

    # Case A: ValueError -> failed
    with patch("app.services.ai_video_prepare.fill_idea", side_effect=ValueError("invalid json from filler")):
        res = prepare_idea(session, idea_val, fp, CFG)
        assert res == "failed"
        session.refresh(idea_val)
        assert idea_val.status == "failed"
        assert "invalid json from filler" in idea_val.error

    # Case B: RuntimeError -> skipped, nothing changed
    with patch("app.services.ai_video_prepare.fill_idea", side_effect=RuntimeError("connection refused")):
        res = prepare_idea(session, idea_run, fp, CFG)
        assert res == "skipped"
        session.refresh(idea_run)
        assert idea_run.status == "approved"
        assert idea_run.error is None
        assert idea_run.polish_attempts == 0


def test_prepare_lease_renews_only_for_the_current_owner():
    stop = MagicMock()
    stop.wait.side_effect = [False, False]
    redis = MagicMock()
    redis.eval.side_effect = [1, 0]

    ai_video_prepare._renew_lock(redis, "worker-token", stop)

    for request in redis.eval.call_args_list:
        assert request.args == (
            ai_video_prepare.RENEW_LUA, 1, ai_video_prepare.LOCK_KEY,
            "worker-token", ai_video_prepare.LOCK_EXPIRE_S,
        )
    assert redis.eval.call_count == 2


def test_4_polish_unavailable_propagates_and_stops_task(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    i1 = _idea(session, fp, topic="first idea", clips=2)
    i2 = _idea(session, fp, topic="second idea", clips=2)
    session.commit()

    # Test propagation from prepare_idea
    with patch("app.services.ai_video_prepare.fill_idea", return_value=({}, "T", "C", [], "gemini")), \
         patch("app.services.ai_video_prepare.polish_clips", side_effect=PolishUnavailable("no_account_ready", "no accounts", retry_after_s=120)):
        with pytest.raises(PolishUnavailable) as exc_info:
            prepare_idea(session, i1, fp, CFG)
        assert exc_info.value.kind == "no_account_ready"
        assert exc_info.value.retry_after_s == 120

    # Test task stops after first unavailable idea
    i1_id = i1.id
    i2_id = i2.id
    with patch("app.tasks.ai_video_prepare.SessionLocal", TestSessionLocal), \
         patch("app.tasks.ai_video_prepare._redis") as mock_r, \
         patch("app.tasks.ai_video_prepare.get_polish_config", return_value=CFG), \
         patch("app.tasks.ai_video_prepare.project_can_generate", return_value=True), \
         patch("app.tasks.ai_video_prepare.prepare_idea", side_effect=PolishUnavailable("proxy_down", "down")) as mock_prep, \
         patch("app.tasks.ai_video_prepare.record_run") as mock_rec:

        mock_r.return_value.set.return_value = True
        mock_r.return_value.eval.return_value = 1

        ai_video_prepare.prepare_ai_video_ideas()

        assert mock_prep.call_count == 1
        mock_rec.assert_called_once_with(
            prepared=0,
            failed=0,
            unavailable="proxy_down",
            retry_after_s=None,
            detail="down",
        )

        check_s = TestSessionLocal()
        v1 = check_s.get(VideoIdea, i1_id)
        v2 = check_s.get(VideoIdea, i2_id)
        assert v1.prepared is None
        assert v2.prepared is None
        check_s.close()


def test_5_candidate_ideas_filtering_and_ordering(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_min_score=70, ai_video_prompt_polish_enabled=True)

    # 1. Approved idea -> candidate
    i1 = _idea(session, fp, topic="i1 approved", status="approved", score=80)
    # 2. Proposed with score >= min -> candidate
    i2 = _idea(session, fp, topic="i2 proposed high", status="proposed", score=75)
    # 3. Proposed with score < min -> excluded
    i3 = _idea(session, fp, topic="i3 proposed low", status="proposed", score=60)
    # 4. Valid prepared -> excluded
    i4 = _idea(session, fp, topic="i4 prepared", status="approved", score=95)
    i4.prepared = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(i4),
        "template_key": i4.template_key,
        "polished": True,
        "clips": [{"index": 1, "prompt": "P"}],
        "clips_count": 2,
    }
    # 5. Disallowed template -> excluded
    i5 = _idea(session, fp, topic="i5 disallowed", status="approved", score=90, template_key="disallowed_template")
    session.commit()

    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=["motorsport_tech_explainer"]):
        cands = candidate_ideas(session, fp)

    cand_ids = [c.id for c in cands]
    assert i1.id in cand_ids
    assert i2.id in cand_ids
    assert i3.id not in cand_ids
    assert i4.id not in cand_ids
    assert i5.id not in cand_ids

    # Score desc order: i1 (score 80) then i2 (score 75)
    assert cand_ids == [i1.id, i2.id]

    # When min_score is None, proposed is not candidate
    fp.ai_video_min_score = None
    session.commit()
    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=["motorsport_tech_explainer"]):
        cands_no_min = candidate_ideas(session, fp)
    assert [c.id for c in cands_no_min] == [i1.id]


def test_6_pick_run_ideas_round_robin_max_3(db):
    session, fanpage_ids = db
    fp1 = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    fp2 = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)

    fp1_i1 = _idea(session, fp1, topic="fp1-1", score=90)
    fp1_i2 = _idea(session, fp1, topic="fp1-2", score=80)
    fp1_i3 = _idea(session, fp1, topic="fp1-3", score=70)

    fp2_i1 = _idea(session, fp2, topic="fp2-1", score=85)
    fp2_i2 = _idea(session, fp2, topic="fp2-2", score=75)
    session.commit()

    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=[]):
        picked = pick_run_ideas(session, [fp2, fp1])  # passes in reverse id order

    assert MAX_IDEAS_PER_RUN == 3
    assert len(picked) == MAX_IDEAS_PER_RUN  # 3
    # Round-robin: fp1_i1, fp2_i1, fp1_i2
    assert picked[0] == (fp1, fp1_i1)
    assert picked[1] == (fp2, fp2_i1)
    assert picked[2] == (fp1, fp1_i2)


def test_pick_run_ideas_priority_capped_vs_quota(db):
    session, fanpage_ids = db
    fp1 = _fanpage(session, fanpage_ids, ai_video_daily_count=2, ai_video_prompt_polish_enabled=True)
    fp2 = _fanpage(session, fanpage_ids, ai_video_daily_count=2, ai_video_prompt_polish_enabled=True)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for idx in range(2):
        session.add(VideoJob(
            fanpage_id=fp1.id,
            template_key="motorsport_tech_explainer",
            title=f"Job {idx}",
            caption="Cap",
            model="veo2",
            aspect="9:16",
            clip_seconds=5,
            clips=[],
            credits_per_clip=10,
            credits_estimate=20,
            status="completed",
            created_at=now,
        ))

    fp1_i1 = _idea(session, fp1, topic="fp1-idea", score=95)
    fp2_i1 = _idea(session, fp2, topic="fp2-idea", score=90)
    session.commit()

    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=[]):
        picked = pick_run_ideas(session, [fp1, fp2])

    assert len(picked) == 2
    assert picked[0] == (fp2, fp2_i1)
    assert picked[1] == (fp1, fp1_i1)


def test_pick_run_ideas_priority_quota_with_prep_vs_without_prep(db):
    session, fanpage_ids = db
    fp1 = _fanpage(session, fanpage_ids, ai_video_daily_count=2, ai_video_prompt_polish_enabled=True)
    fp2 = _fanpage(session, fanpage_ids, ai_video_daily_count=2, ai_video_prompt_polish_enabled=True)

    fp1_prep = _idea(session, fp1, topic="fp1-prep", status="approved", score=95)
    fp1_prep.prepared = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(fp1_prep),
        "template_key": fp1_prep.template_key,
        "clips_count": 2,
        "polished": True,
        "clips": [{"index": 1, "prompt": "P"}],
    }
    fp1_i2 = _idea(session, fp1, topic="fp1-cand", status="approved", score=80)

    fp2_i1 = _idea(session, fp2, topic="fp2-cand", status="approved", score=90)
    session.commit()

    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=[]):
        picked = pick_run_ideas(session, [fp1, fp2])

    assert picked[0] == (fp2, fp2_i1)
    assert picked[1] == (fp1, fp1_i2)


def test_beat_schedule_prepare_ai_video_ideas():
    from app.tasks.celery_app import celery_app
    entry = celery_app.conf.beat_schedule["prepare-ai-video-ideas"]
    assert entry["schedule"] == 120
    assert entry["options"]["expires"] == 110


def test_7_valid_prepared_validation(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids)
    idea = _idea(session, fp, topic="original topic", title="Original Title")
    session.commit()

    idea.prepared = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "polished": True,
        "clips": [{"index": 1, "prompt": "P"}],
    }

    assert valid_prepared(idea) is not None

    # Fingerprint change (title edited) -> None
    idea.title = "Modified Title"
    assert valid_prepared(idea) is None
    idea.title = "Original Title"
    assert valid_prepared(idea) is not None

    # Version mismatch -> None
    idea.prepared["version"] = 999
    assert valid_prepared(idea) is None
    idea.prepared["version"] = PREPARED_VERSION

    # Not polished -> None
    idea.prepared["polished"] = False
    assert valid_prepared(idea) is None
    idea.prepared["polished"] = True

    # Empty clips -> None
    idea.prepared["clips"] = []
    assert valid_prepared(idea) is None


def test_8_plan_ai_videos_switch_on(db, monkeypatch):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True, ai_video_clips=2)
    idea_prep = _idea(session, fp, topic="ground effect", clips=2)
    session.commit()

    fp_id = fp.id
    idea_prep_id = idea_prep.id

    # Sub-case A: Idea with valid_prepared -> job created with prepared prompts
    prep_data = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea_prep),
        "template_key": idea_prep.template_key,
        "clips_count": 2,
        "variables": {"part": "venturi tunnels"},
        "title": "Ground Effect Genius",
        "caption": "How venturi tunnels work. #F1",
        "polished": True,
        "clips": [
            {"index": 1, "mode": "t2v", "prompt": "Polished clip 1"},
            {"index": 2, "mode": "i2v", "prompt": "Polished clip 2"},
        ],
    }
    idea_prep.prepared = prep_data
    session.commit()

    monkeypatch.setattr(ai_video_plan, "SessionLocal", TestSessionLocal)
    with patch("app.tasks.ai_video_plan.project_can_generate", return_value=True), \
         patch("app.tasks.ai_video_plan.prepare_cover") as mock_cover:
        ai_video_plan.plan_ai_videos.run()

    check_s = TestSessionLocal()
    job = check_s.query(VideoJob).filter(VideoJob.fanpage_id == fp_id).first()
    assert job is not None
    assert job.title == "Ground Effect Genius"
    assert job.caption == "How venturi tunnels work. #F1"
    assert job.clips == prep_data["clips"]
    stored_prep = check_s.get(VideoIdea, idea_prep_id)
    assert stored_prep.status == "queued"
    assert stored_prep.variables == prep_data["variables"]
    assert stored_prep.error is None
    mock_cover.assert_called_once()

    # Clean up job for sub-case B
    check_s.delete(job)
    check_s.commit()
    check_s.close()

    # Sub-case B: Unprepared approved idea only -> no job created
    idea_unprep = _idea(session, fp, topic="unprepared idea", clips=2)
    idea_unprep_id = idea_unprep.id
    session.commit()

    with patch("app.tasks.ai_video_plan.project_can_generate", return_value=True):
        ai_video_plan.plan_ai_videos.run()

    check_s2 = TestSessionLocal()
    assert check_s2.query(VideoJob).filter(VideoJob.idea_id == idea_unprep_id).count() == 0

    # Sub-case C: Prepared clips_count != today's clip count -> no job created
    idea_unprep_stored = check_s2.get(VideoIdea, idea_unprep_id)
    idea_unprep_stored.prepared = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea_unprep_stored),
        "template_key": idea_unprep_stored.template_key,
        "clips_count": 5,  # fitted will be 2
        "variables": {"part": "diffuser"},
        "title": "Diffuser Tech",
        "caption": "Diffuser details.",
        "polished": True,
        "clips": [{"index": 1, "mode": "t2v", "prompt": "P"}],
    }
    check_s2.commit()

    with patch("app.tasks.ai_video_plan.project_can_generate", return_value=True):
        ai_video_plan.plan_ai_videos.run()

    check_s3 = TestSessionLocal()
    assert check_s3.query(VideoJob).filter(VideoJob.idea_id == idea_unprep_id).count() == 0
    check_s2.close()
    check_s3.close()


def test_9_plan_ai_videos_switch_off_calls_filler(db, monkeypatch):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=False, ai_video_clips=2)
    fp_id = fp.id
    idea = _idea(session, fp, topic="active suspension", clips=2)
    idea_id = idea.id
    session.commit()

    filler_return = (
        {"part": "hydraulics"},
        "Active Suspension Title",
        "Active Suspension Caption",
        [{"index": 1, "mode": "t2v", "prompt": "Unpolished Prompt"}],
        "gemini",
    )

    monkeypatch.setattr(ai_video_plan, "SessionLocal", TestSessionLocal)
    with patch("app.tasks.ai_video_plan.project_can_generate", return_value=True), \
         patch("app.tasks.ai_video_plan.fill_idea", return_value=filler_return) as mock_fill, \
         patch("app.tasks.ai_video_plan.prepare_cover"):
        ai_video_plan.plan_ai_videos.run()

    assert mock_fill.call_count == 1
    check_s = TestSessionLocal()
    job = check_s.query(VideoJob).filter(VideoJob.fanpage_id == fp_id).first()
    assert job is not None
    assert job.title == "Active Suspension Title"
    assert job.clips == [{"index": 1, "mode": "t2v", "prompt": "Unpolished Prompt"}]
    check_s.close()


def test_10_pick_livery_skips_prepared_idea_livery(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids)
    idea = _idea(session, fp, topic="livery test")
    idea.prepared = {
        "version": PREPARED_VERSION,
        "variables": {"livery": "scarlet"},
    }
    idea.prepared_at = datetime.now(timezone.utc).replace(tzinfo=None)
    session.commit()

    template = MagicMock()
    with patch("app.services.ai_video_fill.niche_liveries", return_value=["scarlet", "papaya"]):
        picked = ai_video_fill.pick_livery(session, fp.id, template)

    assert picked == "papaya"


def test_11_prepare_idea_stores_no_cover_key_and_makes_one_polish_call(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="no argon cover", clips=2)
    session.commit()

    orig_clips = [{"index": 1, "mode": "t2v", "prompt": "P1"}]
    pol_clips = [{"index": 1, "mode": "t2v", "prompt": "P1 pol"}]
    with patch("app.services.ai_video_prepare.fill_idea", return_value=({}, "T", "C", orig_clips, "gemini")), \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(ok=True, clips=pol_clips)) as mock_clips:
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "prepared"
    mock_clips.assert_called_once()
    session.refresh(idea)
    assert idea.prepared is not None
    assert "cover" not in idea.prepared


def test_14_candidate_ideas_skip_recently_failed(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    i1 = _idea(session, fp, topic="recent fail", status="approved", score=80)
    i1.polish_error = "bad prompt"
    i1.prepared_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)

    i2 = _idea(session, fp, topic="old fail", status="approved", score=75)
    i2.polish_error = "bad prompt"
    i2.prepared_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=70)

    session.commit()

    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=["motorsport_tech_explainer"]):
        cands = candidate_ideas(session, fp)

    cand_ids = [c.id for c in cands]
    assert i1.id not in cand_ids
    assert i2.id in cand_ids


def test_15_candidate_ideas_prepared_ahead_cap(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_daily_count=1, ai_video_prompt_polish_enabled=True)
    # ahead target = max(2, 1) = 2
    i1 = _idea(session, fp, topic="prepared 1", status="approved")
    i1.prepared = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(i1),
        "template_key": i1.template_key,
        "polished": True,
        "clips": [{"index": 1, "prompt": "P"}],
        "clips_count": 2,
    }
    i2 = _idea(session, fp, topic="prepared 2", status="approved")
    i2.prepared = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(i2),
        "template_key": i2.template_key,
        "polished": True,
        "clips": [{"index": 1, "prompt": "P"}],
        "clips_count": 2,
    }
    i3 = _idea(session, fp, topic="unprepared candidate", status="approved")
    session.commit()

    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=["motorsport_tech_explainer"]):
        assert candidate_ideas(session, fp) == []

    # If only 1 idea is prepared (less than ahead_target=2), i3 is returned
    i2.prepared = None
    session.commit()
    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=["motorsport_tech_explainer"]):
        cands = candidate_ideas(session, fp)
        assert [c.id for c in cands] == [i2.id, i3.id]


def test_16_plan_ai_videos_prepared_cover(db, monkeypatch):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True, ai_video_clips=2)
    idea = _idea(session, fp, topic="ground effect", clips=2)
    session.commit()

    cover_data = {
        "lines": ["HOW VENTURI", "TUNNELS WORK?"],
        "highlight": [1],
        "scene": "A scene",
        "image_prompt": "An image prompt",
        "by": "argon",
    }
    prep_data = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "clips_count": 2,
        "variables": {"part": "venturi tunnels"},
        "title": "Ground Effect Genius",
        "caption": "How venturi tunnels work. #F1",
        "polished": True,
        "clips": [
            {"index": 1, "mode": "t2v", "prompt": "Polished clip 1"},
            {"index": 2, "mode": "i2v", "prompt": "Polished clip 2"},
        ],
        "cover": cover_data,
    }
    idea.prepared = prep_data
    session.commit()

    monkeypatch.setattr(ai_video_plan, "SessionLocal", TestSessionLocal)
    with patch("app.tasks.ai_video_plan.project_can_generate", return_value=True), \
         patch("app.tasks.ai_video_plan.prepare_cover") as mock_prepare_cover:
        ai_video_plan.plan_ai_videos.run()

    mock_prepare_cover.assert_not_called()
    check_s = TestSessionLocal()
    job = check_s.query(VideoJob).filter(VideoJob.fanpage_id == fp.id).first()
    assert job is not None
    assert job.cover_lines == cover_data["lines"]
    assert job.cover_highlight == cover_data["highlight"]
    assert job.cover_prompt == cover_data["image_prompt"]
    check_s.close()


def test_17_plan_ai_videos_switch_on_unexpected_error_continues(db, monkeypatch):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True, ai_video_clips=2)
    idea = _idea(session, fp, topic="error idea", clips=2)
    session.commit()

    prep_data = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "clips_count": 2,
        "variables": {"part": "part"},
        "title": "Title",
        "caption": "Caption",
        "polished": True,
        "clips": [
            {"index": 1, "mode": "t2v", "prompt": "P1"},
            {"index": 2, "mode": "i2v", "prompt": "P2"},
        ],
    }
    idea.prepared = prep_data
    session.commit()

    monkeypatch.setattr(ai_video_plan, "SessionLocal", TestSessionLocal)
    with patch("app.tasks.ai_video_plan.project_can_generate", return_value=True), \
         patch("app.tasks.ai_video_plan._create_and_commit_job", side_effect=RuntimeError("unexpected DB fail")), \
         patch("app.tasks.ai_video_plan.logger.warning") as mock_warn:
        ai_video_plan.plan_ai_videos.run()

    check_s = TestSessionLocal()
    stored_idea = check_s.get(VideoIdea, idea.id)
    assert stored_idea.status == "approved"
    assert stored_idea.error != "LLM unavailable, will retry: RuntimeError: unexpected DB fail"
    mock_warn.assert_called()
    assert any("AI video planning failed for idea" in str(arg) for call in mock_warn.call_args_list for arg in call[0])
    check_s.close()


def test_candidate_ideas_reprepare_when_clip_count_changed(db):
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_daily_count=2, ai_video_clips=2, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="pit stop aerodynamics", status="approved")
    # Initially prepared with clips_count=2
    idea.prepared = {
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "polished": True,
        "clips": [{"index": 1, "prompt": "P1"}, {"index": 2, "prompt": "P2"}],
        "clips_count": 2,
    }
    session.commit()

    with patch("app.services.ai_video_prepare.allowed_video_templates", return_value=["motorsport_tech_explainer"]):
        # Matching clip count -> not a candidate
        assert candidate_ideas(session, fp) == []

        # Fanpage clip setting changes to 3
        fp.ai_video_clips = 3
        session.commit()

        # clips_count (2) != planned_clip_count (3) -> candidate again!
        cands = candidate_ideas(session, fp)
        assert [c.id for c in cands] == [idea.id]


# ── TASK-R: draft store / resume / stale / valid_prepared tests ──────────────


def test_r1_interruption_stores_draft_and_reraises(db):
    """(a) PolishInterrupted stores a draft, does not change polish_attempts, re-raises."""
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="interrupted topic", clips=2)
    session.commit()

    orig_clips = [
        {"index": 1, "mode": "t2v", "prompt": "Prompt 1"},
        {"index": 2, "mode": "i2v", "prompt": "Prompt 2"},
    ]
    rendered = orig_clips
    fill_return = ({"part": "wing"}, "Title", "Caption", rendered, "gemini")

    exc = PolishInterrupted(
        "no_account_ready", "no accounts", retry_after_s=300,
        answer="argon answer text", problems=["clip 1: motion missing", "clip 2: vague colour"],
        attempts_used=1, account="acct-1", seconds=8.5,
    )

    with patch("app.services.ai_video_prepare.fill_idea", return_value=fill_return), \
         patch("app.services.ai_video_prepare.polish_clips", side_effect=exc):
        with pytest.raises(PolishInterrupted):
            prepare_idea(session, idea, fp, CFG)

    session.refresh(idea)
    # polish_attempts NOT incremented
    assert idea.polish_attempts == 0 or idea.polish_attempts is None
    # prepared_at NOT set
    # Draft stored
    prep = idea.prepared
    assert isinstance(prep, dict)
    assert prep["draft"] is True
    assert prep["version"] == PREPARED_VERSION
    assert prep["fingerprint"] == idea_fingerprint(idea)
    assert prep["template_key"] == idea.template_key
    assert prep["clips_count"] == 2
    assert prep["variables"] == {"part": "wing"}
    assert prep["title"] == "Title"
    assert prep["caption"] == "Caption"
    assert prep["rendered"] == rendered
    assert prep["answer"] == "argon answer text"
    assert prep["problems"] == ["clip 1: motion missing", "clip 2: vague colour"]
    assert prep["attempts_used"] == 1
    assert prep["account"] == "acct-1"
    assert prep["seconds"] == 8.5
    assert "saved_at" in prep


def test_r2_resume_from_valid_draft_skips_filler(db):
    """(b) next prepare_idea with a valid draft skips filler and passes resume."""
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="resume topic", clips=2)
    session.commit()

    rendered = [
        {"index": 1, "mode": "t2v", "prompt": "P1"},
        {"index": 2, "mode": "i2v", "prompt": "P2"},
    ]
    pol_clips = [
        {"index": 1, "mode": "t2v", "prompt": "P1 polished"},
        {"index": 2, "mode": "i2v", "prompt": "P2 polished"},
    ]
    now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    draft = {
        "draft": True,
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "clips_count": 2,
        "variables": {"part": "wing"},
        "title": "T",
        "caption": "C",
        "provider": "gemini",
        "rendered": rendered,
        "answer": "prev answer",
        "problems": ["clip 1: bad"],
        "attempts_used": 1,
        "account": "acct-1",
        "seconds": 5.0,
        "saved_at": now_iso,
    }
    idea.prepared = draft
    session.commit()

    with patch("app.services.ai_video_prepare.fill_idea") as mock_fill, \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(
             ok=True, clips=pol_clips, changes=["fixed"], voice_sentence="v", ambience_sentence="a",
             attempts=2, account="acct-2", seconds=4.0,
         )) as mock_polish:
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "prepared"
    mock_fill.assert_not_called()
    # polish_clips was called with resume
    call_kwargs = mock_polish.call_args
    assert call_kwargs[1]["resume"] == {"answer": "prev answer", "problems": ["clip 1: bad"], "attempts_used": 1}
    session.refresh(idea)
    assert idea.prepared["polished"] is True
    assert "draft" not in idea.prepared


def test_r3_stale_draft_ignored(db):
    """(c) draft older than 6h or with wrong fingerprint/clip count -> filler runs."""
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="stale draft topic", clips=2)
    session.commit()

    old_time = (datetime.now(timezone.utc) - timedelta(hours=7)).replace(tzinfo=None).isoformat()
    draft = {
        "draft": True,
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "clips_count": 2,
        "variables": {"part": "wing"},
        "title": "T",
        "caption": "C",
        "provider": "gemini",
        "rendered": [{"index": 1, "mode": "t2v", "prompt": "P1"}],
        "answer": "old answer",
        "problems": ["old problem"],
        "attempts_used": 1,
        "account": "acct-1",
        "seconds": 5.0,
        "saved_at": old_time,
    }
    idea.prepared = draft
    session.commit()

    orig_clips = [{"index": 1, "mode": "t2v", "prompt": "P1"}, {"index": 2, "mode": "i2v", "prompt": "P2"}]
    with patch("app.services.ai_video_prepare.fill_idea",
               return_value=({"part": "wing"}, "T", "C", orig_clips, "gemini")) as mock_fill, \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(
             ok=True, clips=orig_clips, changes=["ok"], voice_sentence="v", ambience_sentence="a",
             attempts=1, account="a1", seconds=3.0,
         )):
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "prepared"
    mock_fill.assert_called_once()  # filler ran because draft was stale

    # Also test wrong fingerprint
    idea2 = _idea(session, fp, topic="fingerprint mismatch", clips=2)
    session.commit()
    draft2 = dict(draft)
    draft2["fingerprint"] = "wrong_fingerprint_hash_value_xx"
    draft2["saved_at"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    idea2.prepared = draft2
    session.commit()

    with patch("app.services.ai_video_prepare.fill_idea",
               return_value=({"part": "wing"}, "T", "C", orig_clips, "gemini")) as mock_fill2, \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(
             ok=True, clips=orig_clips, changes=["ok"], voice_sentence="v", ambience_sentence="a",
             attempts=1, account="a1", seconds=3.0,
         )):
        outcome2 = prepare_idea(session, idea2, fp, CFG)

    assert outcome2 == "prepared"
    mock_fill2.assert_called_once()  # filler ran because fingerprint wrong

    # Also test wrong clips_count
    idea3 = _idea(session, fp, topic="clip count mismatch", clips=2)
    session.commit()
    draft3 = dict(draft)
    draft3["fingerprint"] = idea_fingerprint(idea3)
    draft3["clips_count"] = 99
    draft3["saved_at"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    idea3.prepared = draft3
    session.commit()

    with patch("app.services.ai_video_prepare.fill_idea",
               return_value=({"part": "wing"}, "T", "C", orig_clips, "gemini")) as mock_fill3, \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(
             ok=True, clips=orig_clips, changes=["ok"], voice_sentence="v", ambience_sentence="a",
             attempts=1, account="a1", seconds=3.0,
         )):
        outcome3 = prepare_idea(session, idea3, fp, CFG)

    assert outcome3 == "prepared"
    mock_fill3.assert_called_once()  # filler ran because clips_count wrong


def test_r4_valid_prepared_returns_none_for_draft(db):
    """(d) valid_prepared returns None for a draft."""
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids)
    idea = _idea(session, fp, topic="draft valid check")
    session.commit()

    draft = {
        "draft": True,
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "clips_count": 2,
        "variables": {"part": "wing"},
        "title": "T",
        "caption": "C",
        "provider": "gemini",
        "rendered": [{"index": 1, "mode": "t2v", "prompt": "P1"}],
        "answer": "answer",
        "problems": ["problem"],
        "attempts_used": 1,
        "account": "acct-1",
        "seconds": 5.0,
        "saved_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
    }
    idea.prepared = draft
    session.commit()

    assert valid_prepared(idea) is None


def test_r5_successful_resumed_round_replaces_draft(db):
    """(e) a successful resumed round replaces the draft with the normal prepared payload."""
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="resume success", clips=2)
    session.commit()

    rendered = [
        {"index": 1, "mode": "t2v", "prompt": "P1"},
        {"index": 2, "mode": "i2v", "prompt": "P2"},
    ]
    pol_clips = [
        {"index": 1, "mode": "t2v", "prompt": "P1 pol"},
        {"index": 2, "mode": "i2v", "prompt": "P2 pol"},
    ]
    now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    draft = {
        "draft": True,
        "version": PREPARED_VERSION,
        "fingerprint": idea_fingerprint(idea),
        "template_key": idea.template_key,
        "clips_count": 2,
        "variables": {"part": "wing"},
        "title": "T",
        "caption": "C",
        "provider": "gemini",
        "rendered": rendered,
        "answer": "prev answer",
        "problems": ["clip 1: bad"],
        "attempts_used": 1,
        "account": "acct-1",
        "seconds": 5.0,
        "saved_at": now_iso,
    }
    idea.prepared = draft
    session.commit()

    with patch("app.services.ai_video_prepare.fill_idea") as mock_fill, \
         patch("app.services.ai_video_prepare.polish_clips", return_value=PolishResult(
             ok=True, clips=pol_clips, changes=["fixed"],
             voice_sentence="voice", ambience_sentence="ambience",
             attempts=2, account="acct-2", seconds=4.0,
         )):
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "prepared"
    mock_fill.assert_not_called()
    session.refresh(idea)
    prep = idea.prepared
    assert prep["polished"] is True
    assert "draft" not in prep
    assert prep["clips"][0]["prompt"] == "P1 pol"
    assert prep["clips"][0]["prompt_original"] == "P1"



def test_prepare_idea_ends_the_read_transaction_before_the_polish_call(db):
    # Incident 2026-10-24: a polish call held an idle-in-transaction connection
    # for hours; the next migration's ALTER waited on it and stalled the whole app.
    session, fanpage_ids = db
    fp = _fanpage(session, fanpage_ids, ai_video_prompt_polish_enabled=True)
    idea = _idea(session, fp, topic="brake cooling", clips=1)
    session.commit()

    rendered = [{"index": 1, "mode": "t2v", "prompt": "Prompt 1"}]

    def filler(db_, *_args, **_kwargs):
        db_.query(VideoIdea).count()  # the filler reads, which opens a transaction
        return {"part": "brakes"}, "Title", "Caption", rendered, "gemini"

    seen = {}

    def polish(*_args, **_kwargs):
        seen["in_transaction"] = session.in_transaction()
        return PolishResult(ok=True, clips=[{"index": 1, "mode": "t2v", "prompt": "Polished"}])

    with patch("app.services.ai_video_prepare.fill_idea", side_effect=filler), \
         patch("app.services.ai_video_prepare.polish_clips", side_effect=polish):
        outcome = prepare_idea(session, idea, fp, CFG)

    assert outcome == "prepared"
    assert seen["in_transaction"] is False
