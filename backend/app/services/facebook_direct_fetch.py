"""Read public Facebook pages from the server IP or our relays (no proxy, no cookies). Jina stays the fallback.

Egresses are the VPS IP (``vps``) plus the owner-managed Cloudflare relays listed in ``FACEBOOK_DIRECT_RELAYS``
(``relay0``, ``relay1``, ...). Requests rotate round-robin over the egresses that are not paused; each egress keeps
its own pacing and block backoff, so a block on one never pauses the others. Relay URLs are secret-like: logs only
ever name the egress, never the relay URL.
"""

from __future__ import annotations

from dataclasses import dataclass
import functools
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
_RELAYS_ENV = "FACEBOOK_DIRECT_RELAYS"
_RELAY_TARGET = "https://www.facebook.com"
_VPS = "vps"

_lock = threading.Lock()
# Per-egress state, keyed by egress name ("vps", "relay0", ...).
_last_request_at: dict[str, float] = {}
_consecutive_blocks: dict[str, int] = {}
_backoff_level: dict[str, int] = {}
_paused_until: dict[str, float] = {}
_cursor = 0
# Egress of the last successful fetch in this thread, so record_parse_hit/miss hit the right egress.
_thread_state = threading.local()
_sleep = time.sleep


@dataclass(frozen=True)
class DirectResponse:
    status_code: int
    final_url: str
    text: str
    size: int


@functools.lru_cache(maxsize=8)
def _parse_relays(raw: str) -> tuple[str, ...]:
    """https relay base URLs from the comma-separated env value; blanks and invalid entries are ignored."""
    relays: list[str] = []
    for item in raw.split(","):
        candidate = item.strip()
        if not candidate or any(ch.isspace() for ch in candidate):
            continue
        try:
            parsed = urlparse(candidate)
            host = parsed.hostname
        except ValueError:
            continue
        if parsed.scheme.lower() != "https" or not host:
            continue
        if candidate not in relays:
            relays.append(candidate)
    return tuple(relays)


def _relay_urls() -> tuple[str, ...]:
    return _parse_relays(os.environ.get(_RELAYS_ENV, "") or "")


def _egresses() -> list[tuple[str, str | None]]:
    """[(name, relay_url)] in rotation order: the VPS IP first, then relays in env order."""
    return [(_VPS, None)] + [(f"relay{idx}", relay) for idx, relay in enumerate(_relay_urls())]


def is_enabled() -> bool:
    """True unless disabled by env or every egress is paused after consecutive blocks."""
    if os.environ.get(_ENV_SWITCH, "1").strip() == "0":
        return False
    names = [name for name, _ in _egresses()]
    now = time.monotonic()
    with _lock:
        return any(now >= _paused_until.get(name, 0.0) for name in names)


def _pick_egress() -> tuple[str, str | None] | None:
    """Next egress that is not paused (round-robin), or None when all are paused."""
    global _cursor
    egresses = _egresses()
    now = time.monotonic()
    with _lock:
        count = len(egresses)
        for offset in range(count):
            idx = (_cursor + offset) % count
            name, relay_url = egresses[idx]
            if now >= _paused_until.get(name, 0.0):
                _cursor = (idx + 1) % count
                return name, relay_url
    return None


def _http_get(url: str) -> DirectResponse:
    """One cookie-less GET from the server IP with a real Chrome fingerprint (no proxy, env proxies ignored)."""
    from curl_cffi import requests as curl_requests  # lazy: tests patch _http_get

    with curl_requests.Session(impersonate="chrome", trust_env=False) as session:
        resp = session.get(url, headers=DIRECT_HEADERS, timeout=_TIMEOUT_SECONDS, allow_redirects=True)
    return DirectResponse(resp.status_code, str(resp.url), resp.text, len(resp.content))


def _relay_get(relay_url: str, url: str) -> DirectResponse:
    """One cookie-less GET through a relay; Facebook sees the relay's IP. Relays do not report the final URL."""
    from curl_cffi import requests as curl_requests  # lazy: tests patch _relay_get

    parsed = urlparse(url)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    headers = {**DIRECT_HEADERS, "x-relay-target": _RELAY_TARGET, "x-relay-path": path}
    with curl_requests.Session(impersonate="chrome", trust_env=False) as session:
        resp = session.get(relay_url, headers=headers, timeout=_TIMEOUT_SECONDS, allow_redirects=False)
    return DirectResponse(resp.status_code, url, resp.text, len(resp.content))


