"""Unit and integration tests for direct public Facebook page fetching."""

from __future__ import annotations

import json
import sys
import types
from unittest.mock import MagicMock

import pytest

from app.services import facebook_direct_fetch as svc
from app.services import facebook_photo_engagement as engagement_svc
from app.services import facebook_photo_source as photo_svc
from app.services.facebook_photo_engagement import FacebookPhotoEngagement
from app.services.facebook_photo_source import FacebookPhotoCandidate

_GRID_URL = "https://www.facebook.com/gpfansglobal/photos"
_VIEWER_URL = "https://scontent.example.fbcdn.net/full.jpg?stp=dst-jpg_tt6&oh=sig"
_PHOTO_ID = "1504747958471921"
_POST_CANONICAL = "https://www.facebook.com/GPfanscom/posts/1504747998471917"


@pytest.fixture(autouse=True)
def _direct_state(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setenv("FACEBOOK_DIRECT_FETCH", "1")
    monkeypatch.setattr(svc, "_consecutive_blocks", 0)
    monkeypatch.setattr(svc, "_backoff_level", 0)
    monkeypatch.setattr(svc, "_paused_until", 0.0)
    monkeypatch.setattr(svc, "_last_request_at", 0.0)
    monkeypatch.setattr(svc, "_sleep", sleeps.append)
    return sleeps


def _grid_payload(fbid: str) -> dict:
    return {
        "__typename": "TimelineAppCollectionPhotosRenderer",
        "collection": {
            "pageItems": {
                "edges": [
                    {
                        "node": {
                            "node": {
                                "__typename": "Photo",
                                "id": fbid,
                                "accessibility_caption": "Driver shot",
                                "viewer_image": {"uri": _VIEWER_URL, "width": 1080, "height": 1920},
                            }
                        }
                    }
                ]
            }
        },
    }


def _raw_grid_html(fbid: str) -> str:
    return f'<html><body><script type="application/json" data-sjs>{json.dumps(_grid_payload(fbid))}</script></body></html>'


def _compact_grid_html(fbid: str) -> str:
    return f'<html><body><pre id="studio-compact-reader-result">{json.dumps({"payload": [_grid_payload(fbid)]})}</pre></body></html>'


def test_200_returns_text_and_calls_http_get_once(monkeypatch):
    calls: list[str] = []

    def fake_get(url: str) -> svc.DirectResponse:
        calls.append(url)
        return svc.DirectResponse(200, url, "<html>public page</html>", 24)

    monkeypatch.setattr(svc, "_http_get", fake_get)

    assert svc.fetch_facebook_html(_GRID_URL) == "<html>public page</html>"
    assert calls == [_GRID_URL]


def test_real_http_get_builds_chrome_session_without_proxy_or_ua(monkeypatch):
    session_calls: list[dict] = []
    get_calls: list[tuple[tuple, dict]] = []

    class FakeResponse:
        status_code = 200
        url = _GRID_URL
        text = "<html>ok</html>"
        content = b"<html>ok</html>"

    class FakeSession:
        def __init__(self, **kwargs):
            session_calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, *args, **kwargs):
            get_calls.append((args, kwargs))
            return FakeResponse()

    fake_requests = types.ModuleType("curl_cffi.requests")
    fake_requests.Session = FakeSession
    fake_pkg = types.ModuleType("curl_cffi")
    fake_pkg.requests = fake_requests
    monkeypatch.setitem(sys.modules, "curl_cffi", fake_pkg)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", fake_requests)

    resp = svc._http_get(_GRID_URL)
    assert resp == svc.DirectResponse(
        status_code=200,
        final_url=_GRID_URL,
        text="<html>ok</html>",
        size=len(b"<html>ok</html>"),
    )
    assert session_calls == [{"impersonate": "chrome", "trust_env": False}]
    assert len(get_calls) == 1
    args, kwargs = get_calls[0]
    assert args == (_GRID_URL,)
    assert "proxies" not in kwargs
    assert "User-Agent" not in kwargs["headers"]
    assert "sec-ch-ua" not in kwargs["headers"]
    assert "sec-ch-ua-mobile" not in kwargs["headers"]
    assert "sec-ch-ua-platform" not in kwargs["headers"]


