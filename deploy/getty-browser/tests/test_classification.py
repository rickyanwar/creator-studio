"""Tests for Getty page classification, image filtering, and Patchright flow."""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


class TestImageFilteringAndClassification(unittest.TestCase):
    def test_filters_only_https_media_getty_with_id_extension_and_width(self) -> None:
        signed_1 = (
            "https://media.gettyimages.com/id/2299474047/photo/"
            "marc-marquez.jpg?s=612x612&w=0&k=20&c=AbC+dEf=XYZ"
        )
        signed_2 = (
            "https://media.gettyimages.com/id/123456/photo/verstappen.webp?s=594x594&c=999"
        )
        records = [
            {"currentSrc": signed_1, "alt": "Marc Marquez\nin Silverstone", "naturalWidth": 612},
            # duplicate exact URL should be deduplicated
            {"currentSrc": signed_1, "alt": "Duplicate", "naturalWidth": 612},
            # width threshold: 150 rejected, 151 accepted
            {
                "currentSrc": "https://media.gettyimages.com/id/111/photo/small.jpg?c=1",
                "alt": "Too small",
                "naturalWidth": 150,
            },
            {"currentSrc": signed_2, "alt": "  Max Verstappen  ", "naturalWidth": 151},
            # non-HTTPS rejected
            {
                "currentSrc": "http://media.gettyimages.com/id/222/photo/http.jpg?c=1",
                "alt": "Insecure",
                "naturalWidth": 600,
            },
            # wrong host rejected
            {
                "currentSrc": "https://www.gettyimages.com/id/333/photo/wronghost.jpg?c=1",
                "alt": "Wrong host",
                "naturalWidth": 600,
            },
            # missing /id/ rejected
            {
                "currentSrc": "https://media.gettyimages.com/static/logo.png",
                "alt": "Logo",
                "naturalWidth": 300,
            },
            # non-image extension (.svg) rejected
            {
                "currentSrc": "https://media.gettyimages.com/id/444/photo/icon.svg?c=1",
                "alt": "SVG",
                "naturalWidth": 300,
            },
            # boolean naturalWidth rejected
            {
                "currentSrc": "https://media.gettyimages.com/id/555/photo/bool.jpg?c=1",
                "alt": "Bool",
                "naturalWidth": True,
            },
            # NaN naturalWidth rejected
            {
                "currentSrc": "https://media.gettyimages.com/id/556/photo/nan.jpg?c=1",
                "alt": "NaN",
                "naturalWidth": float("nan"),
            },
        ]

        filtered = server.filter_rendered_images(records)
        self.assertEqual(
            filtered,
            [
                {"url": signed_1, "caption": "Marc Marquez in Silverstone"},
                {"url": signed_2, "caption": "Max Verstappen"},
            ],
        )

    def test_rejects_fragments_userinfo_ports_controls_whitespace_and_markdown_chars(self) -> None:
        valid_url = "https://media.gettyimages.com/id/777/photo/Marc_1.JPG?s=612x612&k=20&c=AbC+dEf=XYZ"
        valid_alt = "Marc [93] (Silverstone)"
        bad_urls = [
            "https://media.gettyimages.com/id/1/photo/a.jpg#frag",
            "https://media.gettyimages.com/id/1/photo/a.jpg#",
            "https://user:pass@media.gettyimages.com/id/1/photo/a.jpg",
            "https://user@media.gettyimages.com/id/1/photo/a.jpg",
            "https://media.gettyimages.com:443/id/1/photo/a.jpg",
            "https://media.gettyimages.com:8443/id/1/photo/a.jpg",
            "https://media.gettyimages.com./id/1/photo/a.jpg",
            "https://media.gettyimages.com/id/1/photo/a.jpg?q=a b",
            "https://media.gettyimages.com/id/1/photo/a.jpg\n",
            "https://media.gettyimages.com/id/1/photo/a.jpg\x00",
            "https://media.gettyimages.com/id/1/photo/a.jpg\x7f",
            "https://media.gettyimages.com/id/1/photo/a(1).jpg",
            "https://media.gettyimages.com/id/1/photo/a)1.jpg",
            'https://media.gettyimages.com/id/1/photo/a"1.jpg',
            "https://media.gettyimages.com/id/1/photo/a'1.jpg",
            "https://media.gettyimages.com/id/1/photo/a<1.jpg",
            "https://media.gettyimages.com/id/1/photo/a>1.jpg",
        ]
        records = [{"currentSrc": u, "alt": "Bad", "naturalWidth": 612} for u in bad_urls]
        records.append({"currentSrc": valid_url, "alt": valid_alt, "naturalWidth": 612})

        filtered = server.filter_rendered_images(records)
        self.assertEqual(filtered, [{"url": valid_url, "caption": valid_alt}])

    def test_initial_403_followed_by_loaded_results_returns_200(self) -> None:
        signed = "https://media.gettyimages.com/id/987654/photo/f1-car.jpg?s=612x612&c=SIG1"
        snapshot = {
            "initial_status": 403,
            "final_url": "https://www.gettyimages.com/search/2/image?phrase=f1",
            "title": "F1 Pictures | Getty Images",
            "body_text": "1,234 F1 stock photos and editorial images",
            "images": [{"currentSrc": signed, "alt": "F1 Car", "naturalWidth": 612}],
        }
        status, payload = server.classify_page_snapshot(snapshot)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"images": [{"url": signed, "caption": "F1 Car"}]})

    def test_genuinely_empty_getty_result_returns_200_empty_list(self) -> None:
        snapshot = {
            "initial_status": 200,
            "final_url": "https://www.gettyimages.com/search/2/image?phrase=xyznonexistent",
            "title": "xyznonexistent Pictures, Images and Stock Photos - Getty Images",
            "body_text": "Sorry, no results were found for xyznonexistent. Try another search.",
            "images": [],
        }
        status, payload = server.classify_page_snapshot(snapshot)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"images": []})

    def test_challenge_pages_return_403(self) -> None:
        challenge_snapshots = [
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Just a moment...",
                "body_text": "Performing security verification. Enable JavaScript and cookies to continue.",
                "images": [],
            },
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Attention Required! | Cloudflare",
                "body_text": "Sorry, you have been blocked. Cloudflare Ray ID: 12345.",
                "images": [],
            },
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Access Denied",
                "body_text": "Pardon Our Interruption. As you were browsing something made us think you were a bot.",
                "images": [],
            },
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/cdn-cgi/challenge-platform/h/b",
                "title": "",
                "body_text": "",
                "images": [],
            },
        ]
        for snap in challenge_snapshots:
            with self.subTest(title=snap["title"], final_url=snap["final_url"]):
                status, payload = server.classify_page_snapshot(snap)
                self.assertEqual(status, 403)
                self.assertEqual(payload, {"error": "challenge"})

    def test_malformed_or_failed_pages_return_502_not_empty_200(self) -> None:
        error_snapshots: list[Any] = [
            None,
            "not-a-dict",
            {
                "initial_status": None,
                "final_url": "chrome-error://chromewebdata/",
                "title": "www.gettyimages.com",
                "body_text": "This site can't be reached. ERR_PROXY_CONNECTION_FAILED",
                "images": [],
            },
            {
                "initial_status": 200,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "",
                "body_text": "",
                "images": [],
            },
            {
                "initial_status": 502,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "502 Bad Gateway",
                "body_text": "502 Bad Gateway",
                "images": [],
            },
            {
                "initial_status": 200,
                "final_url": "https://captive.example.com/login",
                "title": "Proxy Login",
                "body_text": "Please sign in",
                "images": [],
            },
        ]
        for snap in error_snapshots:
            with self.subTest(snap=snap):
                status, payload = server.classify_page_snapshot(snap)
                self.assertEqual(status, 502)
                self.assertIn("error", payload)

    def test_decorative_images_do_not_bypass_foreign_host_challenge_or_http_errors(self) -> None:
        decorative = [
            {
                "currentSrc": "https://media.gettyimages.com/id/999/photo/promo.jpg?s=612x612",
                "alt": "Promo",
                "naturalWidth": 612,
            }
        ]
        # Foreign destination with valid decorative media URL -> 502
        status, payload = server.classify_page_snapshot(
            {
                "initial_status": 200,
                "final_url": "https://evil.example.com/landing",
                "title": "Getty Images",
                "body_text": "Editorial",
                "images": decorative,
            }
        )
        self.assertEqual((status, payload), (502, {"error": "unexpected_destination"}))

        # Non-HTTPS Getty URL with decorative image -> 502
        status, payload = server.classify_page_snapshot(
            {
                "initial_status": 200,
                "final_url": "http://www.gettyimages.com/search/2/image?phrase=f1",
                "title": "Getty Images",
                "body_text": "Editorial",
                "images": decorative,
            }
        )
        self.assertEqual((status, payload), (502, {"error": "unexpected_destination"}))

        # Unresolved challenge with decorative image -> 403 challenge
        for snap in (
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=f1",
                "title": "Just a moment...",
                "body_text": "Performing security verification",
                "images": decorative,
            },
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/cdn-cgi/challenge-platform/h/b",
                "title": "Getty Images",
                "body_text": "",
                "images": decorative,
            },
            {
                "initial_status": 200,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=f1",
                "title": "Getty Images",
                "body_text": "Cloudflare Ray ID: abc123",
                "images": decorative,
            },
        ):
            with self.subTest(snap=snap):
                status, payload = server.classify_page_snapshot(snap)
                self.assertEqual((status, payload), (403, {"error": "challenge"}))

        # Upstream >=500 or other >=400 (non-403) with decorative image -> 502
        for code in (400, 401, 404, 429, 500, 502, 503):
            with self.subTest(initial_status=code):
                status, payload = server.classify_page_snapshot(
                    {
                        "initial_status": code,
                        "final_url": "https://www.gettyimages.com/search/2/image?phrase=f1",
                        "title": "Getty Images",
                        "body_text": "Editorial",
                        "images": decorative,
                    }
                )
                self.assertEqual((status, payload), (502, {"error": "upstream_http_error"}))

    def test_malformed_raw_images_records_return_502(self) -> None:
        bad_records_lists: list[Any] = [
            ["not-a-dict"],
            [123],
            [None],
            [{"currentSrc": 123, "alt": "x", "naturalWidth": 612}],
            [{"currentSrc": "https://media.gettyimages.com/id/1/a.jpg", "alt": 99, "naturalWidth": 612}],
            [{"currentSrc": "https://media.gettyimages.com/id/1/a.jpg", "alt": "x", "naturalWidth": "612"}],
            [{"currentSrc": "https://media.gettyimages.com/id/1/a.jpg", "alt": "x", "naturalWidth": True}],
            [{"currentSrc": "https://media.gettyimages.com/id/1/a.jpg", "alt": "x", "naturalWidth": float("nan")}],
            [{"alt": "missing currentSrc", "naturalWidth": 612}],
        ]
        for raw_images in bad_records_lists:
            with self.subTest(raw_images=raw_images):
                status, payload = server.classify_page_snapshot(
                    {
                        "initial_status": 200,
                        "final_url": "https://www.gettyimages.com/search/2/image?phrase=f1",
                        "title": "Getty Images",
                        "body_text": "Editorial",
                        "images": raw_images,
                    }
                )
                self.assertEqual((status, payload), (502, {"error": "malformed_browser_response"}))

        for bad_status in ("200", True):
            status, payload = server.classify_page_snapshot(
                {
                    "initial_status": bad_status,
                    "final_url": "https://www.gettyimages.com/search/2/image?phrase=f1",
                    "title": "Getty Images",
                    "body_text": "Editorial",
                    "images": [],
                }
            )
            self.assertEqual((status, payload), (502, {"error": "malformed_browser_response"}))

    def test_zero_images_requires_explicit_empty_marker_and_ordinary_success_status(self) -> None:
        # Generic "Getty Images" or "Editorial" title/footer without empty marker -> 502
        for snap in (
            {
                "initial_status": 200,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Getty Images",
                "body_text": "Editorial photos footer",
                "images": [],
            },
            {
                "initial_status": None,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Getty Images",
                "body_text": "Sorry, no results were found",
                "images": [],
            },
        ):
            with self.subTest(snap=snap):
                status, payload = server.classify_page_snapshot(snap)
                self.assertEqual((status, payload), (502, {"error": "unexpected_page"}))

        # Explicit empty-result markers with 2xx/3xx -> 200 []
        for marker_text in (
            "We didn't find any results for your search.",
            "We didn\u2019t find anything matching.",
            "0 results found",
        ):
            with self.subTest(marker_text=marker_text):
                status, payload = server.classify_page_snapshot(
                    {
                        "initial_status": 200,
                        "final_url": "https://www.gettyimages.com/search/2/image?phrase=missing",
                        "title": "Search - Getty Images",
                        "body_text": marker_text,
                        "images": [],
                    }
                )
                self.assertEqual((status, payload), (200, {"images": []}))

        # Initial 403 + empty/unproven final page -> 403 challenge
        for snap in (
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "",
                "body_text": "",
                "images": [],
            },
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Getty Images",
                "body_text": "Editorial",
                "images": [],
            },
            {
                "initial_status": 403,
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Getty Images",
                "body_text": "No results found",
                "images": [],
            },
        ):
            with self.subTest(snap=snap):
                status, payload = server.classify_page_snapshot(snap)
                self.assertEqual((status, payload), (403, {"error": "challenge"}))

        # Initial other >= 400 with zero images -> 502
        for code in (400, 404, 429, 500, 503):
            with self.subTest(initial_status=code):
                status, payload = server.classify_page_snapshot(
                    {
                        "initial_status": code,
                        "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                        "title": "Not Found - Getty Images",
                        "body_text": "No results found",
                        "images": [],
                    }
                )
                self.assertEqual((status, payload), (502, {"error": "upstream_http_error"}))


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status


