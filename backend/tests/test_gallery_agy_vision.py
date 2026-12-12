"""Focused tests for strict AGY-only multimodal Gallery transport."""

import inspect
import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest
from PIL import Image

from app.services import ai_caption, design_images, gallery_labeler, nine_router, vision_breaker
from app.services.gallery_labeler import (
    LabelerError,
    LabelerUnavailable,
    gate_and_label_image,
    label_image,
)


@pytest.fixture
def sample_jpeg_bytes() -> bytes:
    img = Image.new("RGB", (200, 200), color=(120, 140, 160))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def sample_jpeg_path(tmp_path, sample_jpeg_bytes) -> str:
    p = tmp_path / "sample.jpg"
    p.write_bytes(sample_jpeg_bytes)
    return str(p)


def _install_wire_gateway(
    monkeypatch,
    *,
    status_handler,
    post_handler,
    base_url: str = "http://gw.internal:8097/v1",
    api_key: str = "super-secret-agy-token",
    model: str = "FlashFast",
):
    """Wire-level mock for GET /status and real openai.OpenAI POST /chat/completions."""
    monkeypatch.setattr(
        nine_router,
        "get_nine_router_config",
        lambda: SimpleNamespace(
            enabled=True,
            base_url=base_url,
            api_key=api_key,
            model=model,
            discussion_model=model,
        ),
    )

    wire_log: list[dict] = []
    openai_inits: list[dict] = []
    real_openai = openai.OpenAI

    class SpyOpenAI(real_openai):
        def __init__(self, **kwargs):
            openai_inits.append(dict(kwargs))
            super().__init__(**kwargs)

    monkeypatch.setattr(openai, "OpenAI", SpyOpenAI)

    def fake_send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and url.endswith("/status"):
            wire_log.append({
                "kind": "status",
                "method": request.method,
                "url": url,
                "headers": dict(request.headers),
            })
            resp = status_handler(request)
        elif request.method == "POST" and url.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            wire_log.append({
                "kind": "post",
                "method": request.method,
                "url": url,
                "headers": dict(request.headers),
                "body": body,
            })
            resp = post_handler(request, body)
        else:
            raise AssertionError(f"Unexpected HTTP call: {request.method} {url}")
        if getattr(resp, "_request", None) is None:
            resp.request = request
        return resp

    monkeypatch.setattr(httpx.Client, "send", fake_send)
    return wire_log, openai_inits


def _completion_response(model: str, content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
        },
    )


def _forbid_non_agy_routes(monkeypatch):
    monkeypatch.setattr(
        design_images,
        "_vision_chat",
        MagicMock(side_effect=AssertionError("_vision_chat must not be called on AGY path")),
    )
    monkeypatch.setattr(
        ai_caption,
        "call_router_model",
        MagicMock(side_effect=AssertionError("call_router_model must not be called on AGY path")),
    )
    monkeypatch.setattr(
        ai_caption,
        "generate_caption",
        MagicMock(side_effect=AssertionError("generate_caption must not be called on AGY path")),
    )
    monkeypatch.setattr(
        vision_breaker,
        "is_open",
        MagicMock(side_effect=AssertionError("vision_breaker must not be touched on AGY path")),
    )
    monkeypatch.setattr(
        vision_breaker,
        "record_success",
        MagicMock(side_effect=AssertionError("vision_breaker must not be touched on AGY path")),
    )
    monkeypatch.setattr(
        vision_breaker,
        "record_failure",
        MagicMock(side_effect=AssertionError("vision_breaker must not be touched on AGY path")),
    )
    monkeypatch.setattr(
        httpx,
        "post",
        MagicMock(side_effect=AssertionError("httpx.post must not be called on AGY path")),
    )


def test_gate_and_label_image_accepts_keyword_only_provider():
    sig = inspect.signature(gate_and_label_image)
    param = sig.parameters["provider"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default == "router"


def test_call_agy_only_multimodal_and_max_tokens_via_real_openai_sdk(monkeypatch):
    content = [
        {"type": "text", "text": "Inspect this photo"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
    ]
    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", '{"ok": true}'),
    )

    out = ai_caption.call_agy_only(content, timeout=30.0, temperature=0, max_tokens=2500)

    assert out == '{"ok": true}'
    assert [entry["kind"] for entry in wire_log] == ["status", "post"]
    assert wire_log[0]["headers"]["authorization"] == "Bearer super-secret-agy-token"
    post = wire_log[1]
    assert post["headers"]["x-agy-only"] == "1"
    assert "x-agy-wait-gap" not in post["headers"]
    assert "x-agy-bypass" not in post["headers"]
    assert post["body"]["model"] == "FlashFast"
    assert post["body"]["messages"] == [{"role": "user", "content": content}]
    assert post["body"]["max_tokens"] == 2500
    assert post["body"]["temperature"] == 0
    assert openai_inits[0]["max_retries"] == 0
    assert openai_inits[0]["timeout"] == 30.0


def test_call_agy_only_preserves_text_defaults_and_stb_test_double(monkeypatch):
    # 1) Real SDK preserves text defaults: timeout=75.0, temperature=0.7, max_tokens=8192
    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", "plain text"),
    )
    assert ai_caption.call_agy_only("hello") == "plain text"
    assert wire_log[1]["headers"]["x-agy-only"] == "1"
    assert "x-agy-wait-gap" not in wire_log[1]["headers"]
    assert "x-agy-bypass" not in wire_log[1]["headers"]
    assert wire_log[1]["body"]["messages"] == [{"role": "user", "content": "hello"}]
    assert wire_log[1]["body"]["max_tokens"] == 8192
    assert wire_log[1]["body"]["temperature"] == pytest.approx(0.7)
    assert openai_inits[0]["timeout"] == pytest.approx(75.0)

    # 2) Existing STB _call_router test double without max_tokens or wait_for_gap stays compatible
    def fake_call_router(prompt, model=None, timeout=75.0, temperature=0.7, *, bypass_agy=False, agy_only=False):
        assert prompt == "stb prompt"
        assert agy_only is True
        assert bypass_agy is False
        return "stb-ok"

    monkeypatch.setattr(ai_caption, "_call_router", fake_call_router)
    assert ai_caption.call_agy_only("stb prompt") == "stb-ok"


