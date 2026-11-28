"""Tests for clip check engine: account error fast stop, Codex vision path, and engine fallback."""

from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest

import app.services.design_images as di
from app.services.ai_errors import VisionAccountError
from app.services.ai_video_clip_qc import (
    CHECK_ENGINES,
    CODEX_CHECK_MODELS,
    logic_check,
    logic_check_with_engine,
)
from app.services.vision_retry import run_vision_check


class _FakeCompletions:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def create(self, **kwargs):
        self.calls += 1
        item = self.script.pop(0) if self.script else RuntimeError("no more answers")
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=item))])


def _patch_vision_chat(monkeypatch, script, models=("m1", "m2")):
    fake = _FakeCompletions(script)
    client = SimpleNamespace(chat=SimpleNamespace(completions=fake))
    import openai
    monkeypatch.setattr(openai, "OpenAI", lambda **kw: client)
    monkeypatch.setattr(di, "_vision_models", lambda **kwargs: list(models))
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(base_url="http://x", api_key="k"))
    monkeypatch.setattr("app.services.ai_caption.log_ai_copy_event", lambda **kw: None)
    monkeypatch.setattr("app.services.vision_breaker.is_open", lambda: False)
    monkeypatch.setattr("app.services.vision_breaker.record_success", lambda: None)
    monkeypatch.setattr("app.services.vision_breaker.record_failure", lambda: None)
    sleeps = []
    monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))
    return fake, sleeps


# 1. _vision_chat with account error raises VisionAccountError after exactly 1 model call
def test_vision_chat_account_error_stops_after_one_call(monkeypatch):
    err = RuntimeError(
        "Error code: 503 - [antigravity/gemini-3.8-flash-low] [403]: This service has been disabled "
        "in this account for violation of Terms of Service"
    )
    fake, sleeps = _patch_vision_chat(monkeypatch, [err, "ok"], models=("m1", "m2"))

    with pytest.raises(VisionAccountError) as exc_info:
        di._vision_chat([{"type": "text", "text": "hi"}])

    assert "disabled in this account" in str(exc_info.value)
    assert fake.calls == 1
    assert sleeps == []


# 2. _vision_chat with capacity error continues to second model and succeeds
def test_vision_chat_capacity_error_continues_to_next_model(monkeypatch):
    err = RuntimeError("No capacity available for model gemini-3.8-flash-medium")
    fake, sleeps = _patch_vision_chat(monkeypatch, [err, "valid response"], models=("m1", "m2"))

    res = di._vision_chat([{"type": "text", "text": "hi"}])
    assert res == "valid response"
    assert fake.calls == 2


# 3. run_vision_check re-raises VisionAccountError immediately without sleep or retry
def test_run_vision_check_re_raises_vision_account_error_without_retry():
    sleep_mock = MagicMock()
    fn = MagicMock(side_effect=VisionAccountError("account suspended"))

    with pytest.raises(VisionAccountError):
        run_vision_check(fn, sleep=sleep_mock)

    assert fn.call_count == 1
    sleep_mock.assert_not_called()


# 4. logic_check_with_engine(engine="codex") succeeds with 200 response -> ([], "codex")
def test_logic_check_with_engine_codex_success(monkeypatch):
    monkeypatch.setattr("app.services.ai_video_clip_qc._logic_content", lambda *a, **k: [{"type": "text", "text": "x"}])
    monkeypatch.setattr("app.services.codex_budget.codex_resting", lambda *a, **k: False)
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(base_url="http://x", api_key="k"))
    monkeypatch.setattr("app.services.ai_caption.log_ai_copy_event", lambda **kw: None)

    fake_resp = MagicMock(status_code=200, text='{"choices":[{"message":{"content":"{\\"issues\\":[]}"}}]}')
    fake_resp.json.return_value = {"choices": [{"message": {"content": '{"issues":[]}'}}]}
    http_post = MagicMock(return_value=fake_resp)

    issues, engine_used = logic_check_with_engine("dummy.mp4", "prompt", None, engine="codex", http_post=http_post)
    assert issues == []
    assert engine_used == "codex"
    assert http_post.call_count == 1


