"""Private host browser service for fetching Getty search/photo previews.

Runs on the VPS host (with Xvfb + Chrome + Patchright + STB SOCKS5 proxy) and
exposes a minimal authenticated HTTP API on a private interface.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

log = logging.getLogger("getty_browser")

_ALLOWED_HOSTS = frozenset({"www.gettyimages.com", "gettyimages.com"})
_ALLOWED_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
_PHOTO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,199}$")
_MEDIA_URL_REDACT_RE = re.compile(r"https?://media\.gettyimages\.com[^\s\"'<>]*", re.IGNORECASE)

_CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "security verification",
    "verify you are human",
    "are you a robot",
    "access denied",
    "pardon our interruption",
    "403 forbidden",
    "error 1020",
)

_CHALLENGE_BODY_MARKERS = (
    "performing security verification",
    "verify you are human",
    "enable javascript and cookies to continue",
    "checking your browser before accessing",
    "pardon our interruption",
    "you have been blocked",
    "access to this page has been denied",
)

_ERROR_PAGE_MARKERS = (
    "err_proxy_connection_failed",
    "err_tunnel_connection_failed",
    "err_name_not_resolved",
    "err_connection_",
    "this site can't be reached",
    "this site can\u2019t be reached",
    "502 bad gateway",
    "504 gateway",
    "500 internal server error",
)

_EMPTY_RESULT_MARKERS = (
    "no results",
    "didn't find",
    "didn\u2019t find",
    "0 results",
)

_CLOSE_TIMEOUT_S = 2.5

_EXTRACT_PAGE_JS = """() => {
  const imgs = [];
  for (const img of document.querySelectorAll('img')) {
    const w = Number(img.naturalWidth || 0);
    if (w > 150) {
      imgs.push({
        currentSrc: String(img.currentSrc || ''),
        alt: String(img.alt || ''),
        naturalWidth: w,
      });
    }
  }
  const bodyText = document.body && document.body.innerText
    ? String(document.body.innerText).slice(0, 12000)
    : '';
  return {
    final_url: String(window.location.href || ''),
    title: String(document.title || ''),
    body_text: bodyText,
    images: imgs,
  };
}"""


class InvalidUrlError(ValueError):
    """Raised when a search URL violates the Getty allowlist."""


@dataclass(frozen=True)
class ServerConfig:
    token: str
    proxy: str
    bind: str = "127.0.0.1"
    port: int = 8118
    chrome_path: str = "/usr/bin/google-chrome"
    lock_wait_s: float = 55.0
    nav_timeout_ms: int = 60000
    render_wait_ms: int = 30000
    browser_timeout_s: float = 100.0
    max_body_bytes: int = 16384


def _redact(text: str, token: str = "") -> str:
    redacted = _MEDIA_URL_REDACT_RE.sub("<redacted-media-url>", text)
    if token:
        redacted = redacted.replace(token, "<redacted-token>")
    return redacted


def validate_getty_url(url: Any) -> str:
    """Validate that `url` is a public Getty search or photo listing HTTPS URL."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise InvalidUrlError("invalid_url")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise InvalidUrlError("invalid_url")

    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise InvalidUrlError("invalid_url")
    if (
        not parsed.netloc
        or "@" in parsed.netloc
        or ":" in parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
    ):
        raise InvalidUrlError("invalid_url")
    if parsed.netloc.lower() not in _ALLOWED_HOSTS:
        raise InvalidUrlError("invalid_url")
    if parsed.fragment:
        raise InvalidUrlError("invalid_url")

    path = parsed.path
    lower_path = path.lower()
    if (
        not path
        or ";" in path
        or "\\" in path
        or "//" in path
        or ".." in path
        or "%2f" in lower_path
        or "%5c" in lower_path
    ):
        raise InvalidUrlError("invalid_url")

    if path == "/search/2/image":
        return url
    if path.startswith("/photos/"):
        slug = path[len("/photos/"):]
        if _PHOTO_SLUG_RE.fullmatch(slug):
            return url

    raise InvalidUrlError("invalid_url")


def _is_valid_raw_image_record(rec: Any) -> bool:
    if not isinstance(rec, dict):
        return False
    src = rec.get("currentSrc")
    width = rec.get("naturalWidth")
    alt = rec.get("alt", "")
    if not isinstance(src, str):
        return False
    if isinstance(width, bool) or not isinstance(width, (int, float)) or not math.isfinite(width):
        return False
    if alt is not None and not isinstance(alt, str):
        return False
    return True


