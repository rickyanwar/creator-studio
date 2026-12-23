"""Unit and integration tests for direct public Facebook page fetching."""

from __future__ import annotations

import json
import logging
import sys
import threading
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
_RELAY_1 = "https://r1.example.workers.dev"
_RELAY_2 = "https://r2.example.workers.dev"
_RELAY_HOSTS = ("r1.example.workers.dev", "r2.example.workers.dev")


def _reset_direct_state(monkeypatch) -> None:
    """Fresh per-egress state, round-robin cursor and thread-local egress."""
    monkeypatch.setattr(svc, "_consecutive_blocks", {})
    monkeypatch.setattr(svc, "_backoff_level", {})
    monkeypatch.setattr(svc, "_paused_until", {})
    monkeypatch.setattr(svc, "_last_request_at", {})
    monkeypatch.setattr(svc, "_cursor", 0)
    monkeypatch.setattr(svc, "_thread_state", threading.local())


@pytest.fixture(autouse=True)
def _direct_state(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setenv("FACEBOOK_DIRECT_FETCH", "1")
    monkeypatch.delenv("FACEBOOK_DIRECT_RELAYS", raising=False)
    _reset_direct_state(monkeypatch)
    monkeypatch.setattr(svc, "_sleep", sleeps.append)
    return sleeps


@pytest.fixture
def relays(monkeypatch):
    """Two fake relays plus recording fakes for both transports; each call is logged as (egress, relay_url)."""
    monkeypatch.setenv("FACEBOOK_DIRECT_RELAYS", f"{_RELAY_1},{_RELAY_2}")
    calls: list[tuple[str, str | None]] = []
    responses: dict[str, object] = {}

    def _respond(egress: str, url: str):
        outcome = responses.get(egress)
        if outcome is None:
            return svc.DirectResponse(200, url, f"<html>{egress}</html>", 20)
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            return outcome(url)
        return outcome

    def fake_http_get(url: str) -> svc.DirectResponse:
        calls.append(("vps", None))
        return _respond("vps", url)

    def fake_relay_get(relay_url: str, url: str) -> svc.DirectResponse:
        egress = {_RELAY_1: "relay0", _RELAY_2: "relay1"}[relay_url]
        calls.append((egress, relay_url))
        return _respond(egress, url)

    monkeypatch.setattr(svc, "_http_get", fake_http_get)
    monkeypatch.setattr(svc, "_relay_get", fake_relay_get)
    return types.SimpleNamespace(calls=calls, responses=responses)


def _egresses_called(calls) -> list[str]:
    return [egress for egress, _ in calls]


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


def _install_fake_curl(monkeypatch, response_cls):
    session_calls: list[dict] = []
    get_calls: list[tuple[tuple, dict]] = []

    class FakeSession:
        def __init__(self, **kwargs):
            session_calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get(self, *args, **kwargs):
            get_calls.append((args, kwargs))
            return response_cls()

    fake_requests = types.ModuleType("curl_cffi.requests")
    fake_requests.Session = FakeSession
    fake_pkg = types.ModuleType("curl_cffi")
    fake_pkg.requests = fake_requests
    monkeypatch.setitem(sys.modules, "curl_cffi", fake_pkg)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", fake_requests)
    return session_calls, get_calls


# ── VPS-only behaviour (no relays configured) ────────────────────────────────


def test_200_returns_text_and_calls_http_get_once(monkeypatch):
    calls: list[str] = []

    def fake_get(url: str) -> svc.DirectResponse:
        calls.append(url)
        return svc.DirectResponse(200, url, "<html>public page</html>", 24)

    monkeypatch.setattr(svc, "_http_get", fake_get)

    assert svc.fetch_facebook_html(_GRID_URL) == "<html>public page</html>"
    assert calls == [_GRID_URL]


def test_real_http_get_builds_chrome_session_without_proxy_or_ua(monkeypatch):
    class FakeResponse:
        status_code = 200
        url = _GRID_URL
        text = "<html>ok</html>"
        content = b"<html>ok</html>"

    session_calls, get_calls = _install_fake_curl(monkeypatch, FakeResponse)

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
    assert svc._consecutive_blocks["vps"] == 1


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
        assert svc._consecutive_blocks["vps"] == 0
        assert svc._backoff_level["vps"] == idx
        assert svc._paused_until["vps"] == now[0] + pause_seconds
        assert svc.is_enabled() is False

        # While paused, no HTTP request is made.
        assert svc.fetch_facebook_html(_GRID_URL) is None
        assert calls - calls_before == 3

        now[0] += pause_seconds
        assert svc.is_enabled() is True


def test_record_parse_hit_resets_backoff_level(monkeypatch):
    now = [1000.0]
    status = [500]

    monkeypatch.setattr(svc.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(svc, "_http_get", lambda url: svc.DirectResponse(status[0], url, "err", 3))

    for _ in range(3):
        assert svc.fetch_facebook_html(_GRID_URL) is None
    assert svc._backoff_level["vps"] == 1
    assert svc._paused_until["vps"] == 1120.0

    now[0] = 1120.0
    assert svc.is_enabled() is True

    # A clean parse after a successful fetch resets that egress.
    status[0] = 200
    assert svc.fetch_facebook_html(_GRID_URL) == "err"
    svc.record_parse_hit()
    assert svc._consecutive_blocks["vps"] == 0
    assert svc._backoff_level["vps"] == 0

    status[0] = 500
    for _ in range(3):
        assert svc.fetch_facebook_html(_GRID_URL) is None
    assert svc._backoff_level["vps"] == 1
    assert svc._paused_until["vps"] == 1240.0


def test_record_without_successful_fetch_is_a_no_op(monkeypatch):
    monkeypatch.setattr(svc, "_http_get", lambda url: svc.DirectResponse(500, url, "err", 3))

    assert svc.fetch_facebook_html(_GRID_URL) is None
    svc.record_parse_miss()
    svc.record_parse_hit()
    assert svc._consecutive_blocks == {"vps": 1}


def test_oversized_body_returns_none_and_does_not_count(monkeypatch):
    monkeypatch.setattr(
        svc,
        "_http_get",
        lambda url: svc.DirectResponse(200, url, "x", svc._MAX_BYTES + 1),
    )

    assert svc.fetch_facebook_html(_GRID_URL) is None
    assert svc._consecutive_blocks.get("vps", 0) == 0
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
    def fail_if_called(*args) -> svc.DirectResponse:
        raise AssertionError("HTTP request should not be made")

    monkeypatch.setenv("FACEBOOK_DIRECT_RELAYS", f"{_RELAY_1},{_RELAY_2}")
    monkeypatch.setattr(svc, "_http_get", fail_if_called)
    monkeypatch.setattr(svc, "_relay_get", fail_if_called)
    assert svc.fetch_facebook_html(bad_url) is None
    assert svc._consecutive_blocks == {}
    assert svc._cursor == 0


def test_env_switch_zero_disables_without_request(monkeypatch):
    monkeypatch.setenv("FACEBOOK_DIRECT_FETCH", "0")
    monkeypatch.setenv("FACEBOOK_DIRECT_RELAYS", f"{_RELAY_1},{_RELAY_2}")

    def fail_if_called(*args) -> svc.DirectResponse:
        raise AssertionError("HTTP request should not be made")

    monkeypatch.setattr(svc, "_http_get", fail_if_called)
    monkeypatch.setattr(svc, "_relay_get", fail_if_called)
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


# ── Relay configuration and rotation ─────────────────────────────────────────


def test_no_relays_configured_uses_only_vps(monkeypatch):
    calls: list[str] = []

    def fake_get(url: str) -> svc.DirectResponse:
        calls.append(url)
        return svc.DirectResponse(200, url, "<html>ok</html>", 15)

    def fail_if_called(*args) -> svc.DirectResponse:
        raise AssertionError("relay should not be used")

    monkeypatch.setattr(svc, "_http_get", fake_get)
    monkeypatch.setattr(svc, "_relay_get", fail_if_called)

    for _ in range(3):
        assert svc.fetch_facebook_html(_GRID_URL) == "<html>ok</html>"
    assert calls == [_GRID_URL] * 3
    assert svc._egresses() == [("vps", None)]


def test_invalid_blank_and_http_relay_entries_are_ignored(monkeypatch):
    monkeypatch.setenv(
        "FACEBOOK_DIRECT_RELAYS",
        f" , http://r0.example.workers.dev, {_RELAY_1} ,not-a-url,https://,ftp://x.example.dev,https://a b.dev,",
    )
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(svc, "_http_get", lambda url: calls.append(("vps", None)) or svc.DirectResponse(200, url, "v", 1))
    monkeypatch.setattr(
        svc, "_relay_get", lambda relay_url, url: calls.append(("relay", relay_url)) or svc.DirectResponse(200, url, "r", 1)
    )

    assert svc._relay_urls() == (_RELAY_1,)
    assert svc._egresses() == [("vps", None), ("relay0", _RELAY_1)]

    assert svc.fetch_facebook_html(_GRID_URL) == "v"
    assert svc.fetch_facebook_html(_GRID_URL) == "r"
    assert svc.fetch_facebook_html(_GRID_URL) == "v"
    assert calls == [("vps", None), ("relay", _RELAY_1), ("vps", None)]


def test_round_robin_uses_vps_then_relays_in_env_order(relays):
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>vps</html>"
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>relay0</html>"
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>relay1</html>"
    assert relays.calls == [("vps", None), ("relay0", _RELAY_1), ("relay1", _RELAY_2)]

    assert svc.fetch_facebook_html(_GRID_URL) == "<html>vps</html>"
    assert _egresses_called(relays.calls)[-1] == "vps"


def test_pacing_is_per_egress(relays, _direct_state):
    for _ in range(3):
        assert svc.fetch_facebook_html(_GRID_URL) is not None
    # Different egresses need no gap between them.
    assert _direct_state == []

    # Back on the VPS: its own last request is recent, so it waits.
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>vps</html>"
    assert len(_direct_state) == 1
    assert 0.0 < _direct_state[0] <= 10.0


@pytest.mark.parametrize(
    "outcome",
    [
        svc.DirectResponse(500, _GRID_URL, "error", 5),
        svc.DirectResponse(302, _GRID_URL, "", 0),
        svc.DirectResponse(403, _GRID_URL, "forbidden", 9),
        svc.DirectResponse(200, _GRID_URL, '<html><form id="login_form"></form></html>', 42),
        svc.DirectResponse(200, _GRID_URL, "<html>You're Temporarily Blocked</html>", 39),
        RuntimeError("relay timeout"),
    ],
)
def test_relay_block_counts_only_for_that_relay(monkeypatch, relays, outcome):
    monkeypatch.setattr(svc, "_cursor", 1)
    relays.responses["relay0"] = outcome

    assert svc.fetch_facebook_html(_GRID_URL) is None
    assert _egresses_called(relays.calls) == ["relay0"]
    assert svc._consecutive_blocks == {"relay0": 1}


@pytest.mark.parametrize("marker", ["viewer_image", "reaction_count"])
def test_relay_login_form_with_photo_data_is_not_a_block(monkeypatch, relays, marker):
    monkeypatch.setattr(svc, "_cursor", 1)
    body = f'<html><form id="login_form"></form><script>{{"{marker}": 1}}</script></html>'
    relays.responses["relay0"] = svc.DirectResponse(200, _GRID_URL, body, len(body))

    assert svc.fetch_facebook_html(_GRID_URL) == body
    assert svc._consecutive_blocks == {}


def test_three_relay_blocks_pause_only_that_relay(monkeypatch, relays):
    now = [1000.0]
    monkeypatch.setattr(svc.time, "monotonic", lambda: now[0])
    relays.responses["relay0"] = svc.DirectResponse(429, _GRID_URL, "rate limited", 12)

    results = [svc.fetch_facebook_html(_GRID_URL) for _ in range(9)]
    assert results == ["<html>vps</html>", None, "<html>relay1</html>"] * 3
    assert svc._backoff_level == {"relay0": 1}
    assert svc._paused_until == {"relay0": 1120.0}
    assert svc._consecutive_blocks.get("vps", 0) == 0
    assert svc._consecutive_blocks.get("relay1", 0) == 0
    assert svc.is_enabled() is True

    relays.calls.clear()
    for _ in range(4):
        assert svc.fetch_facebook_html(_GRID_URL) is not None
    assert _egresses_called(relays.calls) == ["vps", "relay1", "vps", "relay1"]

    # Once the pause ends, relay0 rejoins the rotation.
    now[0] = 1120.0
    relays.calls.clear()
    relays.responses.pop("relay0")
    for _ in range(3):
        assert svc.fetch_facebook_html(_GRID_URL) is not None
    assert sorted(_egresses_called(relays.calls)) == ["relay0", "relay1", "vps"]


def test_all_egresses_paused_returns_none_without_request(monkeypatch, relays):
    now = [1000.0]
    monkeypatch.setattr(svc.time, "monotonic", lambda: now[0])
    for egress in ("vps", "relay0", "relay1"):
        relays.responses[egress] = svc.DirectResponse(429, _GRID_URL, "rate limited", 12)

    for _ in range(9):
        assert svc.fetch_facebook_html(_GRID_URL) is None
    assert len(relays.calls) == 9
    assert svc._paused_until == {"vps": 1120.0, "relay0": 1120.0, "relay1": 1120.0}
    assert svc.is_enabled() is False

    assert svc.fetch_facebook_html(_GRID_URL) is None
    assert len(relays.calls) == 9


def test_parse_hit_and_miss_apply_to_last_fetch_egress(relays):
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>vps</html>"
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>relay0</html>"
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>relay1</html>"

    svc.record_parse_miss()
    assert svc._consecutive_blocks == {"relay1": 1}

    assert svc.fetch_facebook_html(_GRID_URL) == "<html>vps</html>"
    svc.record_parse_miss()
    assert svc._consecutive_blocks == {"relay1": 1, "vps": 1}

    assert svc.fetch_facebook_html(_GRID_URL) == "<html>relay0</html>"
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>relay1</html>"
    svc.record_parse_hit()
    assert svc._consecutive_blocks == {"relay1": 0, "vps": 1}
    assert svc._backoff_level == {"relay1": 0}


def test_parse_record_in_another_thread_does_not_use_this_threads_egress(relays):
    assert svc.fetch_facebook_html(_GRID_URL) == "<html>vps</html>"

    worker = threading.Thread(target=svc.record_parse_miss)
    worker.start()
    worker.join()
    assert svc._consecutive_blocks == {}

    svc.record_parse_miss()
    assert svc._consecutive_blocks == {"vps": 1}


def test_grid_miss_on_relay_counts_for_that_relay_only(monkeypatch, relays):
    relays.responses["vps"] = lambda url: svc.DirectResponse(200, url, _raw_grid_html("101"), 500)
    relays.responses["relay0"] = svc.DirectResponse(200, _GRID_URL, "<html><body>no photos</body></html>", 35)
    relays.responses["relay1"] = svc.DirectResponse(200, _GRID_URL, "<html><body>no photos</body></html>", 35)
    jina_fetch = MagicMock(return_value=_compact_grid_html("303"))
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", jina_fetch)

    fbids = [photo_svc.fetch_photo_candidates("gpfansglobal", limit=5)[0].fbid for _ in range(3)]
    assert fbids == ["101", "303", "303"]
    assert _egresses_called(relays.calls) == ["vps", "relay0", "relay1"]
    assert jina_fetch.call_count == 2
    assert svc._consecutive_blocks == {"vps": 0, "relay0": 1, "relay1": 1}


def test_real_relay_get_builds_request_through_relay(monkeypatch):
    class FakeResponse:
        status_code = 200
        url = _RELAY_1
        text = "<html>relayed</html>"
        content = b"<html>relayed</html>"

    session_calls, get_calls = _install_fake_curl(monkeypatch, FakeResponse)

    resp = svc._relay_get(_RELAY_1, _GRID_URL)
    assert resp == svc.DirectResponse(
        status_code=200,
        final_url=_GRID_URL,
        text="<html>relayed</html>",
        size=len(b"<html>relayed</html>"),
    )
    assert session_calls == [{"impersonate": "chrome", "trust_env": False}]
    assert len(get_calls) == 1
    args, kwargs = get_calls[0]
    called_url = args[0] if args else kwargs["url"]
    assert called_url == _RELAY_1
    assert kwargs["headers"]["x-relay-target"] == "https://www.facebook.com"
    assert kwargs["headers"]["x-relay-path"] == "/gpfansglobal/photos"
    for name, value in svc.DIRECT_HEADERS.items():
        assert kwargs["headers"][name] == value
    assert "User-Agent" not in kwargs["headers"]
    assert "proxies" not in kwargs
    assert kwargs["allow_redirects"] is False
    assert kwargs["timeout"] == svc._TIMEOUT_SECONDS


def test_real_relay_get_keeps_the_query_in_relay_path(monkeypatch):
    class FakeResponse:
        status_code = 200
        url = _RELAY_2
        text = "ok"
        content = b"ok"

    _, get_calls = _install_fake_curl(monkeypatch, FakeResponse)
    url = "https://www.facebook.com/profile.php?id=123&sk=photos"

    resp = svc._relay_get(_RELAY_2, url)
    assert resp.final_url == url
    _, kwargs = get_calls[0]
    assert kwargs["headers"]["x-relay-path"] == "/profile.php?id=123&sk=photos"


def test_logs_never_contain_relay_urls(monkeypatch, relays, caplog):
    caplog.set_level(logging.DEBUG, logger=svc.__name__)
    now = [1000.0]
    monkeypatch.setattr(svc.time, "monotonic", lambda: now[0])
    relays.responses["relay0"] = RuntimeError(f"connect to {_RELAY_1} failed")
    relays.responses["relay1"] = svc.DirectResponse(403, _GRID_URL, f"denied by {_RELAY_2}", 30)

    for _ in range(9):
        svc.fetch_facebook_html(_GRID_URL)
    svc.fetch_facebook_html(_GRID_URL)
    svc.record_parse_miss()

    assert svc._paused_until.keys() == {"relay0", "relay1"}
    text = caplog.text
    assert "relay0" in text and "relay1" in text
    for host in _RELAY_HOSTS:
        assert host not in text
    for record in caplog.records:
        assert all(host not in record.getMessage() for host in _RELAY_HOSTS)


# ── Grid / post integration ──────────────────────────────────────────────────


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
    assert svc._consecutive_blocks.get("vps", 0) == 0
    assert svc.is_enabled() is True
