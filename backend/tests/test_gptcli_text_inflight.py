"""Tests for the per-profile Redis in-flight guard in gptcli_client.generate_text."""

from types import SimpleNamespace
import threading
from unittest.mock import MagicMock, patch

import httpx
import pytest
import redis

from app.services import gptcli_client, news_copywriter
from app.services.gptcli_client import (
    _RELEASE_LUA,
    GptcliConfig,
    GptcliTextEndpoint,
    generate_text,
    mark_news_sleeping,
    news_sleep_until,
    wait_for_text_slot,
)
from app.services.prompt_polish import PolishUnavailable


class _FakeRedis:
    """Minimal dict-backed Redis stub supporting nx/ex set, get, delete, and compare-and-delete eval."""

    def __init__(self):
        self._data: dict[str, str] = {}
        self._ttl: dict[str, int] = {}
        self._lock = threading.Lock()
        self.eval_calls: list[tuple] = []

    def get(self, key: str):
        with self._lock:
            return self._data.get(key)

    def exists(self, *keys: str) -> int:
        with self._lock:
            return sum(1 for k in keys if k in self._data)

    def set(self, key: str, value, nx: bool = False, ex: int | None = None):
        with self._lock:
            if nx and key in self._data:
                return None
            self._data[key] = str(value)
            if ex is not None:
                self._ttl[key] = ex
            return True

    def delete(self, *keys: str):
        with self._lock:
            deleted = 0
            for k in keys:
                if k in self._data:
                    self._data.pop(k, None)
                    self._ttl.pop(k, None)
                    deleted += 1
            return deleted

    def eval(self, script: str, numkeys: int, *keys_and_args):
        with self._lock:
            self.eval_calls.append((script, numkeys, *keys_and_args))
            assert script == _RELEASE_LUA
            assert numkeys == 1
            key, expected = keys_and_args[0], str(keys_and_args[1])
            if self._data.get(key) == expected:
                self._data.pop(key, None)
                self._ttl.pop(key, None)
                return 1
            return 0


def _endpoint(profile: str = "kedua") -> GptcliTextEndpoint:
    return GptcliTextEndpoint("http://localhost:8101", "test-secret-token", profile)


def _ok_response(profile: str = "kedua", thread: str = "news-copy-f1") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "text": '{"title":"Headline","caption":"Caption"}',
            "gptcli": {"profile": profile, "thread": thread, "duration_s": 12.5},
        },
    )


def test_second_concurrent_call_fails_fast_with_chatgpt_inflight_without_http():
    fake = _FakeRedis()
    ep = _endpoint("kedua")
    entered = threading.Event()
    release_first = threading.Event()
    first_result = {}

    def slow_post(url, **kwargs):
        entered.set()
        release_first.wait(timeout=5)
        return _ok_response("kedua", "news-copy-f1")

    second_post = MagicMock()

    with patch("app.services.gptcli_client._redis", return_value=fake):
        def run_first():
            first_result["resp"] = generate_text(
                ep,
                "prompt 1",
                request_id="news-copy-req-1",
                max_wait_s=240,
                news_thread="news-copy-f1",
                http_post=slow_post,
            )

        t = threading.Thread(target=run_first)
        t.start()
        assert entered.wait(timeout=2)

        assert fake.get("gptcli:text_inflight:kedua") == "news-copy-req-1"
        assert fake._ttl["gptcli:text_inflight:kedua"] == 240 + 90

        with pytest.raises(PolishUnavailable) as exc_info:
            generate_text(
                ep,
                "prompt 2",
                request_id="news-copy-req-2",
                max_wait_s=240,
                news_thread="news-copy-f1",
                http_post=second_post,
            )

        assert exc_info.value.kind == "chatgpt_inflight"
        assert "another ChatGPT text job is in flight on this profile" in str(exc_info.value)
        second_post.assert_not_called()
        assert fake.get("gptcli:text_inflight:kedua") == "news-copy-req-1"

        release_first.set()
        t.join(timeout=5)

    assert first_result["resp"].account == "chatgpt:kedua"
    assert fake.get("gptcli:text_inflight:kedua") is None