@pytest.mark.parametrize(
    "outcome",
    [
        svc.DirectResponse(200, "https://www.facebook.com/login/?next=foo", "<html>Log in</html>", 19),
        svc.DirectResponse(200, "https://www.facebook.com/checkpoint/123", "<html>Check</html>", 18),
        svc.DirectResponse(200, "https://www.facebook.com/recover/initiate", "<html>Recover</html>", 20),
        svc.DirectResponse(200, "https://m.facebook.com/gpfansglobal/photos", "<html>Mobile</html>", 19),
        svc.DirectResponse(500, _GRID_URL, "error", 5),
        svc.DirectResponse(429, _GRID_URL, "too many requests", 17),
        svc.DirectResponse(200, _GRID_URL, "<html>You're Temporarily Blocked</html>", 39),
        svc.DirectResponse(200, _GRID_URL, "<html>Rate Limit Exceeded</html>", 32),
        RuntimeError("curl timeout"),
    ],
)
def test_real_blocks_return_none_and_count(monkeypatch, outcome):
    def fake_get(url: str) -> svc.DirectResponse:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(svc, "_http_get", fake_get)

    assert svc.fetch_facebook_html(_GRID_URL) is None
    assert svc._consecutive_blocks == 1


def test_escalating_backoff_pauses_and_stops_requests(monkeypatch):
    now = [1000.0]
    calls = 0

    def fake_get(url: str) -> svc.DirectResponse:
        nonlocal calls
        calls += 1
        return svc.DirectResponse(429, url, "rate limited", 12)

    monkeypatch.setattr(svc.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(svc, "_http_get", fake_get)

    expected_pauses = [120, 300, 600, 900, 900]
    for idx, pause_seconds in enumerate(expected_pauses, start=1):
        calls_before = calls
        for _ in range(3):
            assert svc.fetch_facebook_html(_GRID_URL) is None
        assert calls - calls_before == 3
        assert svc._consecutive_blocks == 0
        assert svc._backoff_level == idx
        assert svc._paused_until == now[0] + pause_seconds
        assert svc.is_enabled() is False

        # While paused, no HTTP request is made.
        assert svc.fetch_facebook_html(_GRID_URL) is None
        assert calls - calls_before == 3

        now[0] += pause_seconds
        assert svc.is_enabled() is True


def test_record_parse_hit_resets_backoff_level(monkeypatch):
    now = [1000.0]

    monkeypatch.setattr(svc.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(svc, "_http_get", lambda url: svc.DirectResponse(500, url, "err", 3))

    for _ in range(3):
        assert svc.fetch_facebook_html(_GRID_URL) is None
    assert svc._backoff_level == 1
    assert svc._paused_until == 1120.0

    now[0] = 1120.0
    assert svc.is_enabled() is True

    svc.record_parse_hit()
    assert svc._consecutive_blocks == 0
    assert svc._backoff_level == 0

    for _ in range(3):
        assert svc.fetch_facebook_html(_GRID_URL) is None
    assert svc._backoff_level == 1
    assert svc._paused_until == 1240.0


def test_oversized_body_returns_none_and_does_not_count(monkeypatch):
    monkeypatch.setattr(
        svc,
        "_http_get",
        lambda url: svc.DirectResponse(200, url, "x", svc._MAX_BYTES + 1),
    )

    assert svc.fetch_facebook_html(_GRID_URL) is None
    assert svc._consecutive_blocks == 0
    assert svc.is_enabled() is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://www.facebook.com/gpfansglobal/photos",
        "https://facebook.com/gpfansglobal/photos",
        "https://m.facebook.com/gpfansglobal/photos",
        "https://example.com/gpfansglobal/photos",
        "not-a-url",
    ],
)
def test_non_facebook_and_http_urls_return_none_without_request(monkeypatch, bad_url):
    def fail_if_called(url: str) -> svc.DirectResponse:
        raise AssertionError("HTTP request should not be made")

    monkeypatch.setattr(svc, "_http_get", fail_if_called)
    assert svc.fetch_facebook_html(bad_url) is None
    assert svc._consecutive_blocks == 0


def test_env_switch_zero_disables_without_request(monkeypatch):
    monkeypatch.setenv("FACEBOOK_DIRECT_FETCH", "0")

    def fail_if_called(url: str) -> svc.DirectResponse:
        raise AssertionError("HTTP request should not be made")

    monkeypatch.setattr(svc, "_http_get", fail_if_called)
    assert svc.is_enabled() is False
    assert svc.fetch_facebook_html(_GRID_URL) is None


