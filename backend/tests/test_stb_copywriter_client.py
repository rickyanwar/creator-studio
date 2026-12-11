"""Offline transport and configuration tests for the STB Mode 2 copywriter client."""

import json
import logging
from dataclasses import FrozenInstanceError

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings, get_settings
from app.services.stb_copywriter import (
    StbCopywriterEndpoint,
    StbCopywriterUnavailable,
    generate_stb_copy,
    get_stb_copywriter_endpoint,
)


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_mandatory_opt_in_requires_both_settings(monkeypatch):
    monkeypatch.delenv("STB_COPYWRITER_BASE_URL", raising=False)
    monkeypatch.delenv("STB_COPYWRITER_API_KEY", raising=False)
    get_settings.cache_clear()

    default_settings = get_settings()
    assert default_settings.stb_copywriter_base_url == ""
    assert isinstance(default_settings.stb_copywriter_api_key, SecretStr)
    assert default_settings.stb_copywriter_api_key.get_secret_value() == ""
    assert get_stb_copywriter_endpoint() is None

    monkeypatch.setenv("STB_COPYWRITER_BASE_URL", "https://stb.internal")
    get_settings.cache_clear()
    assert get_stb_copywriter_endpoint() is None

    monkeypatch.delenv("STB_COPYWRITER_BASE_URL", raising=False)
    monkeypatch.setenv("STB_COPYWRITER_API_KEY", "stb-secret-123")
    get_settings.cache_clear()
    assert get_stb_copywriter_endpoint() is None

    monkeypatch.setenv("STB_COPYWRITER_BASE_URL", "   ")
    monkeypatch.setenv("STB_COPYWRITER_API_KEY", "   ")
    get_settings.cache_clear()
    assert get_stb_copywriter_endpoint() is None


def test_endpoint_is_immutable_and_protects_secret(monkeypatch):
    secret = "stb-top-secret-token-999"
    monkeypatch.setenv("STB_COPYWRITER_BASE_URL", "https://stb.internal")
    monkeypatch.setenv("STB_COPYWRITER_API_KEY", secret)
    get_settings.cache_clear()

    settings = get_settings()
    assert secret not in repr(settings)

    endpoint = get_stb_copywriter_endpoint()
    assert isinstance(endpoint, StbCopywriterEndpoint)
    assert secret not in repr(endpoint)
    assert secret not in str(endpoint)

    with pytest.raises(FrozenInstanceError):
        endpoint.url = "https://other.internal/v1/chat/completions"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("raw_url", "expected_url"),
    [
        ("http://stb.internal:20129", "http://stb.internal:20129/v1/chat/completions"),
        ("http://stb.internal:20129/", "http://stb.internal:20129/v1/chat/completions"),
        ("http://stb.internal:20129/v1", "http://stb.internal:20129/v1/chat/completions"),
        ("http://stb.internal:20129/v1/", "http://stb.internal:20129/v1/chat/completions"),
        ("HTTPS://STB.Internal:8443/gw/v1/", "https://stb.internal:8443/gw/v1/chat/completions"),
        ("http://[::1]:20129/v1", "http://[::1]:20129/v1/chat/completions"),
    ],
)
def test_trusted_url_normalization(raw_url, expected_url):
    settings = Settings(
        stb_copywriter_base_url=raw_url,
        stb_copywriter_api_key="stb-secret-key",
    )
    endpoint = get_stb_copywriter_endpoint(settings)
    assert endpoint is not None
    assert endpoint.url == expected_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://stb.internal",
        "stb.internal:20129",
        "https:///v1",
        "http://user:secret-pass@stb.internal",
        "http://user@stb.internal/v1",
        "http://:secret-pass@stb.internal",
        "http://@stb.internal",
        "http://stb.internal?token=secret",
        "http://stb.internal?",
        "http://stb.internal#frag",
        "http://stb.internal#",
        "http://stb.internal/v2",
        "http://stb.internal/v1/chat/completions",
        "http://stb.internal/notv1",
        "http://stb.internal//v1",
        "http://stb.internal:99999",
        "http://stb.internal:",
        "http://stb.internal/v1\nX-Injected: 1",
        "http://stb.internal /v1",
    ],
)
def test_invalid_urls_raise_sanitized_unavailable(bad_url):
    secret = "stb-secret-key"
    settings = Settings(
        stb_copywriter_base_url=bad_url,
        stb_copywriter_api_key=secret,
    )
    with pytest.raises(StbCopywriterUnavailable) as exc_info:
        get_stb_copywriter_endpoint(settings)

    assert exc_info.value.kind == "invalid_url"
    assert secret not in str(exc_info.value)
    assert "secret-pass" not in str(exc_info.value)
    assert "user" not in str(exc_info.value)