def test_success_releases_key_with_compare_and_delete():
    fake = _FakeRedis()
    ep = _endpoint("kedua")

    def ok_post(url, **kwargs):
        assert fake.get("gptcli:text_inflight:kedua") == "news-copy-ok"
        return _ok_response("kedua", "news-copy-motogp")

    with patch("app.services.gptcli_client._redis", return_value=fake):
        resp = generate_text(
            ep,
            "prompt",
            request_id="news-copy-ok",
            news_thread="news-copy-motogp",
            http_post=ok_post,
        )

    assert resp.text
    assert fake.get("gptcli:text_inflight:kedua") is None
    assert len(fake.eval_calls) == 1
    assert fake.eval_calls[0][2:] == ("gptcli:text_inflight:kedua", "news-copy-ok")


@pytest.mark.parametrize(
    ("status_code", "body", "expected_kind"),
    [
        (429, {"error": {"type": "queue_full", "message": "busy"}}, "chatgpt_busy"),
        (503, {"error": {"type": "sleeping", "message": "sleeping"}}, "chatgpt_sleeping"),
        (404, {"error": {"type": "disabled", "message": "disabled"}}, "chatgpt_disabled"),
        (502, {"error": {"type": "refused", "message": "refused"}}, "chatgpt_refused"),
        (500, {"error": {"type": "internal", "message": "bad reply"}}, "chatgpt_failed"),
        (200, {"text": "bad", "gptcli": {"profile": "utama", "thread": "news-copy-f1"}}, "chatgpt_failed"),
    ],
)
def test_definite_serve_error_releases_key(status_code, body, expected_kind):
    fake = _FakeRedis()
    ep = _endpoint("kedua")
    resp = httpx.Response(status_code, json=body)

    with patch("app.services.gptcli_client._redis", return_value=fake):
        with pytest.raises(PolishUnavailable) as exc_info:
            generate_text(
                ep,
                "prompt",
                request_id="news-copy-err",
                news_thread="news-copy-f1",
                http_post=lambda url, **kw: resp,
            )

    assert exc_info.value.kind == expected_kind
    assert fake.get("gptcli:text_inflight:kedua") is None


def test_read_timeout_leaves_key_set():
    fake = _FakeRedis()
    ep = _endpoint("kedua")

    def timeout_post(url, **kwargs):
        raise httpx.ReadTimeout("read timed out")

    with patch("app.services.gptcli_client._redis", return_value=fake), \
         patch("app.services.gptcli_client.job_status", return_value=None):
        with pytest.raises(PolishUnavailable) as exc_info:
            generate_text(
                ep,
                "prompt",
                request_id="news-copy-timeout",
                max_wait_s=240,
                news_thread="news-copy-f1",
                http_post=timeout_post,
            )

    assert exc_info.value.kind == "chatgpt_unreachable"
    assert fake.get("gptcli:text_inflight:kedua") == "news-copy-timeout"
    assert fake._ttl["gptcli:text_inflight:kedua"] == 330
    assert fake.eval_calls == []


def test_follow_loop_waited_timeout_leaves_key_set():
    fake = _FakeRedis()
    ep = _endpoint("kedua")

    def timeout_post(url, **kwargs):
        raise httpx.ReadTimeout("read timed out")

    with patch("app.services.gptcli_client._redis", return_value=fake), \
         patch("app.services.gptcli_client.time.monotonic", side_effect=[0.0, 241.0]):
        with pytest.raises(PolishUnavailable) as exc_info:
            generate_text(
                ep,
                "prompt",
                request_id="news-copy-waited",
                max_wait_s=240,
                news_thread="news-copy-f1",
                http_post=timeout_post,
            )

    assert exc_info.value.kind == "chatgpt_unreachable"
    assert "waited 240 s" in str(exc_info.value)
    assert fake.get("gptcli:text_inflight:kedua") == "news-copy-waited"
    assert fake.eval_calls == []