def test_call_agy_only_wait_for_gap_keyword_only_and_strict_only(monkeypatch):
    call_sig = inspect.signature(ai_caption.call_agy_only)
    call_param = call_sig.parameters["wait_for_gap"]
    assert call_param.kind is inspect.Parameter.KEYWORD_ONLY
    assert call_param.default is False

    router_sig = inspect.signature(ai_caption._call_router)
    router_param = router_sig.parameters["wait_for_gap"]
    assert router_param.kind is inspect.Parameter.KEYWORD_ONLY
    assert router_param.default is False

    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", "gap-ok"),
    )

    assert ai_caption.call_agy_only("hello", timeout=45.0, wait_for_gap=True) == "gap-ok"
    assert wire_log[1]["headers"]["x-agy-only"] == "1"
    assert wire_log[1]["headers"]["x-agy-wait-gap"] == "1"
    assert "x-agy-bypass" not in wire_log[1]["headers"]
    assert openai_inits[0]["timeout"] == pytest.approx(45.0)

    assert ai_caption._call_router("bypass", model="cx/gpt-6-luna", bypass_agy=True, wait_for_gap=True) == "gap-ok"
    assert wire_log[2]["headers"]["x-agy-bypass"] == "1"
    assert "x-agy-only" not in wire_log[2]["headers"]
    assert "x-agy-wait-gap" not in wire_log[2]["headers"]


def test_gate_and_label_image_agy_happy_path_real_sdk(monkeypatch, sample_jpeg_bytes):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    payload = {
        "label": "FACE",
        "usable": True,
        "sport": "motorsport",
        "venue": {"type": "circuit", "visible": True},
        "shot_type": "portrait",
        "people_count": 1,
        "activity": "interview",
        "expression": "smiling",
        "context": {"session": "race", "rain": False, "night": False, "circuit_visible": True},
        "livery_colors": ["red"],
        "kit_colors": ["red"],
        "quality": {"blurry": False, "obstructed": False},
        "caption": "Charles Leclerc smiling after victory",
        "people": [{"name": "Charles Leclerc", "confidence": 0.9, "source": "visual"}],
        "keyword_mismatch": False,
        "keyword_person_visible": "yes",
    }
    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", json.dumps(payload)),
    )

    label, usable, labels = gate_and_label_image(
        sample_jpeg_bytes,
        subject="charles leclerc",
        keyword="charles leclerc",
        provider="agy",
    )

    assert label == "face"
    assert usable is True
    assert isinstance(labels, dict)
    assert labels["sport"] == "motorsport"
    assert labels["people"][0]["name"] == "Charles Leclerc"

    assert [entry["kind"] for entry in wire_log] == ["status", "post"]
    post = wire_log[1]
    assert post["headers"]["x-agy-only"] == "1"
    assert post["headers"]["x-agy-wait-gap"] == "1"
    assert post["body"]["max_tokens"] == 2500
    assert post["body"]["temperature"] == 0
    assert openai_inits[0]["max_retries"] == 0
    assert openai_inits[0]["timeout"] == pytest.approx(75.0)
    parts = post["body"]["messages"][0]["content"]
    assert parts[0]["type"] == "text"
    assert "PART A" in parts[0]["text"]
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    events.assert_called_once()
    kw = events.call_args.kwargs
    assert kw["context"] == "vision_gate_label"
    assert kw["outcome"] == "success"
    assert kw["models_tried"] == ["agy"]
    assert kw["final_provider"] == "agy"
    assert kw["error_message"] is None
    assert kw["latency_ms"] >= 0


def test_label_image_agy_happy_path_real_sdk_with_hints(monkeypatch, sample_jpeg_path):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    model_json = json.dumps({
        "sport": "motorsport",
        "venue": {"type": "paddock", "visible": True},
        "shot_type": "portrait",
        "people_count": 1,
        "activity": "talking",
        "expression": "smiling",
        "context": {"session": "paddock", "rain": False, "night": False, "circuit_visible": False},
        "livery_colors": ["blue"],
        "quality": {"blurry": False, "obstructed": False},
        "caption": "Driver in paddock",
        "keyword_person_visible": "no",
    })
    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", model_json),
    )

    res = label_image(
        sample_jpeg_path,
        provider="agy",
        keyword="sergio perez",
        hints={"people": ["Max Verstappen"]},
    )

    assert res["shot_type"] == "portrait"
    assert res["people"] == [{"name": "Max Verstappen", "confidence": 1.0, "source": "manual"}]
    assert res["keyword_mismatch"] is False

    assert [entry["kind"] for entry in wire_log] == ["status", "post"]
    post = wire_log[1]
    assert post["headers"]["x-agy-only"] == "1"
    assert post["headers"]["x-agy-wait-gap"] == "1"
    assert post["body"]["max_tokens"] == 1000
    assert post["body"]["temperature"] == 0
    assert openai_inits[0]["max_retries"] == 0
    assert openai_inits[0]["timeout"] == pytest.approx(75.0)
    parts = post["body"]["messages"][0]["content"]
    assert parts[0]["type"] == "text"
    assert "Sergio Perez" in parts[0]["text"]
    assert "Owner hints" in parts[0]["text"]
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    events.assert_called_once()
    kw = events.call_args.kwargs
    assert kw["context"] == "gallery_label"
    assert kw["outcome"] == "success"
    assert kw["models_tried"] == ["agy"]
    assert kw["final_provider"] == "agy"
    assert kw["error_message"] is None
    assert kw["latency_ms"] >= 0


