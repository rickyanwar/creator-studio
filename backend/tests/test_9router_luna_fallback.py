from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import ai_caption, design_images, radar_llm, yt_highlights
from app.services.ai_errors import VisionAccountError


LUNA = "cx/gpt-6-luna"
GEMINI_MODELS = [
    "FlashFast",
    "ag/gemini-3.8-flash-medium",
    "ag/gemini-3.8-flash-low",
    "ag/gemini-3.8-flash-high",
]


@pytest.fixture
def router(monkeypatch):
    config = SimpleNamespace(
        enabled=True, model="FlashFast", discussion_model="FlashFast",
        base_url="http://unused/v1", api_key="test",
    )
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: config)
    monkeypatch.setattr("app.services.model_health.is_dead", lambda model: False)
    create = Mock()
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr("openai.OpenAI", lambda **kwargs: client)
    return create


def completion(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.mark.parametrize("primary_content", ["caption", " "])
def test_caption_uses_luna_only_after_gemini_fails(router, primary_content):
    router.side_effect = [completion(primary_content), *[TimeoutError()] * 3, completion("fallback caption")]

    expected = "caption" if primary_content.strip() else "fallback caption"
    assert ai_caption.generate_caption("caption prompt") == (expected, "router")
    expected_models = ["FlashFast"] if primary_content.strip() else [*GEMINI_MODELS, LUNA]
    assert [call.kwargs["model"] for call in router.call_args_list] == expected_models


@pytest.mark.parametrize("luna_reply", [completion("verified"), RuntimeError("Luna unavailable")])
def test_vision_tries_luna_on_gemini_account_error(router, monkeypatch, luna_reply):
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(nine_router_vision_model="FlashFast"))
    monkeypatch.setattr("app.services.vision_breaker.is_open", lambda: False)
    record_success = Mock()
    record_failure = Mock()
    event = Mock()
    monkeypatch.setattr("app.services.vision_breaker.record_success", record_success)
    monkeypatch.setattr("app.services.vision_breaker.record_failure", record_failure)
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", event)
    router.side_effect = [RuntimeError("Gemini [429] quota exceeded"), luna_reply]

    content = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}}]
    if isinstance(luna_reply, Exception):
        with pytest.raises(VisionAccountError, match="quota exceeded"):
            design_images._vision_chat(content)
        record_failure.assert_called_once_with()
        record_success.assert_not_called()
        assert event.call_args.kwargs["outcome"] == "failed"
    else:
        assert design_images._vision_chat(content) == "verified"
        record_success.assert_called_once_with()
        record_failure.assert_not_called()
        assert event.call_args.kwargs["final_provider"] == LUNA
        assert event.call_args.kwargs["outcome"] == "recovered"
    assert [call.kwargs["model"] for call in router.call_args_list] == ["FlashFast", LUNA]
    assert router.call_args.kwargs["messages"] == [{"role": "user", "content": content}]


def test_vision_can_select_gemini_only_for_separate_engine_routing(monkeypatch):
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(nine_router_vision_model="FlashFast"))
    monkeypatch.setattr("app.services.model_health.is_dead", lambda model: model != LUNA)

    assert design_images._vision_models() == [LUNA]
    assert design_images._vision_models(allow_codex_fallback=False) == [
        "FlashFast", "ag/gemini-3.8-flash-low", "ag/gemini-3.8-flash-medium", "ag/gemini-3.8-flash-high",
    ]


def test_radar_reserves_last_attempt_for_luna(router):
    router.side_effect = [TimeoutError(), TimeoutError(), completion('{"same_story":true}')]

    assert radar_llm.RadarLlm(redis_client=None).judge_same_story("first", "second") is True
    assert [call.kwargs["model"] for call in router.call_args_list] == [*GEMINI_MODELS[:2], LUNA]


def test_youtube_reserves_time_for_luna(monkeypatch):
    elapsed = 0.0
    attempts = []

    def call_router(prompt, model, *, timeout, temperature):
        nonlocal elapsed
        attempts.append((model, timeout))
        if model == LUNA:
            return "[]"
        elapsed += timeout
        raise TimeoutError("Gemini unavailable")

    monkeypatch.setattr(yt_highlights.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(ai_caption, "call_router_model", call_router)
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", Mock())

    rules = yt_highlights.ClipRules(count=1, min_s=10, max_s=30, min_score=5)
    assert yt_highlights.find_highlights("transcript prompt", [], 120.0, rules) == []
    assert [model for model, _ in attempts] == [*GEMINI_MODELS[:3], LUNA]
    assert sum(timeout for _, timeout in attempts) == yt_highlights._TOTAL_BUDGET_S
