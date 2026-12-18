"""Tests for 15-minute model cooldown in model_health and its callers."""

import datetime
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services import ai_caption, design_images, model_health, radar_llm


class _FakeRedis:
    """Minimal dict-backed Redis stub supporting string + hash ops and TTL tracking."""

    def __init__(self):
        self._kv: dict[str, str] = {}
        self._hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}

    def get(self, key: str):
        return self._kv.get(key)

    def set(self, key: str, value: str, ex: int | None = None):
        self._kv[key] = value
        if ex is not None:
            self.ttls[key] = ex

    def hget(self, name: str, key: str):
        return self._hashes.get(name, {}).get(key)

    def hset(self, name: str, key: str, value: str):
        self._hashes.setdefault(name, {})[key] = value


class _StatusExc(Exception):
    def __init__(self, msg: str, status_code: int):
        super().__init__(msg)
        self.status_code = status_code


@pytest.fixture
def fake_redis(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(model_health, "_get_redis", lambda: r)
    return r


def test_429_sets_cooldown_and_marks_dead(fake_redis):
    assert model_health.note_failure("ag/x", RuntimeError("429 Too Many Requests")) is True
    key = "ai:model_cooldown:ag/x"
    assert key in fake_redis._kv
    assert fake_redis.ttls[key] == model_health.COOLDOWN_S == 900
    assert model_health.is_dead("ag/x") is True


def test_401_sets_cooldown_and_marks_dead(fake_redis):
    assert model_health.note_failure("ag/x", _StatusExc("Unauthorized", 401)) is True
    assert "ai:model_cooldown:ag/x" in fake_redis._kv
    assert fake_redis.ttls["ai:model_cooldown:ag/x"] == 900
    assert model_health.is_dead("ag/x") is True


def test_not_found_sets_cooldown_and_marks_dead(fake_redis):
    assert model_health.note_failure("ag/x", RuntimeError("NOT_FOUND: entity missing")) is True
    assert "ai:model_cooldown:ag/x" in fake_redis._kv
    assert fake_redis.ttls["ai:model_cooldown:ag/x"] == 900
    assert model_health.is_dead("ag/x") is True


def test_400_bad_request_does_not_cooldown(fake_redis):
    assert model_health.note_failure("ag/x", RuntimeError("400 bad request")) is False
    assert "ai:model_cooldown:ag/x" not in fake_redis._kv
    assert model_health.is_dead("ag/x") is False


def test_cx_model_never_cooled_down(fake_redis):
    for err in (
        RuntimeError("429 rate limit"),
        _StatusExc("Unauthorized", 401),
        RuntimeError("NOT_FOUND"),
    ):
        assert model_health.note_failure("cx/gpt-6-luna", err) is False
    assert "ai:model_cooldown:cx/gpt-6-luna" not in fake_redis._kv
    assert model_health.is_dead("cx/gpt-6-luna") is False


def test_redis_error_on_get_redis_fails_open(monkeypatch):
    def _boom():
        raise ConnectionError("redis down")

    monkeypatch.setattr(model_health, "_get_redis", _boom)
    assert model_health.note_failure("ag/x", RuntimeError("429 rate limit")) is False
    assert model_health.is_dead("ag/x") is False


def test_cooldown_redis_error_falls_back_to_probe_hash(monkeypatch):
    r = _FakeRedis()
    now_iso = datetime.datetime.utcnow().isoformat()
    r.hset(
        model_health._REDIS_HASH,
        "ag/probed-dead",
        json.dumps({"status": "dead", "message": "not listed", "checked_at": now_iso}),
    )
    r.hset(
        model_health._REDIS_HASH,
        "ag/probed-ok",
        json.dumps({"status": "ok", "message": "pong", "checked_at": now_iso}),
    )

    def _get_raises(_key):
        raise RuntimeError("cooldown get failed")

    monkeypatch.setattr(r, "get", _get_raises)
    monkeypatch.setattr(model_health, "_get_redis", lambda: r)

    assert model_health.is_dead("ag/probed-dead") is True
    assert model_health.is_dead("ag/probed-ok") is False


def test_vision_models_skips_cooled_and_keeps_full_list_when_all_cooled(fake_redis, monkeypatch):
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(nine_router_vision_model="ag/gemini-3.8-flash-low"),
    )

    cooled = "ag/gemini-3.8-flash-low"
    assert model_health.note_failure(cooled, RuntimeError("429 quota")) is True

    models = design_images._vision_models(allow_codex_fallback=False)
    assert cooled not in models
    assert "ag/gemini-3.8-flash-medium" in models

    # Cool down every remaining non-cx vision model -> full list returned as safety net
    for m in list(models):
        assert model_health.note_failure(m, RuntimeError("NOT_FOUND")) is True

    all_cooled_models = design_images._vision_models(allow_codex_fallback=False)
    assert cooled in all_cooled_models
    assert len(all_cooled_models) == len(design_images._VISION_MODEL_FALLBACKS) - 1