@pytest.mark.parametrize(
    ("scenario", "expected_posts"),
    [
        ("busy_429", 1),
        ("busy_503", 1),
        ("invalid_response_model", 1),
        ("empty_response", 1),
        ("unsupported_status", 0),
        ("timeout", 1),
    ],
)
@pytest.mark.parametrize("stage", ["gate", "label"])
def test_agy_failures_one_post_no_fallback_and_sanitized_logs(
    monkeypatch, caplog, sample_jpeg_bytes, sample_jpeg_path, scenario, expected_posts, stage,
):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    secret = "super-secret-agy-token"
    raw_http_leak = "RAW_UPSTREAM_HTTP_BODY_LEAK"

    def status_handler(req: httpx.Request) -> httpx.Response:
        if scenario == "unsupported_status":
            return httpx.Response(200, json={"agy_only_supported": False})
        return httpx.Response(200, json={"agy_only_supported": True})

    def post_handler(req: httpx.Request, body: dict) -> httpx.Response:
        if scenario == "busy_429":
            return httpx.Response(429, json={"error": {"message": f"{raw_http_leak} {secret}"}})
        if scenario == "busy_503":
            return httpx.Response(503, json={"error": {"message": f"{raw_http_leak} {secret}"}})
        if scenario == "invalid_response_model":
            return _completion_response("cx/gpt-6-luna", '{"label": "FACE", "usable": true}')
        if scenario == "empty_response":
            return _completion_response("agy/gemini-4-hydrogen-low", "   ")
        if scenario == "timeout":
            raise httpx.ReadTimeout(f"read timeout {raw_http_leak} {secret}", request=req)
        raise AssertionError(f"Unexpected scenario: {scenario}")

    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        api_key=secret,
        status_handler=status_handler,
        post_handler=post_handler,
    )

    with caplog.at_level(logging.INFO), caplog.at_level(logging.DEBUG, logger="app"):
        with pytest.raises(LabelerUnavailable) as exc_info:
            if stage == "gate":
                gate_and_label_image(
                    sample_jpeg_bytes,
                    subject="max verstappen",
                    keyword="max verstappen",
                    provider="agy",
                )
            else:
                label_image(sample_jpeg_path, provider="agy", keyword="max verstappen")

    status_calls = [e for e in wire_log if e["kind"] == "status"]
    post_calls = [e for e in wire_log if e["kind"] == "post"]
    assert len(status_calls) == 1
    assert len(post_calls) == expected_posts
    if expected_posts == 1:
        assert openai_inits[0]["max_retries"] == 0

    err_str = str(exc_info.value)
    assert secret not in err_str
    assert raw_http_leak not in err_str
    assert "data:image" not in err_str
    assert "max verstappen" not in err_str.lower()
    assert secret not in caplog.text
    assert raw_http_leak not in caplog.text
    assert "data:image" not in caplog.text

    events.assert_called_once()
    kw = events.call_args.kwargs
    expected_ctx = "vision_gate_label" if stage == "gate" else "gallery_label"
    assert kw["context"] == expected_ctx
    assert kw["outcome"] == "failed"
    assert kw["models_tried"] == ["agy"]
    assert kw["final_provider"] is None
    assert kw["error_message"]
    assert kw["latency_ms"] >= 0
    assert secret not in kw["error_message"]
    assert raw_http_leak not in kw["error_message"]
    assert "data:image" not in kw["error_message"]


@pytest.mark.parametrize(
    "bad_raw",
    [
        "NOT_JSON_RAW_ANSWER_LEAK",
        '{"label": "FACE"}',
        '{"usable": true}',
        '{"label": "FACE", "usable": "false"}',
    ],
)
def test_gate_and_label_image_agy_malformed_or_missing_keys_fails_closed(
    monkeypatch, caplog, sample_jpeg_bytes, bad_raw,
):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", bad_raw),
    )

    with caplog.at_level(logging.DEBUG):
        label, usable, labels = gate_and_label_image(
            sample_jpeg_bytes,
            subject="charles leclerc",
            keyword="charles leclerc",
            provider="agy",
        )

    assert (label, usable, labels) == (None, False, None)
    events.assert_called_once()
    kw = events.call_args.kwargs
    assert kw["context"] == "vision_gate_label"
    assert kw["outcome"] == "success"
    assert kw["final_provider"] == "agy"
    assert kw["error_message"] is None
    assert "NOT_JSON_RAW_ANSWER_LEAK" not in caplog.text


def test_gate_and_label_image_agy_gate_ok_label_invalid_keeps_gate(monkeypatch, sample_jpeg_bytes):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    payload = {
        "label": "ACTION",
        "usable": True,
        "keyword_mismatch": "not_a_boolean",
    }
    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", json.dumps(payload)),
    )

    label, usable, labels = gate_and_label_image(
        sample_jpeg_bytes,
        subject="max verstappen",
        keyword="max verstappen",
        provider="agy",
    )

    assert label == "action"
    assert usable is True
    assert labels is None
    events.assert_called_once()
    assert events.call_args.kwargs["outcome"] == "success"
    assert events.call_args.kwargs["final_provider"] == "agy"


def test_gate_and_label_image_agy_allow_low_quality(monkeypatch, sample_jpeg_bytes):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    payload = {
        "label": "FACE",
        "content_acceptable": True,
        "quality_usable": False,
        "sport": "motorsport",
    }
    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", json.dumps(payload)),
    )

    label, usable, labels = gate_and_label_image(
        sample_jpeg_bytes,
        subject="marc marquez",
        keyword="marc marquez",
        allow_low_quality=True,
        provider="agy",
    )

    assert label == "face"
    assert usable is True
    assert labels["sport"] == "motorsport"


