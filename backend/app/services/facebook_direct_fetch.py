"""Read public Facebook pages straight from the server IP (no proxy, no cookies). Jina stays the fallback."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import random
import threading
import time
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DIRECT_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

_TIMEOUT_SECONDS = 25.0
_MAX_BYTES = 8 * 1024 * 1024
_MIN_GAP_SECONDS = (4.0, 10.0)
_FAILURES_BEFORE_BACKOFF = 3
_BACKOFF_STEPS_SECONDS = (120, 300, 600, 900)
_BLOCK_MARKERS = ("you're temporarily blocked", "temporarily blocked", "rate limit")
_ENV_SWITCH = "FACEBOOK_DIRECT_FETCH"

_lock = threading.Lock()
_last_request_at = 0.0
_consecutive_blocks = 0
_backoff_level = 0
_paused_until = 0.0
_sleep = time.sleep


@dataclass(frozen=True)
class DirectResponse:
    status_code: int
    final_url: str
    text: str
    size: int


def is_enabled() -> bool:
    """True unless disabled by env or paused after consecutive direct-fetch blocks."""
    if os.environ.get(_ENV_SWITCH, "1").strip() == "0":
        return False
    now = time.monotonic()
    with _lock:
        return now >= _paused_until


def _http_get(url: str) -> DirectResponse:
    """One cookie-less GET from the server IP with a real Chrome fingerprint (no proxy, env proxies ignored)."""
    from curl_cffi import requests as curl_requests  # lazy: tests patch _http_get

    with curl_requests.Session(impersonate="chrome", trust_env=False) as session:
        resp = session.get(url, headers=DIRECT_HEADERS, timeout=_TIMEOUT_SECONDS, allow_redirects=True)
    return DirectResponse(resp.status_code, str(resp.url), resp.text, len(resp.content))


def _record_block(reason: str) -> None:
    global _consecutive_blocks, _backoff_level, _paused_until
    pause_seconds: int | None = None
    with _lock:
        _consecutive_blocks += 1
        if _consecutive_blocks >= _FAILURES_BEFORE_BACKOFF:
            pause_seconds = _BACKOFF_STEPS_SECONDS[min(_backoff_level, len(_BACKOFF_STEPS_SECONDS) - 1)]
            _paused_until = time.monotonic() + pause_seconds
            _backoff_level += 1
            _consecutive_blocks = 0
    logger.debug("Facebook direct fetch: block recorded (%s)", reason)
    if pause_seconds is not None:
        logger.warning(
            "Facebook direct fetch: blocked %d times, pausing %d s (Jina covers meanwhile)",
            _FAILURES_BEFORE_BACKOFF,
            pause_seconds,
        )


def record_parse_miss() -> None:
    """Record a soft wall when a direct grid HTML page parsed to no photos."""
    _record_block("parse miss")


def record_parse_hit() -> None:
    """Reset consecutive block count and backoff level after direct HTML parsed cleanly."""
    global _consecutive_blocks, _backoff_level
    with _lock:
        _consecutive_blocks = 0
        _backoff_level = 0


def _is_allowed_facebook_url(url: str) -> bool:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and parsed.netloc.lower() == "www.facebook.com"


def fetch_facebook_html(url: str) -> str | None:
    """Fetch a public https://www.facebook.com/... page directly, or return None for Jina fallback."""
    global _last_request_at
    if not is_enabled():
        return None
    if not _is_allowed_facebook_url(url):
        return None

    with _lock:
        last_at = _last_request_at
    if last_at > 0.0:
        gap = random.uniform(*_MIN_GAP_SECONDS)
        elapsed = time.monotonic() - last_at
        if elapsed < gap:
            _sleep(gap - elapsed)

    try:
        resp = _http_get(url)
    except Exception as exc:
        with _lock:
            _last_request_at = time.monotonic()
        logger.info("Facebook direct fetch: %s failed (%s)", url, type(exc).__name__)
        _record_block(type(exc).__name__)
        return None

    with _lock:
        _last_request_at = time.monotonic()

    if resp.status_code != 200:
        logger.info("Facebook direct fetch: %s returned HTTP %d", url, resp.status_code)
        _record_block(f"HTTP {resp.status_code}")
        return None

    try:
        parsed_final = urlparse(resp.final_url)
    except ValueError:
        parsed_final = None
    final_host = (parsed_final.netloc or "").lower() if parsed_final is not None else ""
    final_path = (parsed_final.path or "") if parsed_final is not None else ""
    if final_host != "www.facebook.com":
        logger.info("Facebook direct fetch: %s redirected to unexpected host %s", url, final_host)
        _record_block(f"unexpected host {final_host}")
        return None
    if final_path.startswith(("/login", "/checkpoint", "/recover")):
        logger.info("Facebook direct fetch: %s redirected to %s", url, final_path)
        _record_block(f"redirect {final_path}")
        return None

    if resp.size > _MAX_BYTES:
        logger.info("Facebook direct fetch: %s exceeded max size (%d bytes)", url, resp.size)
        return None

    lower_text = resp.text.lower()
    if any(marker in lower_text for marker in _BLOCK_MARKERS):
        logger.info("Facebook direct fetch: %s returned block page", url)
        _record_block("block page")
        return None

    # The caller records hit/miss after parsing: a 200 page can still be an empty soft wall.
    return resp.text
