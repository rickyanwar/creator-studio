"""Gallery image downloader — collects candidate image URLs via Getty + Flickr.

Sources fetched per keyword (in the same download_images call):
  - Flickr (first, up to half of max_num, or full max_num when Getty is paused):
    taken-date window yesterday..today WIB, falling back through older
    windows (`FLICKR_FALLBACK_WINDOWS`, 1 page each) when too few new URLs are found,
    via Flickr search page rendered as markdown by 9Router/jina-reader.
  - Getty (remainder): editorial search via the private host browser service
    when `gallery_getty_browser_url` is configured, or legacy 9Router/jina-reader
    when blank, newest-first. Still records `source_engine="9router"` for Getty
    provenance compatibility across API and existing tests. Unresolved bot-check
    pages pause the active Getty transport for 6 h (`SourceBlocked`) while keeping
    transport-scoped block metadata in Redis for 14 days.

Both sources use `_fetch_and_store` for dedup (query-stripped `_dedup_key`, while
retaining the full signed URL to download the image), per-keyword min-size
validation, and optional vision-gating (`gate_and_label_image`, rejecting
crowd/stage/logo-only shots, screenshots, and blurry/tiny/obstructed subjects).

Note: search-result previews are often watermarked/licensed thumbnails capped at
~612px on the long side. Ensure the caller's min-size and licensing fit the use.
"""

import hashlib
import io
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from PIL import Image, ImageOps

from app.config import get_settings

logger = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
_FETCH_TIMEOUT = 20.0

# Hard wall-clock budget for one _fetch_and_store call (2026-09-02). Found
# via a real production keyword ("franco colapinto") whose available photo
# pool happened to skew almost entirely toward crowd/press-conference/parade
# shots — every one correctly rejected by classify_and_gate_image, but at
# ~5-10s per candidate (download + vision gate) that meant grinding through
# up to `max_num * 2` URLs (up to a few hundred) with a near-0% hit rate,
# tying up a worker slot for 45+ minutes on a single keyword. Nothing here
# was actually broken — just unbounded — so this caps it: past this budget,
# stop searching and return whatever was found so far (same code path as
# normally running out of URLs early), rather than exhausting the full list.
# The keyword's next scheduled run picks up wherever dedup (skip_urls)
# leaves off, so a capped run never loses images, only defers them.
_FETCH_LOOP_TIME_BUDGET_SECONDS = 900  # 15 minutes


@dataclass
class DownloadedImage:
    source_url: str
    local_path: str
    filename: str
    width: int
    height: int
    engine: str  # "9router" (Getty, including host browser transport) | "flickr" | "manual"
    label: str | None = None  # vision label: "face" | "action" | "other"
    captured_at: date | None = None  # shot date parsed from the Getty caption, if found
    attributes: dict | None = None
    allow_low_quality: bool = False