def test_label_image_agy_malformed_json_logs_safe_failure_without_raw_answer(
    monkeypatch, caplog, sample_jpeg_path,
):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    raw_answer = "NOT_JSON_RAW_LABEL_SECRET_BODY"
    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("agy/gemini-4-hydrogen-low", raw_answer),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ValueError):
            label_image(sample_jpeg_path, provider="agy", keyword="marc marquez")

    events.assert_called_once()
    kw = events.call_args.kwargs
    assert kw["context"] == "gallery_label"
    assert kw["outcome"] == "success"
    assert kw["final_provider"] == "agy"
    assert kw["error_message"] is None
    assert raw_answer not in caplog.text


def test_non_agy_gate_and_label_image_stays_fail_closed(sample_jpeg_bytes):
    with patch("app.services.design_images._vision_chat", side_effect=LabelerUnavailable("router 429")):
        assert gate_and_label_image(
            sample_jpeg_bytes,
            subject="charles leclerc",
            keyword="charles leclerc",
        ) == (None, False, None)

    with patch("app.services.design_images._vision_chat") as mock_vision, \
         patch("app.services.ai_caption.call_agy_only") as mock_agy:
        assert gate_and_label_image(
            sample_jpeg_bytes,
            subject="charles leclerc",
            keyword="charles leclerc",
            provider="unknown",
        ) == (None, False, None)
        mock_vision.assert_not_called()
        mock_agy.assert_not_called()


def test_label_image_unknown_provider_raises_error(sample_jpeg_path):
    with pytest.raises(LabelerError):
        label_image(sample_jpeg_path, provider="bogus")


def _quota_429_response(message: str = "AGY capacity or pacing limit active") -> httpx.Response:
    return httpx.Response(
        429,
        json={"error": {"message": message, "type": "rate_limit_error", "code": "quota"}},
    )


def test_call_agy_only_recognizes_only_sdk_429_quota_code(monkeypatch):
    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _quota_429_response("secret_detail_ignored"),
    )
    with pytest.raises(ai_caption.AgyOnlyUnavailable) as exc_info:
        ai_caption.call_agy_only("hello")
    assert exc_info.value.kind == "agy_quota_exhausted"
    assert "secret_detail_ignored" not in str(exc_info.value)

    for status_code, body, expected_kind in [
        (429, {"error": {"message": "quota exceeded", "type": "rate_limit_error"}}, "agy_rate_limited"),
        (429, {"error": {"message": "busy", "type": "rate_limit_error", "code": "busy"}}, "agy_rate_limited"),
        (429, {"error": {"message": "gap", "type": "rate_limit_error", "code": "gap"}}, "agy_rate_limited"),
        (429, {"error": {"message": "break", "type": "rate_limit_error", "code": "break"}}, "agy_rate_limited"),
        (429, {"error": {"message": "pace", "type": "rate_limit_error", "code": "weekly_pace"}}, "agy_rate_limited"),
        (503, {"error": {"message": "quota", "type": "service_unavailable_error", "code": "quota"}}, "agy_http_503"),
    ]:
        _install_wire_gateway(
            monkeypatch,
            status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
            post_handler=lambda req, b, sc=status_code, js=body: httpx.Response(sc, json=js),
        )
        with pytest.raises(ai_caption.AgyOnlyUnavailable) as other_exc:
            ai_caption.call_agy_only("hello")
        assert other_exc.value.kind == expected_kind