def test_another_profile_is_not_blocked():
    fake = _FakeRedis()
    fake.set("gptcli:text_inflight:kedua", "news-copy-other", nx=True, ex=330)
    ep_ketiga = _endpoint("ketiga")
    called = []

    def ok_post(url, **kwargs):
        called.append(url)
        return _ok_response("ketiga", "news-copy-nfl")

    with patch("app.services.gptcli_client._redis", return_value=fake):
        resp = generate_text(
            ep_ketiga,
            "prompt",
            request_id="news-copy-ketiga",
            news_thread="news-copy-nfl",
            http_post=ok_post,
        )

    assert resp.account == "chatgpt:ketiga"
    assert len(called) == 1
    assert fake.get("gptcli:text_inflight:kedua") == "news-copy-other"
    assert fake.get("gptcli:text_inflight:ketiga") is None


def test_non_news_calls_never_touch_guard():
    cfg = GptcliConfig(
        enabled=True,
        base_url="http://localhost:8099",
        token="test-token",
        fanpage_ids=(),
        thread="studio",
        size="1080x1350",
        day_start="05:30",
    )
    ok_resp = httpx.Response(200, json={"text": "polished", "gptcli": {"profile": "utama", "duration_s": 4.0}})

    with patch("app.services.gptcli_client._redis", side_effect=AssertionError("Redis must not be called")):
        resp = generate_text(cfg, "polish prompt", http_post=lambda url, **kw: ok_resp)

    assert resp.text == "polished"
    assert resp.account == "chatgpt:utama"


def test_redis_error_fails_open():
    ep = _endpoint("kedua")
    broken_redis = MagicMock()
    broken_redis.set.side_effect = redis.RedisError("connection refused")

    with patch("app.services.gptcli_client._redis", return_value=broken_redis):
        resp = generate_text(
            ep,
            "prompt",
            request_id="news-copy-failopen",
            news_thread="news-copy-f1",
            http_post=lambda url, **kw: _ok_response("kedua", "news-copy-f1"),
        )

    assert resp.account == "chatgpt:kedua"
    broken_redis.eval.assert_not_called()


def test_compare_and_delete_does_not_remove_newer_owners_key():
    fake = _FakeRedis()
    ep = _endpoint("kedua")

    def hijack_and_ok(url, **kwargs):
        # Simulate TTL expiry and another job acquiring the same profile key.
        fake._data["gptcli:text_inflight:kedua"] = "news-copy-newer"
        return _ok_response("kedua", "news-copy-f1")

    with patch("app.services.gptcli_client._redis", return_value=fake):
        generate_text(
            ep,
            "prompt",
            request_id="news-copy-older",
            news_thread="news-copy-f1",
            http_post=hijack_and_ok,
        )

    assert fake.get("gptcli:text_inflight:kedua") == "news-copy-newer"


def test_wait_for_text_slot_returns_true_after_two_polls():
    fake = _FakeRedis()
    fake.set("gptcli:text_inflight:kedua", "req-1", nx=True, ex=300)
    now = [0.0]
    sleeps = []

    def fake_monotonic():
        return now[0]

    def fake_sleep(dt):
        sleeps.append(dt)
        now[0] += dt
        if len(sleeps) == 2:
            fake.delete("gptcli:text_inflight:kedua")

    with patch("app.services.gptcli_client._redis", return_value=fake):
        ok = wait_for_text_slot(
            "kedua",
            max_wait_s=30.0,
            poll_s=5.0,
            sleep=fake_sleep,
            monotonic=fake_monotonic,
        )

    assert ok is True
    assert sleeps == [5.0, 5.0]