def test_generate_stb_copy_sends_expected_request_and_client_options(monkeypatch):
    secret = "stb-live-test-key"
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.should.be.ignored:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.should.be.ignored:8888")

    endpoint = get_stb_copywriter_endpoint(
        Settings(
            stb_copywriter_base_url="https://stb.internal/v1/",
            stb_copywriter_api_key=secret,
        )
    )
    assert endpoint is not None

    seen_client_kwargs = {}
    seen_requests = []
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": '  {"headline": "OK"}  '}}]},
        )

    def fake_client(**kwargs):
        seen_client_kwargs.update(kwargs)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)

    result = generate_stb_copy(endpoint, "Write a breaking F1 caption.")
    assert result == '{"headline": "OK"}'
    assert len(seen_requests) == 1

    req = seen_requests[0]
    assert req.method == "POST"
    assert str(req.url) == "https://stb.internal/v1/chat/completions"
    assert req.headers["Authorization"] == f"Bearer {secret}"
    assert json.loads(req.content) == {
        "model": "auto",
        "messages": [{"role": "user", "content": "Write a breaking F1 caption."}],
    }

    assert seen_client_kwargs["follow_redirects"] is False
    assert seen_client_kwargs["trust_env"] is False
    timeout = seen_client_kwargs["timeout"]
    assert isinstance(timeout, httpx.Timeout)
    assert timeout.connect == pytest.approx(3.0)
    assert timeout.read == pytest.approx(30.0)


def test_http_429_maps_to_busy_single_attempt_and_no_leaks(monkeypatch, caplog):
    secret = "stb-secret-429"
    remote_leak = "UPSTREAM_429_INTERNAL_BODY_LEAK"
    endpoint = StbCopywriterEndpoint(
        url="https://stb.internal/v1/chat/completions",
        api_key=SecretStr(secret),
    )
    attempts = 0
    real_client = httpx.Client

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(429, text=remote_leak, headers={"Retry-After": "12"})

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as exc_info:
            generate_stb_copy(endpoint, "prompt")

    assert attempts == 1
    assert exc_info.value.kind == "busy"
    assert secret not in str(exc_info.value)
    assert remote_leak not in str(exc_info.value)
    assert secret not in caplog.text
    assert remote_leak not in caplog.text


@pytest.mark.parametrize(
    ("status_code", "expected_kind"),
    [
        (302, "http_error"),
        (400, "http_error"),
        (401, "http_error"),
        (403, "http_error"),
        (404, "http_error"),
        (500, "unavailable"),
        (502, "unavailable"),
        (503, "unavailable"),
    ],
)
def test_non_200_responses_translate_safely(monkeypatch, caplog, status_code, expected_kind):
    secret = "stb-secret-http"
    remote_leak = f"REMOTE_BODY_{status_code}_SECRET"
    endpoint = StbCopywriterEndpoint(
        url="https://stb.internal/v1/chat/completions",
        api_key=SecretStr(secret),
    )
    attempts = 0
    real_client = httpx.Client

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        headers = {"Location": "https://evil.test"} if status_code == 302 else {}
        return httpx.Response(status_code, text=remote_leak, headers=headers)

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as exc_info:
            generate_stb_copy(endpoint, "prompt")

    assert attempts == 1
    assert exc_info.value.kind == expected_kind
    assert secret not in str(exc_info.value)
    assert remote_leak not in str(exc_info.value)
    assert secret not in caplog.text
    assert remote_leak not in caplog.text