class _FakePage:
    def __init__(self, events: list[tuple[str, Any]], *, snapshot: dict | None = None, goto_exc: Exception | None = None):
        self.events = events
        self.snapshot = snapshot or {}
        self.goto_exc = goto_exc
        self.closed = False

    async def goto(self, url: str, *, wait_until: str, timeout: int):
        self.events.append(("goto", (url, wait_until, timeout)))
        if self.goto_exc is not None:
            raise self.goto_exc
        return _FakeResponse(403)

    async def wait_for_timeout(self, timeout_ms: int) -> None:
        self.events.append(("wait_for_timeout", timeout_ms))

    async def evaluate(self, script: str):
        self.events.append(("evaluate", True))
        return self.snapshot

    async def close(self) -> None:
        self.closed = True
        self.events.append(("page_close", True))


class _FakeBrowser:
    def __init__(self, events: list[tuple[str, Any]], page: _FakePage):
        self.events = events
        self.page = page
        self.closed = False

    async def new_page(self) -> _FakePage:
        self.events.append(("new_page", True))
        return self.page

    async def close(self) -> None:
        self.closed = True
        self.events.append(("browser_close", True))


class _FakeChromium:
    def __init__(self, events: list[tuple[str, Any]], browser: _FakeBrowser):
        self.events = events
        self.browser = browser

    async def launch(self, **kwargs):
        self.events.append(("launch", kwargs))
        return self.browser