def filter_rendered_images(records: Any) -> list[dict[str, str]]:
    """Filter DOM image records to valid, high-width signed Getty media URLs."""
    if not isinstance(records, list):
        return []

    seen: set[str] = set()
    results: list[dict[str, str]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        width = rec.get("naturalWidth")
        if (
            isinstance(width, bool)
            or not isinstance(width, (int, float))
            or not math.isfinite(width)
            or width <= 150
        ):
            continue

        src = rec.get("currentSrc")
        if not isinstance(src, str) or not src:
            continue
        if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() or ch in "()\"'<>" for ch in src):
            continue
        if "#" in src:
            continue

        try:
            parsed = urlsplit(src)
        except ValueError:
            continue
        if parsed.scheme.lower() != "https":
            continue
        if (
            parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
            or ":" in parsed.netloc
        ):
            continue
        if parsed.netloc.lower() != "media.gettyimages.com":
            continue
        if parsed.fragment:
            continue
        if "/id/" not in parsed.path:
            continue
        if not parsed.path.lower().endswith(_ALLOWED_IMAGE_EXTENSIONS):
            continue

        if src in seen:
            continue
        seen.add(src)

        alt = rec.get("alt")
        caption = re.sub(r"[\r\n]+", " ", alt).strip() if isinstance(alt, str) else ""
        results.append({"url": src, "caption": caption})

    return results


def classify_page_snapshot(snapshot: Any) -> tuple[int, dict[str, Any]]:
    """Classify a rendered browser snapshot into HTTP status + JSON body."""
    if not isinstance(snapshot, dict):
        return 502, {"error": "malformed_browser_response"}

    final_url = snapshot.get("final_url")
    title = snapshot.get("title")
    body_text = snapshot.get("body_text")
    raw_images = snapshot.get("images")
    initial_status = snapshot.get("initial_status")

    if (
        not isinstance(final_url, str)
        or not isinstance(title, str)
        or not isinstance(body_text, str)
        or not isinstance(raw_images, list)
    ):
        return 502, {"error": "malformed_browser_response"}

    if initial_status is not None and (
        isinstance(initial_status, bool) or not isinstance(initial_status, int)
    ):
        return 502, {"error": "malformed_browser_response"}

    for rec in raw_images:
        if not _is_valid_raw_image_record(rec):
            return 502, {"error": "malformed_browser_response"}

    lower_url = final_url.lower()
    lower_title = title.lower()
    lower_body = body_text.lower()

    if lower_url.startswith("chrome-error://"):
        return 502, {"error": "navigation_error"}
    if isinstance(initial_status, int) and initial_status >= 500:
        return 502, {"error": "upstream_http_error"}
    if any(marker in lower_title or marker in lower_body for marker in _ERROR_PAGE_MARKERS):
        return 502, {"error": "navigation_error"}

    if "/cdn-cgi/" in lower_url:
        return 403, {"error": "challenge"}
    if any(marker in lower_title for marker in _CHALLENGE_TITLE_MARKERS):
        return 403, {"error": "challenge"}
    if any(marker in lower_body for marker in _CHALLENGE_BODY_MARKERS):
        return 403, {"error": "challenge"}
    if "cloudflare" in lower_body and "ray id" in lower_body:
        return 403, {"error": "challenge"}

    try:
        final_parsed = urlsplit(final_url)
    except ValueError:
        return 502, {"error": "unexpected_destination"}

    if (
        final_parsed.scheme.lower() != "https"
        or final_parsed.netloc.lower() not in _ALLOWED_HOSTS
    ):
        return 502, {"error": "unexpected_destination"}

    if isinstance(initial_status, int) and initial_status >= 400 and initial_status != 403:
        return 502, {"error": "upstream_http_error"}

    images = filter_rendered_images(raw_images)
    if images:
        return 200, {"images": images}

    if initial_status == 403:
        return 403, {"error": "challenge"}

    if not title.strip() and not body_text.strip():
        return 502, {"error": "empty_browser_page"}

    if (
        isinstance(initial_status, int)
        and 200 <= initial_status < 400
        and any(marker in lower_title or marker in lower_body for marker in _EMPTY_RESULT_MARKERS)
    ):
        return 200, {"images": []}

    return 502, {"error": "unexpected_page"}