@pytest.mark.parametrize(
    ("exc_factory", "expected_kind"),
    [
        (lambda req: httpx.ReadTimeout("RAW_TIMEOUT_DETAIL_LEAK", request=req), "timeout"),
        (lambda req: httpx.ConnectTimeout("RAW_CONNECT_TIMEOUT_LEAK", request=req), "timeout"),
        (lambda req: httpx.ConnectError("RAW_CONNECT_ERROR_LEAK", request=req), "unavailable"),
        (lambda req: httpx.RemoteProtocolError("RAW_PROTOCOL_LEAK", request=req), "unavailable"),
    ],
)
def test_transport_exceptions_distinguish_timeout_from_unavailable(monkeypatch, caplog, exc_factory, expected_kind):
    secret = "stb-secret-transport"
    endpoint = StbCopywriterEndpoint(
        url="https://stb.internal/v1/chat/completions",
        api_key=SecretStr(secret),
    )
    attempts = 0
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise exc_factory(request)

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as exc_info:
            generate_stb_copy(endpoint, "prompt")

    assert attempts == 1
    assert exc_info.value.kind == expected_kind
    for leak in (secret, "RAW_TIMEOUT_DETAIL_LEAK", "RAW_CONNECT_TIMEOUT_LEAK", "RAW_CONNECT_ERROR_LEAK", "RAW_PROTOCOL_LEAK"):
        assert leak not in str(exc_info.value)
        assert leak not in caplog.text


def test_invalid_json_raises_malformed_response(monkeypatch, caplog):
    secret = "stb-secret-json"
    bad_body = "<<<INVALID_JSON_PAYLOAD_LEAK>>>"
    endpoint = StbCopywriterEndpoint(
        url="https://stb.internal/v1/chat/completions",
        api_key=SecretStr(secret),
    )
    real_client = httpx.Client

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: real_client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, text=bad_body)),
            **kw,
        ),
    )

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as exc_info:
            generate_stb_copy(endpoint, "prompt")

    assert exc_info.value.kind == "malformed_response"
    assert secret not in str(exc_info.value)
    assert bad_body not in str(exc_info.value)
    assert secret not in caplog.text
    assert bad_body not in caplog.text


@pytest.mark.parametrize(
    ("body", "expected_kind"),
    [
        ([], "malformed_response"),
        ({}, "malformed_response"),
        ({"choices": []}, "malformed_response"),
        ({"choices": ["not-a-dict"]}, "malformed_response"),
        ({"choices": [{}]}, "malformed_response"),
        ({"choices": [{"message": "not-a-dict"}]}, "malformed_response"),
        ({"choices": [{"message": {}}]}, "malformed_response"),
        ({"choices": [{"message": {"content": None}}]}, "malformed_response"),
        ({"choices": [{"message": {"content": 123}}]}, "malformed_response"),
        ({"choices": [{"message": {"content": ["part1"]}}]}, "malformed_response"),
        ({"choices": [{"message": {"content": ""}}]}, "empty_response"),
        ({"choices": [{"message": {"content": "   \n\t  "}}]}, "empty_response"),
    ],
)
def test_malformed_and_blank_content_rejected(monkeypatch, body, expected_kind):
    endpoint = StbCopywriterEndpoint(
        url="https://stb.internal/v1/chat/completions",
        api_key=SecretStr("stb-secret-content"),
    )
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: real_client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=body)),
            **kw,
        ),
    )

    with pytest.raises(StbCopywriterUnavailable) as exc_info:
        generate_stb_copy(endpoint, "prompt")

    assert exc_info.value.kind == expected_kind