def test_vision_chat_cools_failed_model_and_survives_note_failure_exception(fake_redis, monkeypatch):
    monkeypatch.setattr(
        "app.config.get_settings",
        lambda: SimpleNamespace(nine_router_vision_model="ag/gemini-3.8-flash-low"),
    )
    monkeypatch.setattr("app.services.vision_breaker.is_open", lambda: False)
    monkeypatch.setattr("app.services.vision_breaker.record_success", lambda: None)
    monkeypatch.setattr("app.services.vision_breaker.record_failure", lambda: None)
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", lambda **kw: None)
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="http://router.test/v1", api_key="k"),
    )

    create = MagicMock(
        side_effect=[
            RuntimeError("429 Too Many Requests"),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]),
        ]
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr("openai.OpenAI", lambda **kw: client)

    out = design_images._vision_chat([{"type": "text", "text": "hi"}], allow_codex_fallback=False)
    assert out == "ok"
    assert model_health.is_dead("ag/gemini-3.8-flash-low") is True

    # Even if note_failure itself raises, _vision_chat must not fail because of it
    monkeypatch.setattr(model_health, "note_failure", MagicMock(side_effect=RuntimeError("unexpected")))
    create.side_effect = [
        RuntimeError("400 bad request"),
        SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok2"))]),
    ]
    assert design_images._vision_chat([{"type": "text", "text": "hi"}], allow_codex_fallback=False) == "ok2"


def test_ai_caption_loop_cools_failed_model(fake_redis, monkeypatch):
    cfg = SimpleNamespace(
        enabled=True,
        model="FlashFast",
        discussion_model="FlashFast",
        base_url="http://router.test/v1",
        api_key="k",
    )
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: cfg)
    monkeypatch.setattr(ai_caption, "_router_enabled", lambda: True)

    calls = []

    def _fake_call_router(prompt, model=None):
        eff = model or cfg.model
        calls.append(eff)
        if eff == "FlashFast":
            raise RuntimeError("429 quota exceeded")
        return "caption ok"

    monkeypatch.setattr(ai_caption, "_call_router", _fake_call_router)

    text, provider = ai_caption.generate_caption("hello")
    assert (text, provider) == ("caption ok", "router")
    assert model_health.is_dead("FlashFast") is True

    # Next call skips FlashFast while in cooldown
    calls.clear()
    text2, _ = ai_caption.generate_caption("hello")
    assert text2 == "caption ok"
    assert "FlashFast" not in calls


def test_radar_llm_loop_cools_failed_model(fake_redis, monkeypatch):
    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(enabled=True, model="FlashFast", discussion_model="FlashFast"),
    )

    def _fake_call_model(prompt, model):
        if model == "ag/m1":
            raise RuntimeError("NOT_FOUND")
        return '{"same_story": true}'

    llm = radar_llm.RadarLlm(
        redis_client=None,
        call_model=_fake_call_model,
        models=["ag/m1", "ag/m2"],
    )
    assert llm.judge_same_story("a", "b") is True
    assert model_health.is_dead("ag/m1") is True
    assert model_health.is_dead("ag/m2") is False


def test_strong_model_gets_a_long_wait_and_rests_after_a_timeout(fake_redis, monkeypatch):
    """Owner 2026-12-19: wait longer for Hydrogen, but one card must not wait that long for every question."""
    import httpx
    import openai

    calls: list[tuple[str, float]] = []

    class _Client:
        def __init__(self, **_kw):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        def _create(self, *, model, timeout, **_kw):
            calls.append((model, timeout))
            if model == "gemini/strong":
                raise openai.APITimeoutError(request=httpx.Request("POST", "http://router"))
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))])

    monkeypatch.setattr(openai, "OpenAI", _Client)
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(base_url="http://router", api_key="k"))
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", lambda **_kw: None)
    monkeypatch.setattr(design_images, "_vision_models", lambda **_kw: ["cx/gpt-6-luna"])
    ask = lambda: design_images._vision_chat([], preferred_models=("gemini/strong", "cx/sol"))

    assert ask() == "ok"
    assert calls == [("gemini/strong", design_images.STRONG_VISION_TIMEOUT_S), ("cx/sol", 30.0)]
    assert fake_redis.ttls["ai:model_cooldown:gemini/strong"] == model_health.TIMEOUT_COOLDOWN_S

    calls.clear()
    assert ask() == "ok"
    assert calls == [("cx/sol", 30.0)]  # the resting model is skipped, the next one keeps the short wait