# 5. engine="codex", http_post returns 403 PERMISSION_DENIED -> falls back to antigravity, http_post called once
def test_logic_check_with_engine_codex_permission_denied_falls_back_to_antigravity(monkeypatch):
    monkeypatch.setattr("app.services.ai_video_clip_qc._logic_content", lambda *a, **k: [{"type": "text", "text": "x"}])
    monkeypatch.setattr("app.services.codex_budget.codex_resting", lambda *a, **k: False)
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(base_url="http://x", api_key="k"))
    monkeypatch.setattr("app.services.ai_caption.log_ai_copy_event", lambda **kw: None)
    monkeypatch.setattr("app.services.design_images._vision_chat", lambda *a, **k: '{"issues":[]}')

    fake_resp = MagicMock(status_code=403, text='{"error":"PERMISSION_DENIED"}')
    http_post = MagicMock(return_value=fake_resp)

    issues, engine_used = logic_check_with_engine("dummy.mp4", "prompt", None, engine="codex", http_post=http_post)
    assert issues == []
    assert engine_used == "antigravity"
    assert http_post.call_count == 1


# 6. engine="antigravity", _vision_chat raises VisionAccountError -> codex succeeds -> (issues, "codex")
def test_logic_check_with_engine_antigravity_account_error_falls_back_to_codex(monkeypatch):
    monkeypatch.setattr("app.services.ai_video_clip_qc._logic_content", lambda *a, **k: [{"type": "text", "text": "x"}])
    monkeypatch.setattr("app.services.codex_budget.codex_resting", lambda *a, **k: False)
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(base_url="http://x", api_key="k"))
    monkeypatch.setattr("app.services.ai_caption.log_ai_copy_event", lambda **kw: None)

    def failing_vision(*a, **k):
        assert k["allow_codex_fallback"] is False
        raise VisionAccountError("antigravity account banned")

    monkeypatch.setattr("app.services.design_images._vision_chat", failing_vision)

    reported_issues = [{"problem": "vehicle reversed", "severity": "major"}]
    fake_resp = MagicMock(status_code=200, text='{"choices":[{"message":{"content":"{\\"issues\\":[{\\"problem\\":\\"vehicle reversed\\",\\"severity\\":\\"major\\"}]}"}}]}')
    fake_resp.json.return_value = {"choices": [{"message": {"content": '{"issues":[{"problem":"vehicle reversed","severity":"major"}]}'}}]}
    http_post = MagicMock(return_value=fake_resp)

    issues, engine_used = logic_check_with_engine("dummy.mp4", "prompt", None, engine="antigravity", http_post=http_post)
    assert issues == reported_issues
    assert engine_used == "codex"
    assert http_post.call_count == 1
    assert http_post.call_args.kwargs["json"]["model"] == "cx/gpt-6-luna"


# 7. Both engines fail -> raises last exception
def test_logic_check_with_engine_both_fail_raises(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.setattr("app.services.ai_video_clip_qc._logic_content", lambda *a, **k: [{"type": "text", "text": "x"}])
    monkeypatch.setattr("app.services.codex_budget.codex_resting", lambda *a, **k: False)
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(base_url="http://x", api_key="k"))
    monkeypatch.setattr("app.services.ai_caption.log_ai_copy_event", lambda **kw: None)

    monkeypatch.setattr("app.services.design_images._vision_chat", MagicMock(side_effect=RuntimeError("antigravity failed")))
    http_post = MagicMock(side_effect=RuntimeError("codex failed"))

    with pytest.raises(RuntimeError, match="codex failed"):
        logic_check_with_engine("dummy.mp4", "prompt", None, engine="antigravity", http_post=http_post)


def test_logic_check_wrapper_returns_issues(monkeypatch):
    monkeypatch.setattr("app.services.ai_video_clip_qc._logic_content", lambda *a, **k: [{"type": "text", "text": "x"}])
    monkeypatch.setattr("app.services.design_images._vision_chat", lambda *a, **k: '{"issues":[]}')

    assert logic_check("dummy.mp4", "prompt", None) == []