def _record_block(egress: str, reason: str) -> None:
    pause_seconds: int | None = None
    with _lock:
        blocks = _consecutive_blocks.get(egress, 0) + 1
        if blocks >= _FAILURES_BEFORE_BACKOFF:
            level = _backoff_level.get(egress, 0)
            pause_seconds = _BACKOFF_STEPS_SECONDS[min(level, len(_BACKOFF_STEPS_SECONDS) - 1)]
            _paused_until[egress] = time.monotonic() + pause_seconds
            _backoff_level[egress] = level + 1
            blocks = 0
        _consecutive_blocks[egress] = blocks
    logger.debug("Facebook direct fetch: block recorded on %s (%s)", egress, reason)
    if pause_seconds is not None:
        logger.warning(
            "Facebook direct fetch: %s blocked %d times, pausing it %d s (other egresses or Jina cover meanwhile)",
            egress,
            _FAILURES_BEFORE_BACKOFF,
            pause_seconds,
        )


def _last_egress() -> str | None:
    return getattr(_thread_state, "egress", None)


def record_parse_miss() -> None:
    """Record a soft wall on the last fetch's egress when its grid HTML parsed to no photos."""
    egress = _last_egress()
    if egress is None:
        return
    _record_block(egress, "parse miss")


def record_parse_hit() -> None:
    """Reset the last fetch's egress block count and backoff level after its HTML parsed cleanly."""
    egress = _last_egress()
    if egress is None:
        return
    with _lock:
        _consecutive_blocks[egress] = 0
        _backoff_level[egress] = 0


def _is_allowed_facebook_url(url: str) -> bool:
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and parsed.netloc.lower() == "www.facebook.com"


def _is_relay_login_wall(lower_text: str) -> bool:
    return 'id="login_form"' in lower_text and "viewer_image" not in lower_text and "reaction_count" not in lower_text


def fetch_facebook_html(url: str) -> str | None:
    """Fetch a public https://www.facebook.com/... page via the next egress, or return None for Jina fallback."""
    _thread_state.egress = None
    if not is_enabled():
        return None
    if not _is_allowed_facebook_url(url):
        return None
    picked = _pick_egress()
    if picked is None:
        return None
    egress, relay_url = picked

    with _lock:
        last_at = _last_request_at.get(egress, 0.0)
    if last_at > 0.0:
        gap = random.uniform(*_MIN_GAP_SECONDS)
        elapsed = time.monotonic() - last_at
        if elapsed < gap:
            _sleep(gap - elapsed)

    try:
        resp = _http_get(url) if relay_url is None else _relay_get(relay_url, url)
    except Exception as exc:
        with _lock:
            _last_request_at[egress] = time.monotonic()
        logger.info("Facebook direct fetch via %s: %s failed (%s)", egress, url, type(exc).__name__)
        _record_block(egress, type(exc).__name__)
        return None

    with _lock:
        _last_request_at[egress] = time.monotonic()

    if resp.status_code != 200:
        logger.info("Facebook direct fetch via %s: %s returned HTTP %d", egress, url, resp.status_code)
        _record_block(egress, f"HTTP {resp.status_code}")
        return None

    if relay_url is None:
        try:
            parsed_final = urlparse(resp.final_url)
        except ValueError:
            parsed_final = None
        final_host = (parsed_final.netloc or "").lower() if parsed_final is not None else ""
        final_path = (parsed_final.path or "") if parsed_final is not None else ""
        if final_host != "www.facebook.com":
            logger.info("Facebook direct fetch via %s: %s redirected to unexpected host %s", egress, url, final_host)
            _record_block(egress, f"unexpected host {final_host}")
            return None
        if final_path.startswith(("/login", "/checkpoint", "/recover")):
            logger.info("Facebook direct fetch via %s: %s redirected to %s", egress, url, final_path)
            _record_block(egress, f"redirect {final_path}")
            return None

    if resp.size > _MAX_BYTES:
        logger.info("Facebook direct fetch via %s: %s exceeded max size (%d bytes)", egress, url, resp.size)
        return None

    lower_text = resp.text.lower()
    if any(marker in lower_text for marker in _BLOCK_MARKERS):
        logger.info("Facebook direct fetch via %s: %s returned block page", egress, url)
        _record_block(egress, "block page")
        return None
    if relay_url is not None and _is_relay_login_wall(lower_text):
        logger.info("Facebook direct fetch via %s: %s returned the login wall", egress, url)
        _record_block(egress, "login wall")
        return None

    # The caller records hit/miss after parsing: a 200 page can still be an empty soft wall.
    _thread_state.egress = egress
    return resp.text