def test_wait_for_text_slot_returns_false_on_timeout():
    fake = _FakeRedis()
    fake.set("gptcli:text_inflight:kedua", "req-1", nx=True, ex=300)
    now = [0.0]
    sleeps = []

    def fake_monotonic():
        return now[0]

    def fake_sleep(dt):
        sleeps.append(dt)
        now[0] += dt

    with patch("app.services.gptcli_client._redis", return_value=fake):
        ok = wait_for_text_slot(
            "kedua",
            max_wait_s=12.0,
            poll_s=5.0,
            sleep=fake_sleep,
            monotonic=fake_monotonic,
        )

    assert ok is False
    assert sleeps == [5.0, 5.0, 2.0]


def test_wait_for_text_slot_fails_open_on_redis_error():
    broken = MagicMock()
    broken.exists.side_effect = redis.RedisError("down")

    with patch("app.services.gptcli_client._redis", return_value=broken):
        assert wait_for_text_slot("kedua", max_wait_s=15.0, poll_s=5.0) is True


@pytest.mark.parametrize(
    ("retry_after_s", "expected_s"),
    [
        (None, 900),
        (60, 300),
        (99999, 10800),
    ],
)
def test_mark_news_sleeping_clamps_ttl(retry_after_s, expected_s):
    fake = _FakeRedis()

    with patch("app.services.gptcli_client._redis", return_value=fake), \
         patch("app.services.gptcli_client.time.time", return_value=1000.0):
        mark_news_sleeping("kedua", retry_after_s)
        assert fake._ttl["gptcli:news_sleeping_until:kedua"] == expected_s
        assert float(fake.get("gptcli:news_sleeping_until:kedua")) == 1000.0 + expected_s
        assert news_sleep_until("kedua") == 1000.0 + expected_s


def test_news_sleep_until_returns_none_for_past_value():
    fake = _FakeRedis()
    fake.set("gptcli:news_sleeping_until:kedua", "950.0", ex=60)

    with patch("app.services.gptcli_client._redis", return_value=fake), \
         patch("app.services.gptcli_client.time.time", return_value=1000.0):
        assert news_sleep_until("kedua") is None


def test_generate_text_cached_sleeping_skips_http_post():
    fake = _FakeRedis()
    fake.set("gptcli:news_sleeping_until:kedua", "2000.0", ex=600)
    ep = _endpoint("kedua")
    post_mock = MagicMock()

    with patch("app.services.gptcli_client._redis", return_value=fake), \
         patch("app.services.gptcli_client.time.time", return_value=1000.0):
        with pytest.raises(PolishUnavailable) as exc_info:
            generate_text(
                ep,
                "prompt",
                request_id="news-copy-cached-sleep",
                news_thread="news-copy-f1",
                http_post=post_mock,
            )

    assert exc_info.value.kind == "chatgpt_sleeping"
    post_mock.assert_not_called()
    assert fake.get("gptcli:text_inflight:kedua") is None


def test_generate_text_503_sleeping_marks_cache():
    fake = _FakeRedis()
    ep = _endpoint("kedua")
    resp = httpx.Response(
        503,
        json={"error": {"type": "sleeping", "message": "sleeping", "retry_after_s": 1200}},
    )

    with patch("app.services.gptcli_client._redis", return_value=fake), \
         patch("app.services.gptcli_client.time.time", return_value=1000.0):
        with pytest.raises(PolishUnavailable) as exc_info:
            generate_text(
                ep,
                "prompt",
                request_id="news-copy-503-sleep",
                news_thread="news-copy-f1",
                http_post=lambda url, **kw: resp,
            )

    assert exc_info.value.kind == "chatgpt_sleeping"
    assert fake.get("gptcli:news_sleeping_until:kedua") == "2200.0"
    assert fake._ttl["gptcli:news_sleeping_until:kedua"] == 1200
    assert fake.get("gptcli:text_inflight:kedua") is None