class _FakePlaywrightContext:
    def __init__(self, events: list[tuple[str, Any]], browser: _FakeBrowser):
        self.chromium = _FakeChromium(events, browser)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestPatchrightNavigation(unittest.TestCase):
    def test_verified_navigation_sequence_and_cleanup(self) -> None:
        events: list[tuple[str, Any]] = []
        signed = "https://media.gettyimages.com/id/100/photo/test.jpg?s=612x612&c=SIG"
        page = _FakePage(
            events,
            snapshot={
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Test - Getty Images",
                "body_text": "Getty Images editorial",
                "images": [{"currentSrc": signed, "alt": "Test Alt", "naturalWidth": 612}],
            },
        )
        browser = _FakeBrowser(events, page)

        def fake_playwright():
            return _FakePlaywrightContext(events, browser)

        url = "https://www.gettyimages.com/search/2/image?phrase=test"
        snap = asyncio.run(
            server.run_patchright_navigation(
                url=url,
                proxy="socks5://100.77.191.71:1080",
                chrome_path="/usr/bin/google-chrome",
                nav_timeout_ms=60000,
                render_wait_ms=30000,
                playwright_factory=fake_playwright,
            )
        )

        self.assertTrue(page.closed)
        self.assertTrue(browser.closed)
        self.assertEqual(snap["initial_status"], 403)
        self.assertEqual(
            events,
            [
                (
                    "launch",
                    {
                        "executable_path": "/usr/bin/google-chrome",
                        "headless": False,
                        "proxy": {"server": "socks5://100.77.191.71:1080"},
                        "args": ["--no-sandbox"],
                    },
                ),
                ("new_page", True),
                ("goto", (url, "domcontentloaded", 60000)),
                ("wait_for_timeout", 30000),
                ("evaluate", True),
                ("page_close", True),
                ("browser_close", True),
            ],
        )

    def test_cleanup_runs_in_finally_on_goto_failure(self) -> None:
        events: list[tuple[str, Any]] = []
        page = _FakePage(events, goto_exc=RuntimeError("Navigation timeout"))
        browser = _FakeBrowser(events, page)

        def fake_playwright():
            return _FakePlaywrightContext(events, browser)

        with self.assertRaises(RuntimeError):
            asyncio.run(
                server.run_patchright_navigation(
                    url="https://www.gettyimages.com/search/2/image?phrase=test",
                    proxy="socks5://100.77.191.71:1080",
                    chrome_path="/usr/bin/google-chrome",
                    nav_timeout_ms=60000,
                    render_wait_ms=30000,
                    playwright_factory=fake_playwright,
                )
            )

        self.assertTrue(page.closed)
        self.assertTrue(browser.closed)

    def test_close_timeouts_are_bounded_between_2_and_3_seconds_and_browser_always_closes(self) -> None:
        self.assertGreaterEqual(server._CLOSE_TIMEOUT_S, 2.0)
        self.assertLessEqual(server._CLOSE_TIMEOUT_S, 3.0)

        events: list[tuple[str, Any]] = []

        class _CancelledClosePage(_FakePage):
            async def close(self) -> None:
                events.append(("page_close_start", True))
                raise asyncio.CancelledError()

        class _SlowCloseBrowser(_FakeBrowser):
            async def close(self) -> None:
                events.append(("browser_close_start", True))
                await asyncio.sleep(0.02)
                self.closed = True
                events.append(("browser_close_done", True))

        page = _CancelledClosePage(
            events,
            snapshot={
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Test - Getty Images",
                "body_text": "No results",
                "images": [],
            },
        )
        browser = _SlowCloseBrowser(events, page)

        def fake_playwright():
            return _FakePlaywrightContext(events, browser)

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(
                server.run_patchright_navigation(
                    url="https://www.gettyimages.com/search/2/image?phrase=test",
                    proxy="socks5://100.77.191.71:1080",
                    playwright_factory=fake_playwright,
                )
            )
        self.assertTrue(browser.closed)
        self.assertIn(("page_close_start", True), events)
        self.assertIn(("browser_close_done", True), events)

    def test_hanging_page_and_browser_close_respect_bounded_close_timeout(self) -> None:
        events: list[tuple[str, Any]] = []

        class _HangingClosePage(_FakePage):
            async def close(self) -> None:
                events.append(("page_close_start", True))
                await asyncio.sleep(5.0)

        class _HangingCloseBrowser(_FakeBrowser):
            async def close(self) -> None:
                events.append(("browser_close_start", True))
                await asyncio.sleep(5.0)

        page = _HangingClosePage(
            events,
            snapshot={
                "final_url": "https://www.gettyimages.com/search/2/image?phrase=test",
                "title": "Test - Getty Images",
                "body_text": "No results",
                "images": [],
            },
        )
        browser = _HangingCloseBrowser(events, page)

        def fake_playwright():
            return _FakePlaywrightContext(events, browser)

        t0 = time.monotonic()
        with mock.patch.object(server, "_CLOSE_TIMEOUT_S", 0.05):
            asyncio.run(
                server.run_patchright_navigation(
                    url="https://www.gettyimages.com/search/2/image?phrase=test",
                    proxy="socks5://100.77.191.71:1080",
                    playwright_factory=fake_playwright,
                )
            )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5)
        self.assertIn(("page_close_start", True), events)
        self.assertIn(("browser_close_start", True), events)


if __name__ == "__main__":
    unittest.main()
