"""Tests for HTTP contract, auth, single-browser capacity, and secret-free logging."""

from __future__ import annotations

import http.client
import json
import logging
import socket
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


class _SocketPairHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 client over an already-connected socketpair (works in sandboxes)."""

    def __init__(self, sock: socket.socket, timeout: float = 5.0) -> None:
        super().__init__("127.0.0.1", timeout=timeout)
        self._pair_sock = sock

    def connect(self) -> None:
        self.sock = self._pair_sock


class _ListLogHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class TestConfigValidation(unittest.TestCase):
    def test_requires_nonempty_token_and_proxy(self) -> None:
        with self.assertRaises(ValueError):
            server.GettyBrowserServer(token="", proxy="socks5://100.77.191.71:1080")
        with self.assertRaises(ValueError):
            server.GettyBrowserServer(token="   ", proxy="socks5://100.77.191.71:1080")
        with self.assertRaises(ValueError):
            server.GettyBrowserServer(token="valid-token", proxy="")
        with self.assertRaises(ValueError):
            server.GettyBrowserServer(token="valid-token", proxy="   ")

    def test_config_from_env_defaults_and_required_vars(self) -> None:
        with self.assertRaises(ValueError):
            server.config_from_env({"GETTY_BROWSER_PROXY": "socks5://100.77.191.71:1080"})
        with self.assertRaises(ValueError):
            server.config_from_env({"GETTY_BROWSER_TOKEN": "tok-123"})

        cfg = server.config_from_env(
            {
                "GETTY_BROWSER_TOKEN": "tok-123",
                "GETTY_BROWSER_PROXY": "socks5://100.77.191.71:1080",
            }
        )
        self.assertEqual(cfg.bind, "127.0.0.1")
        self.assertEqual(cfg.port, 8118)
        self.assertEqual(cfg.chrome_path, "/usr/bin/google-chrome")
        self.assertEqual(cfg.proxy, "socks5://100.77.191.71:1080")
        self.assertEqual(cfg.lock_wait_s, 55.0)
        self.assertEqual(cfg.nav_timeout_ms, 60000)
        self.assertEqual(cfg.render_wait_ms, 30000)
        self.assertEqual(cfg.browser_timeout_s, 100.0)


class TestHttpContract(unittest.TestCase):
    TOKEN = "test-secret-token-987654321"
    PROXY = "socks5://100.77.191.71:1080"

    def _start_server(self, fetcher, *, lock_wait_s: float = 1.0, max_body_bytes: int = 16384):
        return server.GettyBrowserServer(
            bind="127.0.0.1",
            port=0,
            token=self.TOKEN,
            proxy=self.PROXY,
            lock_wait_s=lock_wait_s,
            max_body_bytes=max_body_bytes,
            fetcher=fetcher,
        )

    def _request(
        self,
        srv: server.GettyBrowserServer,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, dict[str, Any]]:
        client_sock, server_sock = socket.socketpair()
        req_headers = dict(headers or {})
        req_headers.setdefault("Connection", "close")

        def _serve() -> None:
            try:
                server._RequestHandler(srv, server_sock, ("127.0.0.1", 0), None)
            finally:
                try:
                    server_sock.close()
                except OSError:
                    pass

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        conn = _SocketPairHTTPConnection(client_sock, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
        finally:
            conn.close()
            t.join(timeout=timeout)

    def test_health_and_unknown_routes(self) -> None:
        called = 0

        def fetcher(url: str) -> dict:
            nonlocal called
            called += 1
            return {}

        srv = self._start_server(fetcher)
        status, data = self._request(srv, "GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

        status, _ = self._request(srv, "GET", "/unknown")
        self.assertEqual(status, 404)

        status, _ = self._request(
            srv,
            "POST",
            "/unknown",
            body=b"{}",
            headers={"Authorization": f"Bearer {self.TOKEN}"},
        )
        self.assertEqual(status, 404)
        self.assertEqual(called, 0)

    def test_rejects_invalid_token_and_invalid_url_before_browser(self) -> None:
        called = 0

        def fetcher(url: str) -> dict:
            nonlocal called
            called += 1
            return {}

        srv = self._start_server(fetcher)

        valid_body = json.dumps({"url": "https://www.gettyimages.com/search/2/image?phrase=f1"}).encode()
        for bad_headers in (
            {},
            {"Authorization": "Basic abc"},
            {"Authorization": "Bearer wrong-token"},
            {"Authorization": f"Token {self.TOKEN}"},
        ):
            status, data = self._request(srv, "POST", "/search", body=valid_body, headers=bad_headers)
            self.assertEqual(status, 401)
            self.assertEqual(data["error"], "unauthorized")

        auth_headers = {"Authorization": f"Bearer {self.TOKEN}", "Content-Type": "application/json"}
        for bad_body in (
            b"not-json",
            b"[]",
            b"{}",
            b'{"url": 123}',
            b'{"url": "http://www.gettyimages.com/search/2/image"}',
            b'{"url": "https://evil.com/search/2/image"}',
            b'{"url": "https://www.gettyimages.com/detail/news-photo/foo-1"}',
        ):
            status, data = self._request(srv, "POST", "/search", body=bad_body, headers=auth_headers)
            self.assertEqual(status, 400)
            self.assertIn("error", data)

        self.assertEqual(called, 0)

    def test_rejects_oversized_body(self) -> None:
        called = 0

        def fetcher(url: str) -> dict:
            nonlocal called
            called += 1
            return {}

        srv = self._start_server(fetcher, max_body_bytes=64)
        oversized = json.dumps(
            {"url": "https://www.gettyimages.com/search/2/image?phrase=" + ("x" * 100)}
        ).encode()
        status, data = self._request(
            srv,
            "POST",
            "/search",
            body=oversized,
            headers={"Authorization": f"Bearer {self.TOKEN}"},
        )
        self.assertEqual(status, 413)
        self.assertEqual(data["error"], "body_too_large")
        self.assertEqual(called, 0)

    def test_success_empty_challenge_and_service_stays_alive_on_error(self) -> None:
        signed = "https://media.gettyimages.com/id/2299/photo/marc.jpg?s=612x612&c=SECRET_SIG_XYZ"
        responses = iter(
            [
                {
                    "initial_status": 403,
                    "final_url": "https://www.gettyimages.com/search/2/image?phrase=marc",
                    "title": "Marc - Getty Images",
                    "body_text": "Marc editorial",
                    "images": [{"currentSrc": signed, "alt": "Marc photo", "naturalWidth": 612}],
                },
                {
                    "initial_status": 200,
                    "final_url": "https://www.gettyimages.com/photos/empty-slug",
                    "title": "Empty - Getty Images",
                    "body_text": "No results found on Getty Images",
                    "images": [],
                },
                {
                    "initial_status": 403,
                    "final_url": "https://www.gettyimages.com/search/2/image?phrase=blocked",
                    "title": "Just a moment...",
                    "body_text": "Performing security verification",
                    "images": [],
                },
                RuntimeError(f"Crash with token={self.TOKEN} and url={signed}"),
                {
                    "initial_status": 200,
                    "final_url": "https://www.gettyimages.com/search/2/image?phrase=recovered",
                    "title": "Recovered - Getty Images",
                    "body_text": "Editorial",
                    "images": [{"currentSrc": signed, "alt": "Recovered", "naturalWidth": 612}],
                },
            ]
        )

        def fetcher(url: str) -> dict:
            item = next(responses)
            if isinstance(item, Exception):
                raise item
            return item

        log_handler = _ListLogHandler()
        srv_logger = logging.getLogger("getty_browser")
        srv_logger.addHandler(log_handler)
        self.addCleanup(srv_logger.removeHandler, log_handler)

        srv = self._start_server(fetcher)
        headers = {"Authorization": f"Bearer {self.TOKEN}", "Content-Type": "application/json"}
        search_body = json.dumps(
            {"url": "https://www.gettyimages.com/search/2/image?phrase=marc"}
        ).encode()
        photo_body = json.dumps({"url": "https://www.gettyimages.com/photos/empty-slug"}).encode()

        status, data = self._request(srv, "POST", "/search", body=search_body, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(data, {"images": [{"url": signed, "caption": "Marc photo"}]})

        status, data = self._request(srv, "POST", "/search", body=photo_body, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(data, {"images": []})

        status, data = self._request(srv, "POST", "/search", body=search_body, headers=headers)
        self.assertEqual(status, 403)
        self.assertEqual(data, {"error": "challenge"})

        status, data = self._request(srv, "POST", "/search", body=search_body, headers=headers)
        self.assertEqual(status, 502)
        self.assertIn("error", data)

        # Service remains alive and lock was released after the RuntimeError
        status, data = self._request(srv, "POST", "/search", body=search_body, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(data, {"images": [{"url": signed, "caption": "Recovered"}]})

        joined_logs = "\n".join(log_handler.messages)
        self.assertNotIn(self.TOKEN, joined_logs)
        self.assertNotIn("SECRET_SIG_XYZ", joined_logs)
        self.assertNotIn("media.gettyimages.com", joined_logs)

    def test_single_browser_capacity_serializes_within_wait_and_returns_503_when_busy(self) -> None:
        in_flight = 0
        max_in_flight = 0
        state_lock = threading.Lock()
        entered_first = threading.Event()
        release_first = threading.Event()

        def slow_once_fetcher(url: str) -> dict:
            nonlocal in_flight, max_in_flight
            with state_lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                first = not entered_first.is_set()
                if first:
                    entered_first.set()
            try:
                if first:
                    release_first.wait(timeout=3.0)
                return {
                    "initial_status": 200,
                    "final_url": url,
                    "title": "Getty Images",
                    "body_text": "No results found",
                    "images": [],
                }
            finally:
                with state_lock:
                    in_flight -= 1

        srv = self._start_server(slow_once_fetcher, lock_wait_s=0.15)
        headers = {"Authorization": f"Bearer {self.TOKEN}", "Content-Type": "application/json"}
        body = json.dumps({"url": "https://www.gettyimages.com/search/2/image?phrase=busy"}).encode()

        results: dict[str, tuple[int, dict]] = {}

        def do_first():
            results["first"] = self._request(srv, "POST", "/search", body=body, headers=headers)

        t1 = threading.Thread(target=do_first)
        t1.start()
        self.assertTrue(entered_first.wait(timeout=2.0))

        # /health must remain responsive while browser lock is held
        h_status, h_data = self._request(srv, "GET", "/health")
        self.assertEqual(h_status, 200)
        self.assertTrue(h_data["ok"])

        # Second search while first holds lock beyond lock_wait_s -> 503 busy
        s2_status, s2_data = self._request(srv, "POST", "/search", body=body, headers=headers)
        self.assertEqual(s2_status, 503)
        self.assertEqual(s2_data, {"error": "busy"})

        # Release first request and verify it succeeded
        release_first.set()
        t1.join(timeout=3.0)
        self.assertEqual(results["first"], (200, {"images": []}))
        self.assertEqual(max_in_flight, 1)

        # Next request now succeeds
        s3_status, s3_data = self._request(srv, "POST", "/search", body=body, headers=headers)
        self.assertEqual(s3_status, 200)
        self.assertEqual(s3_data, {"images": []})

    def test_single_browser_capacity_waits_and_succeeds_when_lock_frees_in_time(self) -> None:
        in_flight = 0
        max_in_flight = 0
        state_lock = threading.Lock()
        entered_first = threading.Event()

        def short_fetcher(url: str) -> dict:
            nonlocal in_flight, max_in_flight
            with state_lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                entered_first.set()
            try:
                time.sleep(0.1)
                return {
                    "initial_status": 200,
                    "final_url": url,
                    "title": "Getty Images",
                    "body_text": "No results found",
                    "images": [],
                }
            finally:
                with state_lock:
                    in_flight -= 1

        srv = self._start_server(short_fetcher, lock_wait_s=2.0)
        headers = {"Authorization": f"Bearer {self.TOKEN}", "Content-Type": "application/json"}
        body = json.dumps({"url": "https://www.gettyimages.com/search/2/image?phrase=seq"}).encode()

        results: list[tuple[int, dict]] = []
        res_lock = threading.Lock()

        def worker():
            res = self._request(srv, "POST", "/search", body=body, headers=headers)
            with res_lock:
                results.append(res)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        self.assertTrue(entered_first.wait(timeout=2.0))
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

        self.assertEqual(results, [(200, {"images": []}), (200, {"images": []})])
        self.assertEqual(max_in_flight, 1)

    def test_default_fetcher_does_not_overlap_new_browser_until_cleanup_finishes(self) -> None:
        import asyncio

        events: list[str] = []
        state_lock = threading.Lock()
        active_browsers = 0
        max_active_browsers = 0
        first_entered = threading.Event()

        class _TimedPage:
            def __init__(self, idx: int) -> None:
                self.idx = idx

            async def goto(self, url: str, *, wait_until: str, timeout: int):
                if self.idx == 1:
                    await asyncio.sleep(5.0)

                class _Resp:
                    status = 200

                return _Resp()

            async def wait_for_timeout(self, timeout_ms: int) -> None:
                return None

            async def evaluate(self, script: str):
                return {
                    "final_url": "https://www.gettyimages.com/search/2/image?phrase=seq",
                    "title": "Getty Images",
                    "body_text": "No results found",
                    "images": [],
                }

            async def close(self) -> None:
                await asyncio.sleep(0.05)

        class _TimedBrowser:
            def __init__(self, idx: int) -> None:
                self.idx = idx

            async def new_page(self) -> _TimedPage:
                return _TimedPage(self.idx)

            async def close(self) -> None:
                nonlocal active_browsers
                await asyncio.sleep(0.1)
                with state_lock:
                    events.append(f"close:{self.idx}")
                    active_browsers -= 1

        call_count = 0

        class _FakeChromium:
            async def launch(self, **kwargs):
                nonlocal call_count, active_browsers, max_active_browsers
                with state_lock:
                    call_count += 1
                    idx = call_count
                    active_browsers += 1
                    max_active_browsers = max(max_active_browsers, active_browsers)
                    events.append(f"launch:{idx}")
                if idx == 1:
                    first_entered.set()
                return _TimedBrowser(idx)

        class _FakePlaywright:
            def __init__(self) -> None:
                self.chromium = _FakeChromium()

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

        srv = server.GettyBrowserServer(
            bind="127.0.0.1",
            port=0,
            token=self.TOKEN,
            proxy=self.PROXY,
            lock_wait_s=2.0,
            browser_timeout_s=0.3,
        )
        headers = {"Authorization": f"Bearer {self.TOKEN}", "Content-Type": "application/json"}
        body = json.dumps({"url": "https://www.gettyimages.com/search/2/image?phrase=seq"}).encode()

        results: dict[str, tuple[int, dict]] = {}
        orig_nav = server.run_patchright_navigation

        async def _nav_with_fake(**kwargs):
            kwargs["playwright_factory"] = lambda: _FakePlaywright()
            return await orig_nav(**kwargs)

        with mock.patch.object(server, "run_patchright_navigation", side_effect=_nav_with_fake):
            def do_req(key: str) -> None:
                results[key] = self._request(srv, "POST", "/search", body=body, headers=headers)

            t1 = threading.Thread(target=do_req, args=("first",))
            t1.start()
            self.assertTrue(first_entered.wait(timeout=2.0))
            t2 = threading.Thread(target=do_req, args=("second",))
            t2.start()
            t1.join(timeout=4.0)
            t2.join(timeout=4.0)

        self.assertEqual(results["first"], (502, {"error": "browser_failed"}))
        self.assertEqual(results["second"], (200, {"images": []}))
        self.assertEqual(max_active_browsers, 1)
        self.assertEqual(events, ["launch:1", "close:1", "launch:2", "close:2"])


if __name__ == "__main__":
    unittest.main()