def test_news_copywriter_waits_on_inflight_and_retries_once_success(monkeypatch):
    profile = SimpleNamespace(id=3)
    article = SimpleNamespace(id=7)
    endpoint = _endpoint("kedua")
    valid = '{"title":"Recovered headline","caption":"Recovered caption"}'
    calls = []

    def fake_generate_text(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            raise PolishUnavailable("chatgpt_inflight", "another ChatGPT text job is in flight on this profile")
        return SimpleNamespace(text=valid)

    wait_mock = MagicMock(return_value=True)
    router_mock = MagicMock()
    events = MagicMock()
    monkeypatch.setattr(gptcli_client, "generate_text", fake_generate_text)
    monkeypatch.setattr(gptcli_client, "wait_for_text_slot", wait_mock)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router_mock)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "article prompt",
        None,
        fanpage=profile,
        article=article,
        context="news_copy",
        endpoint=endpoint,
        thread="news-copy-f1",
    )

    assert parsed[2] == "Recovered headline"
    assert provider is None
    assert len(calls) == 2
    assert calls[0] == calls[1]
    wait_mock.assert_called_once_with("kedua")
    router_mock.assert_not_called()
    assert events.call_count == 2
    assert events.call_args_list[0].kwargs["outcome"] == "failed"
    assert events.call_args_list[0].kwargs["error_message"] == "chatgpt_inflight"
    assert events.call_args_list[1].kwargs["outcome"] == "success"
    assert events.call_args_list[1].kwargs["final_provider"] == "gptcli"


def test_news_copywriter_falls_back_when_wait_times_out(monkeypatch):
    profile = SimpleNamespace(id=3)
    article = SimpleNamespace(id=7)
    endpoint = _endpoint("kedua")
    chatgpt_mock = MagicMock(side_effect=PolishUnavailable("chatgpt_inflight", "in flight"))
    wait_mock = MagicMock(return_value=False)
    router_mock = MagicMock(return_value=(("news", False, "Router headline", "", "Router caption"), "router"))
    events = MagicMock()
    monkeypatch.setattr(gptcli_client, "generate_text", chatgpt_mock)
    monkeypatch.setattr(gptcli_client, "wait_for_text_slot", wait_mock)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router_mock)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "article prompt",
        None,
        fanpage=profile,
        article=article,
        context="news_copy",
        endpoint=endpoint,
        thread="news-copy-f1",
    )

    assert parsed[2] == "Router headline"
    assert provider == "router"
    chatgpt_mock.assert_called_once()
    wait_mock.assert_called_once_with("kedua")
    router_mock.assert_called_once()
    events.assert_called_once()
    assert events.call_args.kwargs["error_message"] == "chatgpt_inflight"


def test_news_copywriter_second_inflight_falls_back_without_third_attempt(monkeypatch):
    profile = SimpleNamespace(id=3)
    article = SimpleNamespace(id=7)
    endpoint = _endpoint("kedua")
    chatgpt_mock = MagicMock(side_effect=[
        PolishUnavailable("chatgpt_inflight", "in flight 1"),
        PolishUnavailable("chatgpt_inflight", "in flight 2"),
    ])
    wait_mock = MagicMock(return_value=True)
    router_mock = MagicMock(return_value=(("news", False, "Router headline", "", "Router caption"), "router"))
    events = MagicMock()
    monkeypatch.setattr(gptcli_client, "generate_text", chatgpt_mock)
    monkeypatch.setattr(gptcli_client, "wait_for_text_slot", wait_mock)
    monkeypatch.setattr(news_copywriter, "_generate_with_fallback", router_mock)
    monkeypatch.setattr(news_copywriter, "_log_ai_copy_event", events)

    parsed, provider = news_copywriter._generate_news_with_fallback(
        "article prompt",
        None,
        fanpage=profile,
        article=article,
        context="news_copy",
        endpoint=endpoint,
        thread="news-copy-f1",
    )

    assert parsed[2] == "Router headline"
    assert provider == "router"
    assert chatgpt_mock.call_count == 2
    wait_mock.assert_called_once_with("kedua")
    router_mock.assert_called_once()
    assert events.call_count == 2
    assert all(c.kwargs["outcome"] == "failed" for c in events.call_args_list)
    assert all(c.kwargs["error_message"] == "chatgpt_inflight" for c in events.call_args_list)