def test_call_router_model_multimodal_max_tokens_and_compat(monkeypatch):
    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: _completion_response("cx/gpt-6-luna", "ok"),
    )
    assert ai_caption.call_router_model("plain prompt", "cx/gpt-6-luna") == "ok"
    assert wire_log[0]["body"]["messages"] == [{"role": "user", "content": "plain prompt"}]
    assert wire_log[0]["body"]["max_tokens"] == 8192
    assert wire_log[0]["body"]["temperature"] == pytest.approx(0.7)
    assert "x-agy-bypass" not in wire_log[0]["headers"]
    assert openai_inits[0]["timeout"] == pytest.approx(75.0)

    content = [
        {"type": "text", "text": "Inspect"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBBB"}},
    ]
    out = ai_caption.call_router_model(
        content, "cx/gpt-6-luna", timeout=30.0, temperature=0, bypass_agy=True, max_tokens=2500,
    )
    assert out == "ok"
    assert wire_log[1]["headers"]["x-agy-bypass"] == "1"
    assert wire_log[1]["body"]["model"] == "cx/gpt-6-luna"
    assert wire_log[1]["body"]["messages"] == [{"role": "user", "content": content}]
    assert wire_log[1]["body"]["max_tokens"] == 2500
    assert wire_log[1]["body"]["temperature"] == 0
    assert openai_inits[1]["timeout"] == pytest.approx(30.0)

    def legacy_call_router(prompt, model=None, timeout=75.0, temperature=0.7, *, bypass_agy=False, agy_only=False):
        assert prompt == "legacy"
        assert model == "m1"
        assert bypass_agy is True
        assert agy_only is False
        return "legacy-ok"

    monkeypatch.setattr(ai_caption, "_call_router", legacy_call_router)
    assert ai_caption.call_router_model("legacy", "m1", bypass_agy=True) == "legacy-ok"


@pytest.mark.parametrize("stage", ["gate", "label"])
def test_agy_quota_exhausted_falls_back_once_to_bypassed_codex_same_image(
    monkeypatch, sample_jpeg_bytes, sample_jpeg_path, stage,
):
    monkeypatch.setattr(
        design_images,
        "_vision_chat",
        MagicMock(side_effect=AssertionError("_vision_chat must not be called")),
    )
    monkeypatch.setattr(
        ai_caption,
        "generate_caption",
        MagicMock(side_effect=AssertionError("generate_caption must not be called")),
    )
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    codex_json = json.dumps({
        "label": "FACE",
        "usable": True,
        "sport": "motorsport",
        "venue": {"type": "circuit", "visible": True},
        "shot_type": "portrait",
        "people_count": 1,
        "activity": "interview",
        "expression": "smiling",
        "context": {"session": "race", "rain": False, "night": False, "circuit_visible": True},
        "livery_colors": ["red"],
        "quality": {"blurry": False, "obstructed": False},
        "caption": "Charles Leclerc in paddock",
        "keyword_person_visible": "yes",
    })

    def post_handler(req: httpx.Request, body: dict) -> httpx.Response:
        if req.headers.get("x-agy-only") == "1":
            return _quota_429_response()
        if req.headers.get("x-agy-bypass") == "1":
            return _completion_response(nine_router.CODEX_FALLBACK_MODEL, codex_json)
        raise AssertionError(f"Unexpected post headers: {dict(req.headers)}")

    wire_log, openai_inits = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=post_handler,
    )

    if stage == "gate":
        label, usable, labels = gate_and_label_image(
            sample_jpeg_bytes,
            subject="charles leclerc",
            keyword="charles leclerc",
            provider="agy",
        )
        assert label == "face"
        assert usable is True
        assert labels["sport"] == "motorsport"
        expected_max_tokens = 2500
        expected_ctx = "vision_gate_label"
    else:
        res = label_image(sample_jpeg_path, provider="agy", keyword="charles leclerc")
        assert res["shot_type"] == "portrait"
        assert res["people"] == [{"name": "Charles Leclerc", "confidence": 0.8, "source": "keyword"}]
        expected_max_tokens = 1000
        expected_ctx = "gallery_label"

    assert [e["kind"] for e in wire_log] == ["status", "post", "post"]
    agy_post, codex_post = wire_log[1], wire_log[2]
    assert agy_post["headers"]["x-agy-only"] == "1"
    assert agy_post["headers"]["x-agy-wait-gap"] == "1"
    assert "x-agy-bypass" not in agy_post["headers"]
    assert codex_post["headers"]["x-agy-bypass"] == "1"
    assert "x-agy-only" not in codex_post["headers"]
    assert "x-agy-wait-gap" not in codex_post["headers"]
    assert codex_post["body"]["model"] == nine_router.CODEX_FALLBACK_MODEL
    assert codex_post["body"]["max_tokens"] == expected_max_tokens
    assert codex_post["body"]["temperature"] == 0
    assert codex_post["body"]["messages"] == agy_post["body"]["messages"]
    assert openai_inits[0]["timeout"] == pytest.approx(75.0)
    assert openai_inits[1]["timeout"] == pytest.approx(30.0)
    assert openai_inits[1]["max_retries"] == 0

    events.assert_called_once()
    kw = events.call_args.kwargs
    assert kw["context"] == expected_ctx
    assert kw["outcome"] == "recovered"
    assert kw["final_provider"] == "codex"
    assert kw["models_tried"] == ["agy", nine_router.CODEX_FALLBACK_MODEL]
    assert kw["error_message"] == "agy_quota_exhausted"
    assert kw["latency_ms"] >= 0


@pytest.mark.parametrize(
    ("status_code", "error_payload", "expected_error"),
    [
        (429, {"error": {"message": "busy", "type": "rate_limit_error", "code": "busy"}}, "agy_rate_limited"),
        (429, {"error": {"message": "gap", "type": "rate_limit_error", "code": "gap"}}, "agy_rate_limited"),
        (429, {"error": {"message": "break", "type": "rate_limit_error", "code": "break"}}, "agy_rate_limited"),
        (429, {"error": {"message": "pace", "type": "rate_limit_error", "code": "weekly_pace"}}, "agy_rate_limited"),
        (429, {"error": {"message": "generic 429"}}, "agy_rate_limited"),
        (503, {"error": {"message": "rest", "type": "service_unavailable_error", "code": "quiet"}}, "agy_http_503"),
    ],
)
def test_agy_pacing_rest_and_generic_429_do_not_fallback_to_codex(
    monkeypatch, sample_jpeg_bytes, status_code, error_payload, expected_error,
):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    wire_log, _ = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: httpx.Response(status_code, json=error_payload),
    )

    with pytest.raises(LabelerUnavailable):
        gate_and_label_image(
            sample_jpeg_bytes,
            subject="max verstappen",
            keyword="max verstappen",
            provider="agy",
        )

    assert [e["kind"] for e in wire_log] == ["status", "post"]
    events.assert_called_once()
    kw = events.call_args.kwargs
    assert kw["outcome"] == "failed"
    assert kw["models_tried"] == ["agy"]
    assert kw["final_provider"] is None
    assert kw["error_message"] == expected_error


def test_codex_fallback_applies_same_gate_safeguards(monkeypatch, caplog, sample_jpeg_bytes):
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    def make_handler(raw_answer: str):
        def post_handler(req: httpx.Request, body: dict) -> httpx.Response:
            if req.headers.get("x-agy-only") == "1":
                return _quota_429_response()
            return _completion_response(nine_router.CODEX_FALLBACK_MODEL, raw_answer)
        return post_handler

    # Valid rejection is honored identically to AGY
    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=make_handler('{"label": "OTHER", "usable": false, "sport": "other"}'),
    )
    label, usable, labels = gate_and_label_image(
        sample_jpeg_bytes,
        subject="max verstappen",
        keyword="max verstappen",
        provider="agy",
    )
    assert label == "other"
    assert usable is False
    assert isinstance(labels, dict)

    # Non-boolean usable fails closed without leaking raw output
    events.reset_mock()
    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=make_handler('{"label": "FACE", "usable": "false"}'),
    )
    assert gate_and_label_image(
        sample_jpeg_bytes,
        subject="max verstappen",
        keyword="max verstappen",
        provider="agy",
    ) == (None, False, None)

    # Non-JSON answer fails closed without leaking raw output
    with caplog.at_level(logging.DEBUG):
        _install_wire_gateway(
            monkeypatch,
            status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
            post_handler=make_handler("RAW_CODEX_BAD_TEXT_LEAK"),
        )
        assert gate_and_label_image(
            sample_jpeg_bytes,
            subject="max verstappen",
            keyword="max verstappen",
            provider="agy",
        ) == (None, False, None)
    assert "RAW_CODEX_BAD_TEXT_LEAK" not in caplog.text