def keyword_slug(keyword: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", keyword.lower()).strip("_") or "keyword"


NICHE_SEARCH_HINT: dict[str, str] = {
    "F1": "Formula 1",
    "MotoGP": "MotoGP",
    "WorldSBK": "WorldSBK",
    "UFC": "UFC",
    "Boxing": "boxing",
    "NBA": "NBA",
}


def download_images(
    keyword: str,
    dest_dir: str | Path,
    max_num: int = 50,
    min_size: tuple[int, int] = (500, 500),
    license_filter: str = "commercial,modify",  # kept for API compat; unused by the 9Router backend
    skip_urls: set[str] | frozenset[str] = frozenset(),
    max_pages: int | None = None,
    allow_topup: bool = True,
    search_hint: str | None = None,
    vision_gate: bool = True,
    flickr_fallback: bool = True,
) -> list[DownloadedImage]:
    """Collect image URLs for a keyword and download the ones that pass dedup
    (skip_urls) and min-size validation.

    Sources (same call, Flickr first):
      - Flickr: taken yesterday..today WIB (with fallback to older windows up
        to 90 days back while too few new URLs are found; `flickr_fallback=False`
        turns the older windows off), up to half of max_num
        (or full max_num when Getty is paused).
      - Getty (9router): remainder of max_num.

    `allow_topup=False` skips the "{keyword} press" top-up phrase even if the
    bare search underdelivers — a second paid web/fetch call that only pays
    off for a keyword worth building a deep archive for. The scheduled
    downloader passes False for quiet-tier keywords (see
    gallery_downloader.download_keyword); an explicit "Download Now" leaves
    the default True."""
    results: list[DownloadedImage] = []

    flickr_max = max_num if getty_paused() else (max_num + 1) // 2
    try:
        f_urls, f_dates = _collect_urls_flickr(
            keyword, flickr_max * 2, skip_urls, allow_fallback=flickr_fallback,
        )
        if f_urls:
            results += _fetch_and_store(
                f_urls, dest_dir, flickr_max, min_size, skip_urls,
                "flickr", subject=keyword, captured_dates=f_dates, vision_gate=vision_gate,
            )
    except Exception as exc:
        logger.warning(
            "Gallery: Flickr source failed for %r (%s); continuing with Getty", keyword, exc,
        )

    remaining = max_num - len(results)
    if remaining > 0:
        try:
            urls, captured_dates = _collect_urls_9router(
                keyword, remaining * 2, skip_urls, max_pages, allow_topup, search_hint=search_hint,
            )
        except Exception:
            if results:
                logger.warning(
                    "Gallery: Getty source failed for %r; returning %d partial Flickr result(s)",
                    keyword, len(results),
                )
                return results
            raise
        if not urls:
            if not results:
                logger.info(
                    "Gallery: no new image URLs for keyword %r (all already downloaded)", keyword,
                )
            return results

        results += _fetch_and_store(
            urls, dest_dir, remaining, min_size, skip_urls, "9router",
            subject=keyword, captured_dates=captured_dates, vision_gate=vision_gate,
        )

    return results


# ─────────────────────────────────────────────────────────────────────────────
# URL collector — 9Router /v1/web/fetch (jina-reader)
# ─────────────────────────────────────────────────────────────────────────────

# Matches image URLs inside the markdown jina-reader returns, e.g.
# ![Image 1: ...](https://media.gettyimages.com/id/123/photo/foo.jpg?s=612x612&...)
_IMG_URL_RE = re.compile(
    r"https?://[^\s)\"'<>]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s)\"'<>]*)?",
    re.IGNORECASE,
)

# Broader fallback for markdown image links whose URL has no recognizable file
# extension — e.g. Google Images' thumbnail proxy
# (`https://encrypted-tbn0.gstatic.com/images?q=tbn:...`) has no .jpg/.png
# suffix for _IMG_URL_RE to match. Captures the URL inside markdown image
# syntax ![...](url) regardless of extension. Only used for sources where
# _IMG_URL_RE comes back empty (see design_images.fetch_topic_datauri).
_MD_IMG_ANY_RE = re.compile(r"!\[[^\]]*\]\((https?://[^\s)\"'<>]+)\)")

# Same shape as _IMG_URL_RE but also captures the alt-text caption, e.g.
# ![Marc Marquez ... at Silverstone Circuit on August 09, 2026 in
# Northampton, England.](https://media.gettyimages.com/id/.../photo/foo.jpg?...)
# — Getty editorial captions consistently dateline the shot this way, so the
# capture date can be read straight out of text we already paid to fetch, at
# zero extra web/fetch cost. Only used by the gallery-keyword download path
# (_collect_urls_for_phrase); the shared _IMG_URL_RE stays untouched for
# design_images.py's single-image fetch, which doesn't need the date.
_CAPTION_IMG_RE = re.compile(
    r"!\[([^\]]*)\]\((https?://[^\s)\"'<>]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s)\"'<>]*)?)\)",
    re.IGNORECASE,
)

_MONTH_NAMES = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_CAPTION_DATE_RE = re.compile(
    r"\bon\s+(" + "|".join(_MONTH_NAMES) + r")\s+(\d{1,2}),?\s+(\d{4})\b",
    re.IGNORECASE,
)


def _parse_caption_date(caption: str) -> date | None:
    """Best-effort shot date from a Getty editorial caption. Returns None for
    captions that don't dateline this way (e.g. non-Getty sources) — callers
    treat a missing date as "unknown", never as an error."""
    m = _CAPTION_DATE_RE.search(caption)
    if not m:
        return None
    month = _MONTH_NAMES[m.group(1).lower()]
    try:
        return date(int(m.group(3)), month, int(m.group(2)))
    except ValueError:
        return None


def _dedup_key(url: str) -> str:
    """Stable per-image dedup key. Getty signs each media URL with a `c=`
    signature that changes every fetch, so dedup on the path without its query
    string — the same photo always maps to the same key across runs."""
    return url.split("?", 1)[0]


def _log_fetch_event(
    context: str, keyword: str | None, niche: str | None, url: str,
    error_message: str | None, latency_ms: int,
) -> None:
    """Fire-and-forget log of one paid web/fetch call — see
    app.models.gallery_fetch_events. Swallows its own failures (a logging
    hiccup must never break the actual fetch it's observing) and opens its
    own short-lived session rather than threading `db` through every caller
    of _9router_fetch_markdown, several of which don't have one in scope."""
    try:
        from app.database import SessionLocal
        from app.models.gallery_fetch_events import GalleryFetchEvent

        db = SessionLocal()
        try:
            db.add(GalleryFetchEvent(
                context=context, keyword=keyword, niche=niche, url=url[:1024],
                success=error_message is None, error_message=error_message, latency_ms=latency_ms,
            ))
            db.commit()
        finally:
            db.close()
    except Exception:
        logger.debug("Gallery: fetch-event logging failed (non-fatal)", exc_info=True)


class WebFetchUnavailable(RuntimeError):
    """The configured web-fetch provider or router is unavailable."""


class WebFetchBalanceUnavailable(WebFetchUnavailable):
    """The configured web-fetch provider has returned HTTP 402."""


_COMPACT_UNAVAILABLE_400_PATTERNS = (
    ("unsupported format", "web_fetch_unsupported_format"),
    ("no credentials", "web_fetch_no_credentials"),
)


def _response_error_text(resp: httpx.Response) -> str:
    """Extract lowercase error text from an HTTP error response for fixed-code classification."""
    try:
        body = resp.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            if isinstance(msg, str):
                return msg.lower()
        elif isinstance(err, str):
            return err.lower()
        for key in ("message", "detail"):
            val = body.get(key)
            if isinstance(val, str):
                return val.lower()
    try:
        return (resp.text or "").lower()
    except Exception:
        return ""


def _compact_unavailable_code(resp: httpx.Response) -> str | None:
    """Return a safe fixed error code when a compact web-fetch response reflects a router/provider outage."""
    status = getattr(resp, "status_code", None)
    if not isinstance(status, int) or isinstance(status, bool):
        return None
    if status == 400:
        err_text = _response_error_text(resp)
        for needle, code in _COMPACT_UNAVAILABLE_400_PATTERNS:
            if needle in err_text:
                return code
        return None
    if status == 401:
        return "web_fetch_unauthorized"
    if status == 403:
        return "web_fetch_forbidden"
    if status == 429:
        return "web_fetch_rate_limited"
    if 500 <= status <= 599:
        return "web_fetch_upstream_unavailable"
    return None


WEB_FETCH_BALANCE_PAUSE_SECONDS = 15 * 60


class SourceBlocked(RuntimeError):
    """Raised when an upstream photo source serves an anti-bot challenge page."""


GETTY_BLOCK_KEY = "gallery:source_blocked:getty"
GETTY_PAUSE_KEY = "gallery:source_paused:getty"
GETTY_BROWSER_BLOCK_KEY = "gallery:source_blocked:getty_browser"
GETTY_BROWSER_PAUSE_KEY = "gallery:source_paused:getty_browser"
GETTY_BLOCK_PAUSE_SECONDS = 6 * 3600
_GETTY_BLOCK_TTL_SECONDS = 14 * 24 * 3600
_GETTY_BROWSER_TIMEOUT_SECONDS = 180.0
_GETTY_BROWSER_CONNECT_TIMEOUT_SECONDS = 5.0
_GETTY_MEDIA_HOST = "media.gettyimages.com"
_COLLECTION_TIME_BUDGET_SECONDS = 600.0
_GETTY_CDN_MIN_INTERVAL_SECONDS = 2.0


def _getty_browser_configured() -> bool:
    return bool((getattr(get_settings(), "gallery_getty_browser_url", "") or "").strip())


def _active_getty_keys() -> tuple[str, str]:
    if _getty_browser_configured():
        return GETTY_BROWSER_BLOCK_KEY, GETTY_BROWSER_PAUSE_KEY
    return GETTY_BLOCK_KEY, GETTY_PAUSE_KEY


def _is_getty_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "gettyimages.com" or host.endswith(".gettyimages.com")


def _is_bot_check_page(text: str) -> bool:
    if not text or len(text) >= 3000:
        return False
    lower = text.lower()
    if "performing security verification" in lower:
        return True
    return any(line.strip().startswith("title: just a moment") for line in lower.splitlines())


def _redis():
    try:
        import redis

        url = get_settings().redis_url
        if not isinstance(url, str) or not url:
            return None
        return redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
    except Exception as exc:
        logger.debug("Gallery: Redis unavailable (%s)", exc)
        return None


def getty_block(keys: tuple[str, str] | None = None) -> dict | None:
    """Return stored Getty block metadata {"since": iso, "last_seen": iso} or None
    for the active Getty transport (or the specified Redis key pair)."""
    block_key, _ = keys or _active_getty_keys()
    r = _redis()
    if r is None:
        return None
    try:
        raw = r.get(block_key)
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.debug("Gallery: failed to read Getty block state (%s)", exc)
        return None


def getty_paused(keys: tuple[str, str] | None = None) -> bool:
    """Return True while the active Getty transport is paused after a bot check."""
    _, pause_key = keys or _active_getty_keys()
    r = _redis()
    if r is None:
        return False
    try:
        return bool(r.exists(pause_key))
    except Exception as exc:
        logger.debug("Gallery: failed to check Getty pause key (%s)", exc)
        return False


def _mark_getty_blocked(keys: tuple[str, str] | None = None) -> None:
    block_key, pause_key = keys or _active_getty_keys()
    r = _redis()
    if r is None:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        since = now_iso
        raw = r.get(block_key)
        if raw:
            try:
                existing = json.loads(raw)
                if isinstance(existing, dict) and existing.get("since"):
                    since = existing["since"]
            except Exception:
                pass
        payload = json.dumps({"since": since, "last_seen": now_iso})
        r.set(block_key, payload, ex=_GETTY_BLOCK_TTL_SECONDS)
        r.set(pause_key, "1", ex=GETTY_BLOCK_PAUSE_SECONDS)
    except Exception as exc:
        logger.debug("Gallery: failed to mark Getty blocked (%s)", exc)


def _clear_getty_block(keys: tuple[str, str] | None = None) -> None:
    block_key, pause_key = keys or _active_getty_keys()
    r = _redis()
    if r is None:
        return
    try:
        r.delete(block_key, pause_key)
    except Exception as exc:
        logger.debug("Gallery: failed to clear Getty block state (%s)", exc)


def _is_valid_getty_media_url(url: str) -> bool:
    if not isinstance(url, str) or not url:
        return False
    if any(ord(ch) < 32 or ch.isspace() or ch in "()\"'<>" for ch in url):
        return False
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    try:
        if parsed.port not in (None, 443):
            return False
    except ValueError:
        return False
    if parsed.fragment:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if host != _GETTY_MEDIA_HOST:
        return False
    if ".." in parsed.path.split("/"):
        return False
    return bool(re.fullmatch(r"/id/\d+/.+\.(?:jpg|jpeg|png|webp)", parsed.path, re.IGNORECASE))


def _sanitize_markdown_caption(caption: str) -> str:
    cleaned = re.sub(r"[\r\n]+", " ", caption)
    cleaned = cleaned.replace("[", "(").replace("]", ")")
    return cleaned.strip()


def _browser_payload_to_markdown(data: object) -> str:
    """Validate the host Getty browser JSON contract and format as markdown image lines."""
    if not isinstance(data, dict) or "images" not in data:
        raise RuntimeError("Getty browser service returned malformed response")
    images = data["images"]
    if not isinstance(images, list):
        raise RuntimeError("Getty browser service returned malformed images list")

    lines: list[str] = []
    for item in images:
        if not isinstance(item, dict):
            raise RuntimeError("Getty browser service returned malformed image entry")
        url = item.get("url")
        caption = item.get("caption")
        if not isinstance(url, str) or not isinstance(caption, str):
            raise RuntimeError("Getty browser service returned malformed image entry")
        if not _is_valid_getty_media_url(url):
            raise RuntimeError("Getty browser service returned invalid Getty media URL")
        lines.append(f"![{_sanitize_markdown_caption(caption)}]({url})")
    return "\n".join(lines)


def _sanitize_error_message(exc: Exception, secret: str = "") -> str:
    msg = str(exc) or type(exc).__name__
    if secret:
        msg = msg.replace(secret, "<redacted>")
    msg = re.sub(r"Bearer\s+\S+", "Bearer <redacted>", msg, flags=re.IGNORECASE)
    return msg[:512]


def _format_browser_http_error(resp: httpx.Response, body: object) -> str:
    if isinstance(body, dict) and isinstance(body.get("error"), str) and body["error"].strip():
        detail = body["error"].strip()[:200]
        return f"Getty browser service HTTP {resp.status_code}: {detail}"
    return f"Getty browser service HTTP {resp.status_code}"


def _getty_browser_fetch_markdown(
    search_url: str, context: str = "unknown", keyword: str | None = None, niche: str | None = None,
) -> str:
    """Fetch a Getty search/detail URL via the private host browser service.

    Does not fall back to 9Router/jina-reader when configured. Only an explicit
    HTTP 403 {"error": "challenge"} response pauses Getty fetches (using the
    browser-scoped Redis keys for 6 h); transport errors, non-challenge 4xx/5xx
    responses, and malformed payloads fail explicitly without marking a challenge."""
    keys = (GETTY_BROWSER_BLOCK_KEY, GETTY_BROWSER_PAUSE_KEY)
    if getty_paused(keys):
        raise SourceBlocked("Getty is paused: it answers with a bot check page")

    settings = get_settings()
    base = (settings.gallery_getty_browser_url or "").strip().rstrip("/")
    token = (settings.gallery_getty_browser_token or "").strip()

    started = time.monotonic()
    error_message: str | None = None
    try:
        if not base.startswith(("http://", "https://")):
            raise RuntimeError("Getty browser URL is invalid — cannot fetch Getty images")
        if not token:
            raise RuntimeError("Getty browser token is not configured — cannot fetch Getty images")

        timeout = httpx.Timeout(
            _GETTY_BROWSER_TIMEOUT_SECONDS,
            connect=_GETTY_BROWSER_CONNECT_TIMEOUT_SECONDS,
        )
        try:
            with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
                resp = client.post(
                    f"{base}/search",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                    json={"url": search_url},
                )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Getty browser service unavailable: {_sanitize_error_message(exc, token)}") from exc

        body: object = None
        try:
            body = resp.json()
        except Exception:
            body = None

        if resp.status_code == 403:
            if isinstance(body, dict) and body.get("error") == "challenge":
                _mark_getty_blocked(keys)
                logger.warning(
                    "Gallery: Getty browser service hit a bot check page; pausing Getty fetches for %dh",
                    GETTY_BLOCK_PAUSE_SECONDS // 3600,
                )
                raise SourceBlocked("Getty answered with a bot check page")
            raise RuntimeError(_format_browser_http_error(resp, body))

        if resp.status_code != 200:
            raise RuntimeError(_format_browser_http_error(resp, body))

        if body is None:
            raise RuntimeError("Getty browser service returned invalid JSON")

        markdown = _browser_payload_to_markdown(body)
        if getty_block(keys):
            _clear_getty_block(keys)
        return markdown
    except Exception as exc:
        error_message = _sanitize_error_message(exc, token)
        raise
    finally:
        latency_ms = int((time.monotonic() - started) * 1000)
        _log_fetch_event(context, keyword, niche, search_url, error_message, latency_ms)


def _9router_fetch_markdown(
    search_url: str, context: str = "unknown", keyword: str | None = None, niche: str | None = None,
) -> str:
    """Fetch a URL as markdown through the configured Getty browser service (for
    Getty URLs when gallery_getty_browser_url is set) or 9Router web-fetch."""
    if _is_getty_url(search_url) and _getty_browser_configured():
        return _getty_browser_fetch_markdown(
            search_url, context=context, keyword=keyword, niche=niche,
        )
    return _9router_fetch(search_url, context=context, keyword=keyword, niche=niche)


_COMPACT_TOKEN_LIMIT = 30_000
PINTEREST_GRID_FORMAT = "pinterest-image-grid"


def _9router_fetch(
    search_url: str, context: str = "unknown", keyword: str | None = None, niche: str | None = None,
    *, response_format: str | None = None, provider: str | None = None, timeout: float = 60.0,
) -> str:
    """Fetch URL content through 9Router web-fetch. Raises on transport/HTTP/API error.

    `context`/`keyword`/`niche` are purely for gallery_fetch_events logging
    (see _log_fetch_event) — they don't affect the fetch itself. Every
    caller should pass a `context` identifying what spent this call
    (gallery search, editorial fact-check, event date/time detection, ...)."""
    import time

    from app.services.facebook_photo_compact import COMPACT_FORMATS
    from app.services.nine_router import get_nine_router_config

    jina_keys = (GETTY_BLOCK_KEY, GETTY_PAUSE_KEY)
    is_getty = _is_getty_url(search_url)
    if is_getty and getty_paused(jina_keys):
        raise SourceBlocked("Getty is paused: it answers with a bot check page")

    settings = get_settings()
    cfg = get_nine_router_config()
    base = cfg.base_url
    if not base:
        raise RuntimeError("Router base URL is not configured — cannot fetch gallery images")

    started = time.monotonic()
    error_message: str | None = None
    fetch_provider = provider or settings.gallery_fetch_provider
    balance_key = f"webfetch:balance:{hashlib.sha256(base.encode()).hexdigest()}:{fetch_provider}"
    redis_client = _redis()
    if redis_client is not None:
        try:
            paused = bool(redis_client.exists(balance_key))
        except Exception:
            paused = False
        if paused:
            raise WebFetchBalanceUnavailable(f"HTTP 402 Payment Required: {fetch_provider} balance cooldown")
    payload = {"url": search_url, "provider": fetch_provider}
    if response_format:
        payload["format"] = response_format
    try:
        resp = httpx.post(
            f"{base}/web/fetch",
            headers={
                "Authorization": f"Bearer {cfg.api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout,
        )
        if resp.status_code == 402:
            if redis_client is not None:
                try:
                    redis_client.set(balance_key, "1", ex=WEB_FETCH_BALANCE_PAUSE_SECONDS)
                except Exception:
                    logger.debug("Web fetch: could not store balance cooldown", exc_info=True)
            logger.warning("Web fetch: provider %s returned HTTP 402; retry in %d min",
                           fetch_provider, WEB_FETCH_BALANCE_PAUSE_SECONDS // 60)
            raise WebFetchBalanceUnavailable(f"HTTP 402 Payment Required: {fetch_provider} balance unavailable")
        is_compact = response_format in COMPACT_FORMATS or response_format == PINTEREST_GRID_FORMAT
        if is_compact:
            unavailable_code = _compact_unavailable_code(resp)
            if unavailable_code is not None:
                raise WebFetchUnavailable(f"HTTP {resp.status_code} {unavailable_code}")
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(f"Router web-fetch error: {data['error']}")
        if is_compact:
            if not isinstance(data, dict):
                raise RuntimeError("Compact web fetch returned malformed response")
            usage = data.get("usage")
            tokens = usage.get("tokens") if isinstance(usage, dict) else None
            if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
                logger.info("Web fetch: context=%s provider=%s tokens=%d", context, fetch_provider, tokens)
                if tokens > _COMPACT_TOKEN_LIMIT:
                    raise RuntimeError("Compact web fetch exceeded 30,000 token limit")
            content = data.get("content")
            if content is not None and not isinstance(content, dict):
                raise RuntimeError("Compact web fetch returned malformed content")
            raw_text = content.get("text", "") if isinstance(content, dict) else ""
            if raw_text is None:
                raw_text = ""
            elif not isinstance(raw_text, str):
                raise RuntimeError("Compact web fetch returned malformed content")
            text = raw_text
        else:
            text = (data.get("content") or {}).get("text", "") if isinstance(data, dict) else ""
        if is_getty:
            if _is_bot_check_page(text):
                _mark_getty_blocked(jina_keys)
                logger.warning(
                    "Gallery: Getty returned a bot check page; pausing Getty fetches for %dh",
                    GETTY_BLOCK_PAUSE_SECONDS // 3600,
                )
                raise SourceBlocked("Getty answered with a bot check page")
            if getty_block(jina_keys):
                _clear_getty_block(jina_keys)
        return text
    except Exception as exc:
        error_message = str(exc)[:512]
        raise
    finally:
        latency_ms = int((time.monotonic() - started) * 1000)
        _log_fetch_event(context, keyword, niche, search_url, error_message, latency_ms)


# Extra search phrase tried only as a top-up when the base keyword search
# doesn't yield enough new images on its own (e.g. "marc marquez" running dry
# on fresh race-action shots) — surfaces different Getty editorial coverage
# (press conferences, paddock, interviews) than the bare name search. Only
# spent when needed, not on every run, since each page is a paid web/fetch call.
_TOPUP_QUERY_SUFFIX = "press"


def _collect_urls_for_phrase(
    phrase: str,
    max_num: int,
    skip_urls: set[str] | frozenset[str],
    seen_keys: set[str],
    pages: int,
    captured_dates: dict[str, date],
    errors: list[Exception] | None = None,
    deadline: float | None = None,
) -> list[str]:
    """Collect NEW candidate image URLs for one search phrase by fetching
    search-result pages (newest-first) through 9Router (jina-reader) and
    extracting image URLs from the returned markdown.

    Skips images already downloaded before (`skip_urls`, matched on the stable
    dedup key) and images already collected this run for ANY phrase
    (`seen_keys`, shared/mutated across phrases by the caller). Walks pages
    until enough new URLs are found, a page yields no new images (caught up —
    since results are sorted newest-first), or the page cap is reached.
    Returns full signed URLs (needed to actually download).

    `captured_dates` is shared/mutated across phrases like `seen_keys`: each
    newly collected URL's dedup key is mapped to its shot date, parsed for
    free from the Getty caption already sitting in this same markdown (see
    _parse_caption_date) — no extra web/fetch spent to learn it."""
    settings = get_settings()
    template = settings.gallery_search_url_template
    encoded = quote(phrase)
    stop_after = settings.gallery_stop_after_consecutive_dupes

    collected: list[str] = []
    consecutive_dupes = 0  # run of already-downloaded images (newest-first → older ahead)

    for page in range(1, pages + 1):
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning(
                "Gallery: collection time budget reached for %r before page %d (%d urls collected)",
                phrase, page, len(collected),
            )
            break
        search_url = template.format(query=encoded, page=page)
        try:
            markdown = _9router_fetch_markdown(search_url, context="gallery", keyword=phrase)
        except Exception as exc:
            logger.warning("Gallery: 9Router fetch failed for %r page %d (%s)", phrase, page, exc)
            if errors is not None:
                errors.append(exc)
            break

        page_matches = list(_CAPTION_IMG_RE.finditer(markdown))
        if not page_matches:
            break  # end of results

        page_new = 0
        early_stop = False
        for m in page_matches:
            caption, u = m.group(1), m.group(2)
            key = _dedup_key(u)
            if key in seen_keys:
                continue  # same image seen earlier this run (pagination overlap or other phrase)
            seen_keys.add(key)

            if key in skip_urls:
                consecutive_dupes += 1
                if stop_after and consecutive_dupes >= stop_after:
                    early_stop = True
                    break
                continue

            # genuinely new image
            consecutive_dupes = 0
            collected.append(u)
            page_new += 1
            found_date = _parse_caption_date(caption)
            if found_date:
                captured_dates[key] = found_date

        logger.info(
            "Gallery: phrase %r page %d — %d urls, %d new (consecutive already-have=%d)",
            phrase, page, len(page_matches), page_new, consecutive_dupes,
        )

        if early_stop:
            logger.info(
                "Gallery: phrase %r — stopped after %d consecutive already-downloaded images "
                "(newest-first, so older pages are already downloaded)",
                phrase, consecutive_dupes,
            )
            break
        if len(collected) >= max_num:
            break
        if page_new == 0:
            break  # whole page already downloaded → older pages too

    return collected


def _collect_urls_9router(
    keyword: str,
    max_num: int,
    skip_urls: set[str] | frozenset[str] = frozenset(),
    max_pages: int | None = None,
    allow_topup: bool = True,
    search_hint: str | None = None,
    errors: list[Exception] | None = None,
    deadline: float | None = None,
) -> tuple[list[str], dict[str, date]]:
    """Collect NEW candidate image URLs for a keyword, trying the bare keyword
    (or keyword + search_hint) first and only spending extra web/fetch calls on the
    "{keyword} press" variant if the bare search didn't find enough — see _TOPUP_QUERY_SUFFIX.
    `allow_topup=False` skips that second call outright.

    When the Getty host browser service is configured, enforces a 600s collection
    budget, skips the press top-up after a first-phrase error, preserves partial
    results from earlier pages, and re-raises genuine total failures rather than
    masquerading as an empty result.

    Returns (urls, captured_dates) — captured_dates maps each URL's dedup key
    to its parsed Getty shot date where one was found (see
    _collect_urls_for_phrase); a key absent from the dict just means no date
    could be parsed, not that lookup failed."""
    settings = get_settings()
    pages = max_pages if max_pages and max_pages > 0 else settings.gallery_max_pages
    seen_keys: set[str] = set()  # shared across phrases this run
    captured_dates: dict[str, date] = {}
    browser_mode = _getty_browser_configured()
    local_errors: list[Exception] = errors if errors is not None else []
    if deadline is None and browser_mode:
        deadline = time.monotonic() + _COLLECTION_TIME_BUDGET_SECONDS

    hint = search_hint.strip() if search_hint else None
    if hint and hint.lower() not in keyword.lower():
        first_phrase = f"{keyword} {hint}"
    else:
        first_phrase = keyword

    collected = _collect_urls_for_phrase(
        first_phrase, max_num, skip_urls, seen_keys, pages, captured_dates,
        errors=local_errors, deadline=deadline,
    )

    skip_topup = browser_mode and bool(local_errors)
    budget_ok = deadline is None or time.monotonic() < deadline
    if allow_topup and len(collected) < max_num and _TOPUP_QUERY_SUFFIX and not skip_topup and budget_ok:
        topup_phrase = f"{first_phrase} {_TOPUP_QUERY_SUFFIX}"
        remaining = max_num - len(collected)
        topup = _collect_urls_for_phrase(
            topup_phrase, remaining, skip_urls, seen_keys, pages, captured_dates,
            errors=local_errors, deadline=deadline,
        )
        if topup:
            logger.info("Gallery: keyword %r topped up with %d image(s) via %r", keyword, len(topup), topup_phrase)
        collected.extend(topup)

    if browser_mode and not collected and local_errors:
        raise local_errors[0]

    return collected, captured_dates


# ─────────────────────────────────────────────────────────────────────────────
# URL collector — Flickr search (second source, same call as Getty)
# ─────────────────────────────────────────────────────────────────────────────

# Matches Flickr photo CDN URLs; captures (server, photo_id, secret).
# Non-photo assets (combo.staticflickr.com, SVGs, etc.) don't match.
_FLICKR_IMG_RE = re.compile(
    r"https://live\.staticflickr\.com/(\d+)/(\d+)_([0-9a-f]+)(?:_[a-z])?\.jpg"
)

# WIB = UTC+7 (Waktu Indonesia Barat); used to define the taken-date window.
_WIB = timezone(timedelta(hours=7))

# Older non-overlapping taken-date windows (days back start, days back end,
# inclusive in WIB) tried in order while fewer than FLICKR_MIN_NEW_URLS are found.
FLICKR_FALLBACK_WINDOWS: tuple[tuple[int, int], ...] = ((7, 2), (30, 8), (90, 31))
# One stray hit (a private jet for "max verstappen") must not end the search.
FLICKR_MIN_NEW_URLS = 4


def flickr_taken_window(now: datetime | None = None) -> tuple[int, int, date]:
    """Return (min_ts, max_ts, window_start_date) for the Flickr taken-date
    filter, where the window covers yesterday 00:00 WIB through today
    23:59:59.999999 WIB (so Flickr's date filter catches everything shot in
    the last ~48 h that straddles WIB midnight)."""
    today = (now or datetime.now(timezone.utc)).astimezone(_WIB).date()
    start = datetime.combine(today - timedelta(days=1), dtime.min, tzinfo=_WIB)
    end = datetime.combine(today, dtime.max, tzinfo=_WIB)
    return int(start.timestamp()), int(end.timestamp()), today - timedelta(days=1)


def flickr_fallback_window(
    days_start: int,
    days_end: int,
    now: datetime | None = None,
) -> tuple[int, int, date]:
    """Return (min_ts, max_ts, window_start_date) for an older Flickr
    taken-date window from (today - days_start) 00:00 WIB through
    (today - days_end) 23:59:59.999999 WIB."""
    today = (now or datetime.now(timezone.utc)).astimezone(_WIB).date()
    start_date = today - timedelta(days=days_start)
    end_date = today - timedelta(days=days_end)
    start = datetime.combine(start_date, dtime.min, tzinfo=_WIB)
    end = datetime.combine(end_date, dtime.max, tzinfo=_WIB)
    return int(start.timestamp()), int(end.timestamp()), start_date


def flickr_large_url(server: str, photo_id: str, secret: str) -> str:
    """Return the 1024-px Flickr CDN URL for a photo (size suffix _b)."""
    return f"https://live.staticflickr.com/{server}/{photo_id}_{secret}_b.jpg"


def _collect_flickr_window(
    keyword: str,
    max_num: int,
    skip_urls: set[str] | frozenset[str],
    window: tuple[int, int, date],
    max_pages: int,
    urls: list[str],
    captured: dict[str, date],
    collected_keys: set[str],
    settings,
) -> tuple[int, bool]:
    """Collect Flickr photo URLs for one taken-date window up to `max_pages`.
    Mutates `urls`, `captured`, and `collected_keys` in place.
    Returns (pages_attempted, had_fetch_error)."""
    min_ts, max_ts, start_date = window
    encoded = quote(keyword)
    pages_attempted = 0

    for page in range(1, max_pages + 1):
        pages_attempted = page
        url = settings.gallery_flickr_search_url_template.format(
            query=encoded, min_ts=min_ts, max_ts=max_ts, page=page,
        )
        try:
            markdown = _9router_fetch_markdown(url, context="gallery", keyword=keyword)
        except Exception as exc:
            logger.warning("Gallery: Flickr fetch failed for %r page %d (%s)", keyword, page, exc)
            return pages_attempted, True

        page_matches = list(_FLICKR_IMG_RE.finditer(markdown))
        if not page_matches:
            break  # no photos on this page — stop

        for m in page_matches:
            if len(urls) >= max_num:
                break
            server, photo_id, secret = m.group(1), m.group(2), m.group(3)
            big = flickr_large_url(server, photo_id, secret)
            key = _dedup_key(big)
            if key in skip_urls or key in collected_keys:
                continue
            collected_keys.add(key)
            urls.append(big)
            captured[key] = start_date

        if len(urls) >= max_num:
            break

    return pages_attempted, False


def _collect_urls_flickr(
    keyword: str,
    max_num: int,
    skip_urls: set[str] | frozenset[str],
    now: datetime | None = None,
    allow_fallback: bool = True,
) -> tuple[list[str], dict[str, date]]:
    """Collect Flickr photo URLs for *keyword* within yesterday..today WIB,
    falling back through `FLICKR_FALLBACK_WINDOWS` (1 page each) while fewer
    than `FLICKR_MIN_NEW_URLS` new URLs are found (`allow_fallback=False`
    keeps to yesterday..today).

    Returns (urls, captured_dates) — all urls are _b (1024 px) variants.
    captured_dates maps each url's dedup key to the start date of the window
    the photo was found in (the real shot date is unknown; using the older
    bound never makes a photo look newer than it is).
    Returns ([], {}) immediately when gallery_flickr_enabled is False."""
    settings = get_settings()
    if not settings.gallery_flickr_enabled:
        return [], {}

    urls: list[str] = []
    captured: dict[str, date] = {}
    collected_keys: set[str] = set()

    window = flickr_taken_window(now)
    start_date = window[2]
    total_pages, had_error = _collect_flickr_window(
        keyword, max_num, skip_urls, window, settings.gallery_flickr_max_pages,
        urls, captured, collected_keys, settings,
    )

    wanted = min(FLICKR_MIN_NEW_URLS, max_num)
    if allow_fallback and len(urls) < wanted and not had_error:
        for days_start, days_end in FLICKR_FALLBACK_WINDOWS:
            window = flickr_fallback_window(days_start, days_end, now)
            w_pages, had_error = _collect_flickr_window(
                keyword, max_num, skip_urls, window, 1,
                urls, captured, collected_keys, settings,
            )
            total_pages += w_pages
            start_date = window[2]
            if len(urls) >= wanted or had_error:
                break

    logger.info(
        "Gallery: Flickr %r — %d new url(s) from %d page(s) (window start %s)",
        keyword, len(urls), total_pages, start_date,
    )
    return urls, captured

def _fetch_and_store(
    urls: list[str],
    dest_dir: str | Path,
    max_num: int,
    min_size: tuple[int, int],
    skip_urls: set[str] | frozenset[str],
    engine: str,
    subject: str | None = None,
    captured_dates: dict[str, date] | None = None,
    allow_low_quality: bool = False,
    precheck=None,
    fetcher=None,
    vision_gate: bool = True,
) -> list[DownloadedImage]:
    captured_dates = captured_dates or {}
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    min_w, min_h = min_size
    browser_configured = fetcher is None and _getty_browser_configured()

    saved: list[DownloadedImage] = []
    seen_keys: set[str] = set()
    loop_start = time.monotonic()
    last_getty_request_start: float | None = None

    def _budget_exceeded(ts: float) -> bool:
        if ts - loop_start <= _FETCH_LOOP_TIME_BUDGET_SECONDS:
            return False
        logger.warning(
            "Gallery: hit %ds time budget for %r after %d/%d candidates (%d saved) — "
            "stopping early, remaining URLs deferred to the next scheduled run",
            _FETCH_LOOP_TIME_BUDGET_SECONDS, subject, len(seen_keys), len(urls), len(saved),
        )
        return True

    for url in urls:
        if len(saved) >= max_num:
            break
        now = time.monotonic()
        if _budget_exceeded(now):
            break
        # Dedup on the stable key (query stripped), but download via the full
        # signed URL — Getty rejects the bare URL with HTTP 400.
        key = _dedup_key(url)
        if key in skip_urls or key in seen_keys:
            continue
        seen_keys.add(key)

        is_paced_getty = browser_configured and _is_getty_url(url)
        if is_paced_getty:
            if last_getty_request_start is not None:
                gap = _GETTY_CDN_MIN_INTERVAL_SECONDS - (now - last_getty_request_start)
                if gap > 0:
                    if _budget_exceeded(now + gap):
                        break
                    time.sleep(gap)
                    now = time.monotonic()
                    if _budget_exceeded(now):
                        break
            last_getty_request_start = now

        try:
            if fetcher is not None:
                content = fetcher(url)
            else:
                resp = httpx.get(url, headers={"User-Agent": _UA}, timeout=_FETCH_TIMEOUT, follow_redirects=True)
                if is_paced_getty and resp.status_code in (403, 429):
                    logger.warning(
                        "Gallery: Getty CDN returned HTTP %d for %r after %d saved — stopping current Getty batch",
                        resp.status_code, subject, len(saved),
                    )
                    break
                content = resp.content
            img = Image.open(io.BytesIO(content))
            img.load()
        except Exception as exc:
            logger.debug("Gallery: skipping %s (%s)", url, exc)
            continue

        # Min-size filter applies to the ORIGINAL (pre-upscale) resolution
        if not allow_low_quality and (img.width < min_w or img.height < min_h):
            logger.debug("Gallery: skipping %s — %dx%d below min %dx%d", url, img.width, img.height, min_w, min_h)
            continue

        if precheck is not None:
            try:
                if precheck(content):
                    logger.info("Gallery: rejecting %s — precheck failed", url)
                    continue
            except Exception:
                logger.info("Gallery: rejecting %s — precheck errored", url)
                continue
        # Label and gate the original photo before upscaling or saving it.
        # Fail closed so a later run can retry the same URL on a vision error.
        label, usable, labels = None, True, None
        if vision_gate:
            try:
                from app.services.gallery_labeler import gate_and_label_image
                label, usable, labels = gate_and_label_image(
                    content,
                    subject=subject,
                    keyword=subject,
                    allow_low_quality=allow_low_quality,
                )
            except Exception:
                label, usable, labels = None, False, None
        if not usable:
            logger.info("Gallery: rejecting %s — vision quality gate says not usable for design", url)
            continue

        # Upscale small images (e.g. Getty 612px comps). HQ mode (opt-in) uses
        # UltraSharpV2 + GFPGAN for detailed bikes/gear/faces (slow, CPU); else
        # the fast FSRCNN x2 + sharpen.
        final_bytes = content
        _s = get_settings()
        if _s.hq_upscale_enabled:
            from app.services.hq_upscale import enhance_image_bytes
            final_bytes = enhance_image_bytes(content)
        elif _s.gallery_upscale_enabled:
            from app.services.upscaler import upscale_image_bytes
            final_bytes = upscale_image_bytes(content)

        filename = f"{uuid.uuid4().hex}.jpg"
        path = dest / filename
        try:
            final_img = Image.open(io.BytesIO(final_bytes))
            final_img.load()
            final_img.convert("RGB").save(path, format="JPEG", quality=90)
        except Exception as exc:
            logger.warning("Gallery: failed to save %s: %s", url, exc)
            continue

        saved.append(DownloadedImage(
            source_url=key,  # stable key stored for dedup across future runs
            local_path=str(path),
            filename=filename,
            width=final_img.width,
            height=final_img.height,
            engine=engine,
            captured_at=captured_dates.get(key),
            label=label,
            attributes=labels,
            allow_low_quality=allow_low_quality,
        ))

    logger.info("Gallery: stored %d/%d candidate images (engine=%s)", len(saved), len(urls), engine)
    return saved


_MAX_UPLOAD_PIXELS = 40_000_000


def prepare_upload_image(
    file_bytes: bytes,
    min_size: tuple[int, int] = (500, 500),
) -> tuple[Image.Image, str]:
    """Decode and validate an uploaded image, returning an RGB image and pixel hash key."""
    img = Image.open(io.BytesIO(file_bytes))
    width, height = img.size
    if width * height > _MAX_UPLOAD_PIXELS:
        raise ValueError("Image exceeds the 40 megapixel limit")
    img.load()
    img = ImageOps.exif_transpose(img)

    has_alpha = "A" in img.getbands() or "transparency" in img.info
    if has_alpha:
        rgba = img.convert("RGBA")
        rgb = Image.new("RGB", rgba.size, (255, 255, 255))
        rgb.paste(rgba, mask=rgba.getchannel("A"))
    elif img.mode != "RGB":
        rgb = img.convert("RGB")
    else:
        rgb = img

    min_w, min_h = min_size
    if rgb.width < min_w or rgb.height < min_h:
        raise ValueError(
            f"Image is {rgb.width}x{rgb.height}, below the minimum {min_w}x{min_h}. "
            "Open the full-size photo first, then copy it."
        )

    digest = hashlib.sha256()
    digest.update(f"{rgb.width}x{rgb.height}:".encode("ascii"))
    for top in range(0, rgb.height, 256):  # in bands: a full copy of a large photo costs >100 MB
        digest.update(rgb.crop((0, top, rgb.width, min(top + 256, rgb.height))).tobytes())
    return rgb, f"manual:sha256:{digest.hexdigest()}"


def store_prepared_upload(rgb: Image.Image, source_url: str, dest_dir: str | Path) -> DownloadedImage:
    """Save a prepared RGB upload image to disk as JPEG and return its metadata."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.jpg"
    path = dest / filename
    rgb.save(path, format="JPEG", quality=90)

    return DownloadedImage(
        source_url=source_url,
        local_path=str(path),
        filename=filename,
        width=rgb.width,
        height=rgb.height,
        engine="manual",
    )


def validate_and_store_upload(file_bytes: bytes, dest_dir: str | Path, min_size: tuple[int, int] = (500, 500)) -> DownloadedImage:
    """Validate a manually uploaded image (same min-size rule) and store it
    like a downloaded one. source_url uses a pixel+size sha256 marker for dedup."""
    rgb, source_url = prepare_upload_image(file_bytes, min_size=min_size)
    return store_prepared_upload(rgb, source_url, dest_dir)


# ── Mode 5: Pinterest content source ──────────────────────────────────────
#
# Three live probes (a board fetch, a search-results fetch, a profile fetch)
# confirmed: neither a board grid nor a search-results grid ever exposes a
# per-pin permalink or description through _9router_fetch_markdown —
# Pinterest's grid is JS-routed, so jina-reader's markdown has no anchor
# around each thumbnail, just `![Image N: Pin](https://i.pinimg.com/...)`
# with placeholder alt text. A profile URL is different: it lists that
# user's boards as real anchor-wrapped links with real titles/pin-counts,
# e.g. `[![img] ![img] ## Ferrari - Mistrzowskie zespoły F1 , 550 Pins ,
# 7y](https://.../adamgawliczek3/ferrari-mistrzowskie-zespoly-f1/)`. A single
# pin permalink page's own markdown was never reached by crawling (nothing
# links to one) — its description shape below is a best-effort heuristic,
# unconfirmed against a live fetch; if it never captures anything in
# practice, callers already treat a missing description the same as an
# absent one (fall through to vision-identify).

_PIN_IMG_RE = re.compile(r"!\[[^\]]*\]\((https://i\.pinimg\.com/[^)\s]+)\)")
_PIN_AVATAR_SIZE_SEG_RE = re.compile(r"^\d+x\d+(?:_RS)?$")
_PROFILE_BOARD_RE = re.compile(r"##[^\]]*\bPins\b[^\]]*\]\((https://[^)\s]+pinterest\.com/[^)\s]+)\)")
_PIN_URL_RE = re.compile(r"pinterest\.com/pin/\d+/?")
_PROFILE_URL_RE = re.compile(r"pinterest\.com/[^/]+/?$")

_PINTEREST_CACHE_VERSION = "v1"
_PINTEREST_CACHE_PREFIX = "pinterest:parsed"
_PINTEREST_MAX_CACHED_CANDIDATES = 100
_PINTEREST_CURATED_POSITIVE_TTL_SECONDS = 24 * 60 * 60
_PINTEREST_SEARCH_POSITIVE_TTL_SECONDS = 6 * 60 * 60
_PINTEREST_EMPTY_TTL_SECONDS = 15 * 60
_PINTEREST_CACHE_MISS = object()

_PINTEREST_BOT_CHALLENGE_MARKERS = (
    "performing security verification",
    "title: just a moment",
    "just a moment...",
    "checking your browser",
    "verify you are human",
    "verify you're human",
    "verify you're not a robot",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "captcha-delivery.com",
    "access denied",
)


@dataclass
class PinCandidate:
    image_url: str
    description: str | None = None


def _pinterest_cache_key(kind: str, url: str) -> str:
    digest = hashlib.sha256(f"{_PINTEREST_CACHE_VERSION}:{kind}:{url}".encode("utf-8")).hexdigest()
    return f"{_PINTEREST_CACHE_PREFIX}:{_PINTEREST_CACHE_VERSION}:{kind}:{digest}"


def _looks_like_pinterest_bot_challenge(text: str) -> bool:
    if _is_bot_check_page(text):
        return True
    if not isinstance(text, str) or not text.strip() or len(text) >= 5000:
        return False
    lower = text.lower()
    return any(marker in lower for marker in _PINTEREST_BOT_CHALLENGE_MARKERS)


def _pinterest_cache_get(kind: str, url: str):
    """Return parsed JSON cache dict or _PINTEREST_CACHE_MISS on miss/Redis/JSON failure."""
    r = _redis()
    if r is None:
        return _PINTEREST_CACHE_MISS
    try:
        raw = r.get(_pinterest_cache_key(kind, url))
    except Exception as exc:
        logger.debug("Pinterest: Redis cache read failed (%s): %s", kind, exc)
        return _PINTEREST_CACHE_MISS
    if raw is None:
        return _PINTEREST_CACHE_MISS
    try:
        data = json.loads(raw)
    except Exception as exc:
        logger.debug("Pinterest: corrupt cache JSON (%s): %s", kind, exc)
        return _PINTEREST_CACHE_MISS
    return data if isinstance(data, dict) else _PINTEREST_CACHE_MISS


def _pinterest_cache_set(kind: str, url: str, payload: dict, ttl_seconds: int) -> None:
    r = _redis()
    if r is None:
        return
    try:
        r.set(_pinterest_cache_key(kind, url), json.dumps(payload), ex=ttl_seconds)
    except Exception as exc:
        logger.debug("Pinterest: Redis cache write failed (%s): %s", kind, exc)


def _decode_cached_boards(data: object) -> list[str] | None:
    if not isinstance(data, dict):
        return None
    boards = data.get("boards")
    if not isinstance(boards, list) or not all(isinstance(b, str) and b for b in boards):
        return None
    return list(boards)


def _decode_cached_pins(data: object) -> list[PinCandidate] | None:
    if not isinstance(data, dict):
        return None
    pins = data.get("pins")
    if not isinstance(pins, list):
        return None
    out: list[PinCandidate] = []
    for item in pins:
        if not isinstance(item, dict):
            return None
        image_url = item.get("image_url")
        description = item.get("description")
        if not isinstance(image_url, str) or not image_url:
            return None
        if description is not None and not isinstance(description, str):
            return None
        out.append(PinCandidate(image_url=image_url, description=description))
    return out


def _decode_cached_pin(data: object) -> tuple[bool, PinCandidate | None]:
    if not isinstance(data, dict) or "pin" not in data:
        return False, None
    pin = data["pin"]
    if pin is None:
        return True, None
    if not isinstance(pin, dict):
        return False, None
    image_url = pin.get("image_url")
    description = pin.get("description")
    if not isinstance(image_url, str) or not image_url:
        return False, None
    if description is not None and not isinstance(description, str):
        return False, None
    return True, PinCandidate(image_url=image_url, description=description)


def _upgrade_pin_image_url(url: str) -> str:
    """Pinterest's CDN serves the same image at multiple sizes under
    different path segments (e.g. `236x`, `736x`, `originals`) — swap the
    thumbnail segment for the largest available so downstream min-size
    filtering isn't fighting a deliberately small preview."""
    return re.sub(r"/\d+x(?:_[A-Z0-9]+)?/", "/originals/", url, count=1)


def classify_pinterest_url(url: str) -> str:
    """"pin" | "profile" | "board", by URL shape alone (no fetch needed) —
    a pin permalink (`/pin/<id>/`), a bare profile (`/<username>/`, no
    further path segment), or anything else (a board, `/<username>/<slug>/`)."""
    if _PIN_URL_RE.search(url):
        return "pin"
    if _PROFILE_URL_RE.search(url):
        return "profile"
    return "board"


def fetch_profile_boards(url: str) -> list[str]:
    """Fetch a Pinterest profile page and return every board URL it lists."""
    cached = _pinterest_cache_get("profile", url)
    if cached is not _PINTEREST_CACHE_MISS:
        boards = _decode_cached_boards(cached)
        if boards is not None:
            return boards

    markdown = _9router_fetch_markdown(url, context="pinterest_profile")
    if not markdown or not markdown.strip():
        return []
    boards = list(dict.fromkeys(m.group(1) for m in _PROFILE_BOARD_RE.finditer(markdown)))
    if not boards and _looks_like_pinterest_bot_challenge(markdown):
        return []
    ttl = _PINTEREST_CURATED_POSITIVE_TTL_SECONDS if boards else _PINTEREST_EMPTY_TTL_SECONDS
    _pinterest_cache_set("profile", url, {"boards": boards}, ttl)
    return boards


def _is_pinterest_avatar_url(url: str) -> bool:
    """Return True for square Pinterest avatar/profile-icon thumbnails (e.g. 75x75_RS)."""
    path = urlparse(url).path
    return any(_PIN_AVATAR_SIZE_SEG_RE.match(seg) for seg in path.split("/") if seg)


def _parse_pinterest_grid_pins(markdown: str) -> list[PinCandidate]:
    seen: set[str] = set()
    all_pins: list[PinCandidate] = []
    for m in _PIN_IMG_RE.finditer(markdown):
        raw_url = m.group(1)
        if _is_pinterest_avatar_url(raw_url):
            continue
        img_url = _upgrade_pin_image_url(raw_url)
        key = _dedup_key(img_url)
        if key in seen:
            continue
        seen.add(key)
        all_pins.append(PinCandidate(image_url=img_url))
        if len(all_pins) >= _PINTEREST_MAX_CACHED_CANDIDATES:
            break
    return all_pins


def _fetch_pinterest_grid_compact(url: str) -> str:
    return _9router_fetch(
        url,
        context="pinterest_board",
        response_format=PINTEREST_GRID_FORMAT,
        provider="jina-reader",
    )


def _fetch_pinterest_grid_pins(
    url: str,
    limit: int,
    *,
    kind: str,
    positive_ttl: int,
) -> list[PinCandidate]:
    """Fetch and cache up to 100 unique parsed pins for a board or search grid."""
    if limit <= 0:
        return []

    cached = _pinterest_cache_get(kind, url)
    if cached is not _PINTEREST_CACHE_MISS:
        pins = _decode_cached_pins(cached)
        if pins is not None:
            return pins[:limit]

    all_pins: list[PinCandidate] = []
    use_plain_fallback = False

    if get_settings().gallery_fetch_provider == "jina-reader":
        try:
            compact_md = _fetch_pinterest_grid_compact(url)
        except WebFetchUnavailable as exc:
            if "web_fetch_unsupported_format" not in str(exc):
                raise
            use_plain_fallback = True
        except httpx.HTTPStatusError as exc:
            if getattr(exc.response, "status_code", None) not in (400, 422):
                raise
            use_plain_fallback = True
        else:
            all_pins = _parse_pinterest_grid_pins(compact_md)
            if not all_pins:
                use_plain_fallback = True
    else:
        use_plain_fallback = True

    if use_plain_fallback:
        markdown = _9router_fetch_markdown(url, context="pinterest_board")
        if not markdown or not markdown.strip():
            return []
        all_pins = _parse_pinterest_grid_pins(markdown)
        if not all_pins and _looks_like_pinterest_bot_challenge(markdown):
            return []

    ttl = positive_ttl if all_pins else _PINTEREST_EMPTY_TTL_SECONDS
    _pinterest_cache_set(
        kind,
        url,
        {"pins": [{"image_url": p.image_url, "description": p.description} for p in all_pins]},
        ttl,
    )
    return all_pins[:limit]


def fetch_board_pins(url: str, limit: int = 10) -> list[PinCandidate]:
    """Fetch a Pinterest board page and return its pin thumbnails. Grid pages
    never carry real per-pin descriptions (confirmed live) — every candidate
    comes back with description=None."""
    return _fetch_pinterest_grid_pins(
        url,
        limit,
        kind="board",
        positive_ttl=_PINTEREST_CURATED_POSITIVE_TTL_SECONDS,
    )


def search_pinterest_candidates(search_url: str, limit: int = 10) -> list[PinCandidate]:
    """AI-keyword path: same grid shape as a board, with a shorter search cache TTL."""
    return _fetch_pinterest_grid_pins(
        search_url,
        limit,
        kind="search",
        positive_ttl=_PINTEREST_SEARCH_POSITIVE_TTL_SECONDS,
    )


def fetch_pin(url: str) -> PinCandidate | None:
    """Fetch a single Pinterest pin permalink page. Returns its main photo,
    plus a description IF the page markdown carries a plausible plain-text
    caption line (not a nav/boilerplate string, not a link/image/heading) —
    best-effort, see module note above. None if no image was found at all."""
    cached = _pinterest_cache_get("pin", url)
    if cached is not _PINTEREST_CACHE_MISS:
        valid, pin = _decode_cached_pin(cached)
        if valid:
            return pin

    markdown = _9router_fetch_markdown(url, context="pinterest_pin")
    if not markdown or not markdown.strip():
        return None
    m = _PIN_IMG_RE.search(markdown)
    if not m:
        if not _looks_like_pinterest_bot_challenge(markdown):
            _pinterest_cache_set("pin", url, {"pin": None}, _PINTEREST_EMPTY_TTL_SECONDS)
        return None
    image_url = _upgrade_pin_image_url(m.group(1))

    description = None
    _BOILERPLATE = {"log in", "sign up", "explore", "search"}
    for line in markdown.splitlines():
        text = line.strip()
        if not (15 <= len(text) <= 300):
            continue
        if text.startswith(("#", "[", "!", "http")) or "](" in text:
            continue
        if text.lower() in _BOILERPLATE:
            continue
        description = text
        break

    pin = PinCandidate(image_url=image_url, description=description)
    _pinterest_cache_set(
        "pin",
        url,
        {"pin": {"image_url": pin.image_url, "description": pin.description}},
        _PINTEREST_CURATED_POSITIVE_TTL_SECONDS,
    )
    return pin