def test_pacing_sleeps_between_consecutive_requests(monkeypatch, _direct_state):
    monkeypatch.setattr(
        svc,
        "_http_get",
        lambda url: svc.DirectResponse(200, url, "<html>ok</html>", 15),
    )

    assert svc.fetch_facebook_html(_GRID_URL) == "<html>ok</html>"
    assert _direct_state == []

    assert svc.fetch_facebook_html(_GRID_URL) == "<html>ok</html>"
    assert len(_direct_state) == 1
    assert 0.0 < _direct_state[0] <= 10.0


def test_grid_direct_hit_skips_jina(monkeypatch):
    monkeypatch.setattr(svc, "fetch_facebook_html", MagicMock(return_value=_raw_grid_html("101")))
    jina_fetch = MagicMock(side_effect=AssertionError("Jina should not be called"))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", jina_fetch)

    candidates = photo_svc.fetch_photo_candidates("gpfansglobal", limit=5)
    assert candidates == [
        FacebookPhotoCandidate(fbid="101", image_url=_VIEWER_URL, alt_text="Driver shot", viewer_size=(1080, 1920))
    ]
    jina_fetch.assert_not_called()


def test_grid_direct_none_falls_back_to_jina(monkeypatch):
    monkeypatch.setattr(svc, "fetch_facebook_html", MagicMock(return_value=None))
    jina_fetch = MagicMock(return_value=_compact_grid_html("202"))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", jina_fetch)

    candidates = photo_svc.fetch_photo_candidates("gpfansglobal", limit=5)
    assert candidates == [
        FacebookPhotoCandidate(fbid="202", image_url=_VIEWER_URL, alt_text="Driver shot", viewer_size=(1080, 1920))
    ]
    assert jina_fetch.call_count == 1


def test_grid_direct_html_without_photos_counts_as_block_and_falls_back_to_jina(monkeypatch):
    monkeypatch.setattr(svc, "_http_get", lambda url: svc.DirectResponse(200, url, "<html><body>no photos</body></html>", 35))
    jina_fetch = MagicMock(return_value=_compact_grid_html("303"))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", jina_fetch)

    for _ in range(3):
        candidates = photo_svc.fetch_photo_candidates("gpfansglobal", limit=5)
        assert candidates == [
            FacebookPhotoCandidate(fbid="303", image_url=_VIEWER_URL, alt_text="Driver shot", viewer_size=(1080, 1920))
        ]
    assert jina_fetch.call_count == 3
    assert svc.is_enabled() is False


def test_post_direct_hit_skips_jina(monkeypatch):
    expected = FacebookPhotoEngagement(post_url=_POST_CANONICAL, likes=77, comments=3, reactions=102)
    monkeypatch.setattr(engagement_svc, "_redis_client", lambda: None)
    monkeypatch.setattr(svc, "_http_get", lambda url: svc.DirectResponse(200, url, "<html>direct</html>", 19))
    monkeypatch.setattr(engagement_svc, "parse_photo_engagement", MagicMock(return_value=expected))
    jina_post = MagicMock(side_effect=AssertionError("Jina should not be called"))
    monkeypatch.setattr(engagement_svc, "_fetch_post_html", jina_post)

    assert engagement_svc.fetch_photo_engagement("GPfanscom", _PHOTO_ID) == expected
    jina_post.assert_not_called()


def test_post_direct_parse_none_does_not_count_and_falls_back_to_jina(monkeypatch):
    expected = FacebookPhotoEngagement(post_url=_POST_CANONICAL, likes=77, comments=3, reactions=102)
    monkeypatch.setattr(engagement_svc, "_redis_client", lambda: None)
    monkeypatch.setattr(svc, "_http_get", lambda url: svc.DirectResponse(200, url, "<html>partial</html>", 20))
    jina_post = MagicMock(return_value="<html>jina</html>")
    monkeypatch.setattr(engagement_svc, "_fetch_post_html", jina_post)
    monkeypatch.setattr(
        engagement_svc,
        "parse_photo_engagement",
        MagicMock(side_effect=[None, expected] * 5),
    )

    for _ in range(5):
        assert engagement_svc.fetch_photo_engagement("GPfanscom", _PHOTO_ID) == expected

    assert jina_post.call_count == 5
    assert svc._consecutive_blocks == 0
    assert svc.is_enabled() is True