@pytest.mark.parametrize(
    ("codex_outcome", "expected_reason"),
    [
        ("rate_limit", "codex_rate_limited"),
        ("http_503", "codex_http_503"),
        ("timeout", "codex_timeout"),
        ("empty", "codex_empty_response"),
    ],
)
@pytest.mark.parametrize("stage", ["gate", "label"])
def test_quota_then_codex_failure_raises_safe_unavailable_without_extra_calls(
    monkeypatch, caplog, sample_jpeg_bytes, sample_jpeg_path, codex_outcome, expected_reason, stage,
):
    monkeypatch.setattr(
        design_images,
        "_vision_chat",
        MagicMock(side_effect=AssertionError("_vision_chat must not be called")),
    )
    monkeypatch.setattr(
        ai_caption,
        "generate_caption",
        MagicMock(side_effect=AssertionError("generate_caption must not be called")),
    )
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    secret = "super-secret-agy-token"
    raw_leak = "RAW_CODEX_UPSTREAM_LEAK"

    def post_handler(req: httpx.Request, body: dict) -> httpx.Response:
        if req.headers.get("x-agy-only") == "1":
            return _quota_429_response()
        if codex_outcome == "rate_limit":
            return httpx.Response(429, json={"error": {"message": f"{raw_leak} {secret}"}})
        if codex_outcome == "http_503":
            return httpx.Response(503, json={"error": {"message": f"{raw_leak} {secret}"}})
        if codex_outcome == "timeout":
            raise httpx.ReadTimeout(f"timeout {raw_leak} {secret}", request=req)
        if codex_outcome == "empty":
            return _completion_response(nine_router.CODEX_FALLBACK_MODEL, "   ")
        raise AssertionError(codex_outcome)

    wire_log, _ = _install_wire_gateway(
        monkeypatch,
        api_key=secret,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=post_handler,
    )

    with caplog.at_level(logging.INFO), caplog.at_level(logging.DEBUG, logger="app"):
        with pytest.raises(LabelerUnavailable) as exc_info:
            if stage == "gate":
                gate_and_label_image(
                    sample_jpeg_bytes,
                    subject="max verstappen",
                    keyword="max verstappen",
                    provider="agy",
                )
            else:
                label_image(sample_jpeg_path, provider="agy", keyword="max verstappen")

    assert [e["kind"] for e in wire_log] == ["status", "post", "post"]
    err_str = str(exc_info.value)
    assert expected_reason in err_str
    assert secret not in err_str
    assert raw_leak not in err_str
    assert "data:image" not in err_str
    assert secret not in caplog.text
    assert raw_leak not in caplog.text

    events.assert_called_once()
    kw = events.call_args.kwargs
    assert kw["outcome"] == "failed"
    assert kw["models_tried"] == ["agy", nine_router.CODEX_FALLBACK_MODEL]
    assert kw["final_provider"] is None
    assert kw["error_message"] == expected_reason


def test_pending_sweep_defers_when_quota_and_codex_fails_real_sdk(monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from app.models.gallery import GalleryImage
    from app.models.settings import Settings
    from app.services import muse_labeler
    from app.tasks import gallery_labels
    from tests.test_gallery_label_budget import FakeBudgetRedis
    from tests.test_gallery_labels_tasks import _sqlite_session

    monkeypatch.setattr(ai_caption, "log_ai_copy_event", MagicMock())

    def post_handler(req: httpx.Request, body: dict) -> httpx.Response:
        if req.headers.get("x-agy-only") == "1":
            return _quota_429_response()
        return httpx.Response(503, json={"error": {"message": "codex down"}})

    wire_log, _ = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=post_handler,
    )

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        s = Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        )
        db.add(s)
        img_path = tmp_path / "pending.jpg"
        Image.new("RGB", (200, 200), color=(40, 80, 120)).save(img_path, format="JPEG")
        pending = GalleryImage(
            keyword="max verstappen",
            source_image_url="https://example.com/pending-defer.jpg",
            local_path=str(img_path),
            public_url="http://p/pending-defer",
            width=200,
            height=200,
            source_engine="bing",
            downloaded_at=now - timedelta(minutes=10),
            label_pending=True,
            attributes={"pending_gate": {"allow_low_quality": False}},
        )
        db.add(pending)
        db.commit()

        budget_redis = FakeBudgetRedis()
        lease_client = MagicMock()
        lease_client.set.return_value = True
        lease_client.get.return_value = "agy"

        with patch("app.services.gallery_label_budget.get_budget_redis_client", return_value=budget_redis), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client):
            processed, deferred = gallery_labels._fallback_pending_images(db, s, now)

        assert (processed, deferred) == (0, True)
        assert [e["kind"] for e in wire_log] == ["status", "post", "post"]
        assert pending.label_pending is True
        assert pending.label_attempts == 0
        assert pending.is_deleted is False
        assert img_path.exists()
        lease_client.delete.assert_called_once_with(f"{muse_labeler.LEASE_PREFIX}{pending.id}")
    finally:
        orig_close()
        eng.dispose()