async def run_patchright_navigation(
    *,
    url: str,
    proxy: str,
    chrome_path: str = "/usr/bin/google-chrome",
    nav_timeout_ms: int = 60000,
    render_wait_ms: int = 30000,
    playwright_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Run the verified Patchright browser navigation and extract page snapshot."""
    if playwright_factory is None:
        # Lazy import so unit tests and config validation do not require patchright.
        from patchright.async_api import async_playwright  # type: ignore

        playwright_factory = async_playwright

    async with playwright_factory() as p:
        browser = None
        page = None
        try:
            browser = await p.chromium.launch(
                executable_path=chrome_path,
                headless=False,
                proxy={"server": proxy},
                args=["--no-sandbox"],
            )
            page = await browser.new_page()
            response = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=nav_timeout_ms,
            )
            await page.wait_for_timeout(render_wait_ms)
            snapshot = await page.evaluate(_EXTRACT_PAGE_JS)
            if not isinstance(snapshot, dict):
                return {}
            snapshot = dict(snapshot)
            snapshot["initial_status"] = getattr(response, "status", None) if response is not None else None
            return snapshot
        finally:
            try:
                if page is not None:
                    try:
                        await asyncio.wait_for(page.close(), timeout=_CLOSE_TIMEOUT_S)
                    except Exception:
                        pass
            finally:
                if browser is not None:
                    try:
                        await asyncio.wait_for(browser.close(), timeout=_CLOSE_TIMEOUT_S)
                    except Exception:
                        pass


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _RequestHandler(BaseHTTPRequestHandler):
    server_version = "GettyBrowserHost/1.0"

    def __init__(self, app: GettyBrowserServer, *args: Any, **kwargs: Any) -> None:
        self.app = app
        super().__init__(*args, **kwargs)

    def setup(self) -> None:
        super().setup()
        self.request.settimeout(30.0)

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress BaseHTTPRequestHandler default stderr logging; we log safely ourselves.
        pass

    def _send_json(self, code: int, data: dict[str, Any]) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_bounded_json(self) -> dict[str, Any] | None:
        transfer_encoding = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        if transfer_encoding:
            self._send_json(400, {"error": "bad_request"})
            return None

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(400, {"error": "bad_request"})
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"error": "bad_request"})
            return None

        if length <= 0:
            self._send_json(400, {"error": "bad_request"})
            return None
        if length > self.app.max_body_bytes:
            self._send_json(413, {"error": "body_too_large"})
            return None

        raw = self.rfile.read(length)
        if len(raw) != length:
            self._send_json(400, {"error": "bad_request"})
            return None

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"error": "bad_request"})
            return None

        if not isinstance(payload, dict):
            self._send_json(400, {"error": "bad_request"})
            return None

        return payload

    def do_GET(self) -> None:
        path, _, _ = self.path.partition("?")
        if path == "/health":
            self._send_json(200, {"ok": True, "busy": self.app.is_busy()})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        path, _, _ = self.path.partition("?")
        if path != "/search":
            self._send_json(404, {"error": "not_found"})
            return

        if not self.app.check_auth(self.headers.get("Authorization")):
            self._send_json(401, {"error": "unauthorized"})
            return

        payload = self._read_bounded_json()
        if payload is None:
            return

        try:
            url = validate_getty_url(payload.get("url"))
        except InvalidUrlError:
            self._send_json(400, {"error": "invalid_url"})
            return

        status, resp = self.app.handle_search(url)
        self._send_json(status, resp)


class GettyBrowserServer:
    """Single-browser host HTTP service for Getty preview fetches."""

    def __init__(
        self,
        *,
        token: str,
        proxy: str,
        bind: str = "127.0.0.1",
        port: int = 8118,
        chrome_path: str = "/usr/bin/google-chrome",
        lock_wait_s: float = 55.0,
        nav_timeout_ms: int = 60000,
        render_wait_ms: int = 30000,
        browser_timeout_s: float = 100.0,
        max_body_bytes: int = 16384,
        fetcher: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("GETTY_BROWSER_TOKEN must be non-empty")
        if not isinstance(proxy, str) or not proxy.strip():
            raise ValueError("GETTY_BROWSER_PROXY must be non-empty")

        self.token = token.strip()
        self.proxy = proxy.strip()
        self.bind = bind
        self.port = port
        self.chrome_path = chrome_path
        self.lock_wait_s = lock_wait_s
        self.nav_timeout_ms = nav_timeout_ms
        self.render_wait_ms = render_wait_ms
        self.browser_timeout_s = browser_timeout_s
        self.max_body_bytes = max_body_bytes
        self._fetcher = fetcher or self._default_fetcher

        self._browser_lock = threading.Lock()
        self._httpd: _ReusableThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _default_fetcher(self, url: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            return await asyncio.wait_for(
                run_patchright_navigation(
                    url=url,
                    proxy=self.proxy,
                    chrome_path=self.chrome_path,
                    nav_timeout_ms=self.nav_timeout_ms,
                    render_wait_ms=self.render_wait_ms,
                ),
                timeout=self.browser_timeout_s,
            )

        return asyncio.run(_run())

    def check_auth(self, auth_header: str | None) -> bool:
        if not isinstance(auth_header, str):
            return False
        parts = auth_header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        return hmac.compare_digest(parts[1], self.token)

    def is_busy(self) -> bool:
        return self._browser_lock.locked()

    def handle_search(self, url: str) -> tuple[int, dict[str, Any]]:
        t0 = time.monotonic()
        url_path = urlsplit(url).path
        acquired = self._browser_lock.acquire(timeout=self.lock_wait_s)
        if not acquired:
            log.warning("search path=%s status=503 reason=busy", url_path)
            return 503, {"error": "busy"}

        try:
            snapshot = self._fetcher(url)
            status, payload = classify_page_snapshot(snapshot)
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            count = len(payload.get("images", [])) if status == 200 else 0
            err = payload.get("error", "")
            log.info(
                "search path=%s status=%d images=%d error=%s duration_ms=%d",
                url_path,
                status,
                count,
                err or "-",
                elapsed_ms,
            )
            return status, payload
        except Exception as exc:
            elapsed_ms = int(round((time.monotonic() - t0) * 1000))
            safe_msg = _redact(f"{type(exc).__name__}: {exc}", token=self.token)
            log.error(
                "search path=%s status=502 duration_ms=%d exc=%s",
                url_path,
                elapsed_ms,
                safe_msg,
            )
            return 502, {"error": "browser_failed"}
        finally:
            self._browser_lock.release()

    def start(self) -> None:
        handler = partial(_RequestHandler, self)
        self._httpd = _ReusableThreadingHTTPServer((self.bind, self.port), handler)
        self.port = self._httpd.server_address[1]
        log.info("Listening on %s:%d", self.bind, self.port)
        self._httpd.serve_forever()

    def start_background(self) -> None:
        handler = partial(_RequestHandler, self)
        self._httpd = _ReusableThreadingHTTPServer((self.bind, self.port), handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def shutdown(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


def config_from_env(environ: dict[str, str] | None = None) -> ServerConfig:
    env = os.environ if environ is None else environ
    token = (env.get("GETTY_BROWSER_TOKEN") or "").strip()
    if not token:
        raise ValueError("GETTY_BROWSER_TOKEN is required and must be non-empty")

    proxy = (env.get("GETTY_BROWSER_PROXY") or "").strip()
    if not proxy:
        raise ValueError("GETTY_BROWSER_PROXY is required (direct fallback is disabled)")

    bind = (env.get("GETTY_BROWSER_BIND") or "127.0.0.1").strip() or "127.0.0.1"
    port = int(env.get("GETTY_BROWSER_PORT") or "8118")
    chrome_path = (env.get("GETTY_BROWSER_CHROME_PATH") or "/usr/bin/google-chrome").strip() or "/usr/bin/google-chrome"
    lock_wait_s = float(env.get("GETTY_BROWSER_LOCK_WAIT_S") or "55")
    nav_timeout_ms = int(env.get("GETTY_BROWSER_NAV_TIMEOUT_MS") or "60000")
    render_wait_ms = int(env.get("GETTY_BROWSER_RENDER_WAIT_MS") or "30000")
    browser_timeout_s = float(env.get("GETTY_BROWSER_TIMEOUT_S") or "100")

    return ServerConfig(
        token=token,
        proxy=proxy,
        bind=bind,
        port=port,
        chrome_path=chrome_path,
        lock_wait_s=lock_wait_s,
        nav_timeout_ms=nav_timeout_ms,
        render_wait_ms=render_wait_ms,
        browser_timeout_s=browser_timeout_s,
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        cfg = config_from_env()
    except ValueError as exc:
        log.error("Configuration error: %s", exc)
        sys.exit(1)

    srv = GettyBrowserServer(
        token=cfg.token,
        proxy=cfg.proxy,
        bind=cfg.bind,
        port=cfg.port,
        chrome_path=cfg.chrome_path,
        lock_wait_s=cfg.lock_wait_s,
        nav_timeout_ms=cfg.nav_timeout_ms,
        render_wait_ms=cfg.render_wait_ms,
        browser_timeout_s=cfg.browser_timeout_s,
        max_body_bytes=cfg.max_body_bytes,
    )

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    srv.start()


if __name__ == "__main__":
    main()