@pytest.mark.parametrize("bad_idna_url", ["http://☃.com", "https://☃.internal/v1"])
def test_idna_invalid_url_rejected_without_raw_leak_or_network(monkeypatch, caplog, bad_idna_url):
    secret = "stb-secret-idna"
    settings = Settings(
        stb_copywriter_base_url=bad_idna_url,
        stb_copywriter_api_key=secret,
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as ep_exc:
            get_stb_copywriter_endpoint(settings)

    assert ep_exc.value.kind == "invalid_url"
    assert "☃" not in str(ep_exc.value)
    assert "IDNA" not in str(ep_exc.value)
    assert secret not in str(ep_exc.value)

    called = False

    def fail_transport(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        raise AssertionError("network transport must not be invoked")

    direct_endpoint = StbCopywriterEndpoint(
        url=f"{bad_idna_url.rstrip('/')}/chat/completions" if bad_idna_url.endswith("/v1") else f"{bad_idna_url}/v1/chat/completions",
        api_key=SecretStr(secret),
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as call_exc:
            generate_stb_copy(direct_endpoint, "prompt", transport=httpx.MockTransport(fail_transport))

    assert not called
    assert call_exc.value.kind == "invalid_url"
    assert "☃" not in str(call_exc.value)
    assert "IDNA" not in str(call_exc.value)
    assert secret not in str(call_exc.value)
    assert "☃" not in caplog.text
    assert secret not in caplog.text


def test_non_ascii_bearer_rejected_without_raw_leak_or_network(caplog):
    non_ascii_secret = "stb-secret-☃-tést"
    settings = Settings(
        stb_copywriter_base_url="https://stb.internal/v1",
        stb_copywriter_api_key=non_ascii_secret,
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as ep_exc:
            get_stb_copywriter_endpoint(settings)

    assert ep_exc.value.kind == "invalid_credentials"
    assert non_ascii_secret not in str(ep_exc.value)
    assert "ordinal" not in str(ep_exc.value)
    assert "tést" not in str(ep_exc.value)

    called = False

    def fail_transport(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        raise AssertionError("network transport must not be invoked")

    direct_endpoint = StbCopywriterEndpoint(
        url="https://stb.internal/v1/chat/completions",
        api_key=SecretStr(non_ascii_secret),
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as call_exc:
            generate_stb_copy(direct_endpoint, "prompt", transport=httpx.MockTransport(fail_transport))

    assert not called
    assert call_exc.value.kind == "invalid_credentials"
    assert non_ascii_secret not in str(call_exc.value)
    assert "ordinal" not in str(call_exc.value)
    assert "tést" not in str(call_exc.value)
    assert non_ascii_secret not in caplog.text
    assert "tést" not in caplog.text


@pytest.mark.parametrize(
    ("exc", "expected_kind", "raw_leak"),
    [
        (httpx.InvalidURL("Invalid IDNA hostname: '☃.com'"), "invalid_url", "☃.com"),
        (UnicodeEncodeError("ascii", "Bearer secret-tést", 0, 1, "ordinal not in range(128)"), "invalid_credentials", "secret-tést"),
    ],
)
def test_client_post_static_exceptions_translated_without_raw_leak(monkeypatch, caplog, exc, expected_kind, raw_leak):
    endpoint = StbCopywriterEndpoint(
        url="https://stb.internal/v1/chat/completions",
        api_key=SecretStr("stb-ascii-secret"),
    )

    class BrokenClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, *_args, **_kwargs):
            raise exc

    monkeypatch.setattr(httpx, "Client", BrokenClient)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(StbCopywriterUnavailable) as exc_info:
            generate_stb_copy(endpoint, "prompt")

    assert exc_info.value.kind == expected_kind
    assert raw_leak not in str(exc_info.value)
    assert raw_leak not in caplog.text