@pytest.mark.parametrize(
    ("status_code", "code"),
    [
        (400, "invalid_image_url"),
        (400, "non_data_image_url"),
        (400, "non_base64_image_url"),
        (400, "unsupported_image_type"),
        (400, "bad_image"),
        (400, "too_many_images"),
        (413, "body_too_large"),
    ],
)
def test_call_agy_only_and_vision_map_deterministic_image_errors(
    monkeypatch, sample_jpeg_bytes, sample_jpeg_path, status_code, code,
):
    _forbid_non_agy_routes(monkeypatch)
    events = MagicMock()
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", events)

    secret = "super-secret-agy-token"
    raw_leak = "RAW_IMAGE_ERROR_BODY_LEAK"

    def post_handler(req: httpx.Request, body: dict) -> httpx.Response:
        return httpx.Response(
            status_code,
            json={"error": {"message": f"{raw_leak} {secret}", "type": "invalid_request_error", "code": code}},
        )

    wire_log, _ = _install_wire_gateway(
        monkeypatch,
        api_key=secret,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=post_handler,
    )

    with pytest.raises(ai_caption.AgyOnlyUnavailable) as exc_info:
        ai_caption.call_agy_only("hello")
    assert exc_info.value.kind == "agy_invalid_image"
    assert secret not in str(exc_info.value)
    assert raw_leak not in str(exc_info.value)

    with pytest.raises(LabelerError) as label_exc:
        label_image(sample_jpeg_path, provider="agy", keyword="max verstappen")
    assert "agy_invalid_image" in str(label_exc.value)
    assert secret not in str(label_exc.value)
    assert raw_leak not in str(label_exc.value)

    label, usable, labels = gate_and_label_image(
        sample_jpeg_bytes,
        subject="max verstappen",
        keyword="max verstappen",
        provider="agy",
    )
    assert (label, usable, labels) == (None, False, None)
    assert [e["kind"] for e in wire_log] == ["status", "post", "status", "post", "status", "post"]
    assert events.call_count == 2
    for call in events.call_args_list:
        assert call.kwargs["outcome"] == "failed"
        assert call.kwargs["models_tried"] == ["agy"]
        assert call.kwargs["final_provider"] is None
        assert call.kwargs["error_message"] == "agy_invalid_image"


@pytest.mark.parametrize(
    ("status_code", "body", "expected_kind"),
    [
        (400, {"error": {"message": "bad request"}}, "agy_http_400"),
        (400, {"error": {"message": "invalid model", "code": "invalid_model"}}, "agy_http_400"),
        (400, {"error": {"message": "malformed list code", "code": ["bad_image"]}}, "agy_http_400"),
        (400, {"error": {"message": "malformed dict code", "code": {"nested": "bad_image"}}}, "agy_http_400"),
        (413, {"error": {"message": "too large"}}, "agy_http_413"),
        (413, {"error": {"message": "other", "code": "other_limit"}}, "agy_http_413"),
        (500, {"error": {"message": "bad image", "code": "bad_image"}}, "agy_http_500"),
    ],
)
def test_call_agy_only_does_not_treat_generic_400_or_non_image_413_as_photo_error(
    monkeypatch, sample_jpeg_bytes, status_code, body, expected_kind,
):
    _forbid_non_agy_routes(monkeypatch)
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", MagicMock())

    _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, b: httpx.Response(status_code, json=body),
    )

    with pytest.raises(ai_caption.AgyOnlyUnavailable) as exc_info:
        ai_caption.call_agy_only("hello")
    assert exc_info.value.kind == expected_kind

    with pytest.raises(LabelerUnavailable):
        gate_and_label_image(
            sample_jpeg_bytes,
            subject="max verstappen",
            keyword="max verstappen",
            provider="agy",
        )


def test_status_probe_400_stays_unavailable_not_photo_error(monkeypatch, sample_jpeg_bytes):
    _forbid_non_agy_routes(monkeypatch)
    monkeypatch.setattr(ai_caption, "log_ai_copy_event", MagicMock())

    wire_log, _ = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(400, json={"error": {"code": "bad_image"}}),
        post_handler=lambda req, b: _completion_response("agy/gemini-4-hydrogen-low", "{}"),
    )

    with pytest.raises(LabelerUnavailable):
        gate_and_label_image(
            sample_jpeg_bytes,
            subject="max verstappen",
            keyword="max verstappen",
            provider="agy",
        )
    assert [e["kind"] for e in wire_log] == ["status"]


def test_label_image_agy_corrupt_pil_oserror_raises_labeler_error_leaving_legacy_unchanged(
    monkeypatch, tmp_path,
):
    from PIL import UnidentifiedImageError

    bad_file = tmp_path / "corrupt.jpg"
    bad_file.write_bytes(b"not-an-image")
    missing_file = tmp_path / "vanished.jpg"

    with pytest.raises(LabelerError):
        label_image(str(bad_file), provider="agy", keyword="max verstappen")

    with pytest.raises(UnidentifiedImageError):
        label_image(str(bad_file), provider="router", keyword="max verstappen")

    with pytest.raises(LabelerError):
        label_image(str(missing_file), provider="agy", keyword="max verstappen")

    with pytest.raises(FileNotFoundError):
        label_image(str(missing_file), provider="router", keyword="max verstappen")

    with pytest.raises(FileNotFoundError):
        label_image(str(missing_file), provider="external", keyword="max verstappen")

    with patch.object(gallery_labeler, "_image_to_datauri", side_effect=OSError("truncated image")):
        with pytest.raises(LabelerError):
            label_image(str(bad_file), provider="agy", keyword="max verstappen")
        with pytest.raises(OSError):
            label_image(str(bad_file), provider="router", keyword="max verstappen")


def test_pending_sweep_bad_photo_consumes_attempt_and_continues_to_next_real_sdk(monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from app.models.gallery import GalleryImage
    from app.models.settings import Settings
    from app.services import muse_labeler
    from app.tasks import gallery_labels
    from tests.test_gallery_label_budget import FakeBudgetRedis, _get_today_key
    from tests.test_gallery_labels_tasks import _sqlite_session

    monkeypatch.setattr(ai_caption, "log_ai_copy_event", MagicMock())

    good_payload = json.dumps({
        "label": "FACE",
        "usable": True,
        "sport": "motorsport",
        "venue": {"type": "circuit", "visible": True},
        "shot_type": "portrait",
        "people_count": 1,
        "activity": "interview",
        "expression": "smiling",
        "context": {"session": "race", "rain": False, "night": False, "circuit_visible": True},
        "livery_colors": ["red"],
        "quality": {"blurry": False, "obstructed": False},
        "caption": "Charles Leclerc in paddock",
        "keyword_person_visible": "yes",
    })
    post_calls = 0

    def post_handler(req: httpx.Request, body: dict) -> httpx.Response:
        nonlocal post_calls
        post_calls += 1
        if post_calls == 1:
            return httpx.Response(400, json={"error": {"message": "corrupt jpeg", "code": "bad_image"}})
        return _completion_response("agy/gemini-4-hydrogen-low", good_payload)

    wire_log, _ = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=post_handler,
    )

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        s = Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        )
        db.add(s)
        bad_path = tmp_path / "bad.jpg"
        good_path = tmp_path / "good.jpg"
        Image.new("RGB", (200, 200), color=(10, 20, 30)).save(bad_path, format="JPEG")
        Image.new("RGB", (200, 200), color=(40, 80, 120)).save(good_path, format="JPEG")

        bad_row = GalleryImage(
            keyword="max verstappen",
            source_image_url="https://example.com/bad-pending.jpg",
            local_path=str(bad_path),
            public_url="http://p/bad-pending",
            width=200,
            height=200,
            source_engine="bing",
            downloaded_at=now - timedelta(minutes=20),
            label_pending=True,
            attributes={"pending_gate": {"allow_low_quality": False}},
        )
        good_row = GalleryImage(
            keyword="charles leclerc",
            source_image_url="https://example.com/good-pending.jpg",
            local_path=str(good_path),
            public_url="http://p/good-pending",
            width=200,
            height=200,
            source_engine="bing",
            downloaded_at=now - timedelta(minutes=10),
            label_pending=True,
            attributes={"pending_gate": {"allow_low_quality": False}},
        )
        db.add_all([bad_row, good_row])
        db.commit()

        budget_redis = FakeBudgetRedis()
        lease_client = MagicMock()
        lease_client.set.return_value = True
        lease_client.get.return_value = "agy"

        with patch("app.services.gallery_label_budget.get_budget_redis_client", return_value=budget_redis), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client):
            processed, deferred = gallery_labels._fallback_pending_images(db, s, now)

        assert (processed, deferred) == (1, False)
        assert [e["kind"] for e in wire_log] == ["status", "post", "status", "post"]
        assert bad_row.label_pending is True
        assert bad_row.label_attempts == 1
        assert bad_row.label_error == "agy gate error"
        assert bad_row.is_deleted is False
        assert good_row.label_pending is False
        assert good_row.label == "face"
        assert good_row.labeled_at == now
        assert budget_redis.get(_get_today_key()) == "1"
        assert lease_client.delete.call_count == 2
    finally:
        orig_close()
        eng.dispose()


def test_pending_sweep_structured_transient_error_still_defers_real_sdk(monkeypatch, tmp_path):
    from datetime import datetime, timedelta
    from app.models.gallery import GalleryImage
    from app.models.settings import Settings
    from app.services import muse_labeler
    from app.tasks import gallery_labels
    from tests.test_gallery_label_budget import FakeBudgetRedis, _get_today_key
    from tests.test_gallery_labels_tasks import _sqlite_session

    monkeypatch.setattr(ai_caption, "log_ai_copy_event", MagicMock())

    wire_log, _ = _install_wire_gateway(
        monkeypatch,
        status_handler=lambda req: httpx.Response(200, json={"agy_only_supported": True}),
        post_handler=lambda req, body: httpx.Response(
            429,
            json={"error": {"message": "weekly pace", "type": "rate_limit_error", "code": "weekly_pace"}},
        ),
    )

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        s = Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        )
        db.add(s)
        first_path = tmp_path / "t1.jpg"
        second_path = tmp_path / "t2.jpg"
        Image.new("RGB", (200, 200), color=(10, 20, 30)).save(first_path, format="JPEG")
        Image.new("RGB", (200, 200), color=(40, 80, 120)).save(second_path, format="JPEG")
        first = GalleryImage(
            keyword="max verstappen",
            source_image_url="https://example.com/t1.jpg",
            local_path=str(first_path),
            public_url="http://p/t1",
            width=200,
            height=200,
            source_engine="bing",
            downloaded_at=now - timedelta(minutes=20),
            label_pending=True,
            attributes={"pending_gate": {"allow_low_quality": False}},
        )
        second = GalleryImage(
            keyword="charles leclerc",
            source_image_url="https://example.com/t2.jpg",
            local_path=str(second_path),
            public_url="http://p/t2",
            width=200,
            height=200,
            source_engine="bing",
            downloaded_at=now - timedelta(minutes=10),
            label_pending=True,
            attributes={"pending_gate": {"allow_low_quality": False}},
        )
        db.add_all([first, second])
        db.commit()

        budget_redis = FakeBudgetRedis()
        lease_client = MagicMock()
        lease_client.set.return_value = True
        lease_client.get.return_value = "agy"

        with patch("app.services.gallery_label_budget.get_budget_redis_client", return_value=budget_redis), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client):
            processed, deferred = gallery_labels._fallback_pending_images(db, s, now)

        assert (processed, deferred) == (0, True)
        assert [e["kind"] for e in wire_log] == ["status", "post"]
        assert first.label_pending is True and first.label_attempts == 0
        assert second.label_pending is True and second.label_attempts == 0
        assert budget_redis.get(_get_today_key()) == "0"
        lease_client.delete.assert_called_once_with(f"{muse_labeler.LEASE_PREFIX}{first.id}")
    finally:
        orig_close()
        eng.dispose()
