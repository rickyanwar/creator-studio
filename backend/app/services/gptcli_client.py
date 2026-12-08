"""gpt serve client (owner plan 2026-10-17): ChatGPT web (Plus account) driven by gpt-cli on the VPS,
exposed as an OpenAI-Images-shaped API. Primary AI image engine; Codex via 9Router is the fallback."""

import base64
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import io
import logging
import math
import time
from zoneinfo import ZoneInfo

import httpx
from PIL import Image
import redis

from app.config import get_settings
from app.models.settings import Settings
from app.services.encryption import decrypt

logger = logging.getLogger(__name__)

WIB = ZoneInfo("Asia/Jakarta")
UNAVAILABLE_KEY = "gptcli:unavailable_until"      # epoch seconds (float, as string)
UNAVAILABLE_REASON_KEY = "gptcli:unavailable_reason"
TEMPORARY_TYPES = frozenset({
    "sleeping",
    "quota",
    "soft_cap",
    "logged_out",
    "unavailable",
    "cloudflare_challenge",
    "unreachable",
})
DEFAULT_UNAVAILABLE_S = {
    "quota": 10800,
    "soft_cap": 3600,
    "logged_out": 1800,
    "cloudflare_challenge": 1800,
    "unavailable": 300,
    "unreachable": 300,
}
# Reasons that only limit image generation; text (/v1/text) still works (owner 2026-11-05).
IMAGE_ONLY_TYPES = frozenset({"soft_cap", "quota"})
HTTP_MARGIN_S = 120
MAX_WAIT_S = 1800  # gpt serve runs one job at a time; the wait includes the queue
TEXT_MAX_WAIT_S = 900  # 15 minutes total wait cap for text jobs
POST_WAIT_S = 90
FOLLOW_POLL_S = 15
RUN_LIMIT_S = 600
UNAVAILABLE_STREAK_KEY = "gptcli:unavailable_streak"
UNAVAILABLE_STREAK_THRESHOLD = 3
UNAVAILABLE_STREAK_EXPIRE_S = 900
# Owner 2026-11-02: ChatGPT text answers always use the High thinking effort.
TEXT_THINKING = "high"
_RELEASE_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


@dataclass(frozen=True)
class GptcliConfig:
    enabled: bool
    base_url: str
    token: str
    fanpage_ids: tuple[int, ...]
    thread: str
    size: str
    day_start: str   # "HH:MM" WIB
    # Group lanes of the allow-listed brands: a lane uses ChatGPT when its brand does.
    lane_fanpage_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class GptcliTextEndpoint:
    base_url: str
    token: str
    profile: str = "kedua"


def get_news_copy_endpoint(db) -> GptcliTextEndpoint | None:
    row = db.query(Settings).first()
    if not row or not row.news_copy_chatgpt_enabled or not row.news_copy_chatgpt_token_encrypted:
        return None
    base_url = (row.news_copy_chatgpt_base_url or "").rstrip("/")
    profile = row.news_copy_chatgpt_profile
    if not base_url or not profile or profile in {"utama", "default"} or base_url == (row.gptcli_base_url or "").rstrip("/"):
        return None
    try:
        token = decrypt(row.news_copy_chatgpt_token_encrypted)
    except Exception:
        logger.warning("Could not decrypt the secondary ChatGPT token for news copy")
        return None
    return GptcliTextEndpoint(base_url, token, profile) if token else None


class GptcliError(Exception):
    def __init__(
        self,
        type_: str,
        message: str,
        *,
        status: int | None = None,
        retry_after_s: int | None = None,
        extra: dict | None = None,
    ):
        super().__init__(message)
        self.type = type_
        self.message = message
        self.status = status
        self.retry_after_s = retry_after_s
        self.extra = dict(extra or {})


@dataclass(frozen=True)
class GptcliResult:
    png: bytes
    meta: dict      # the response's "gptcli" block as-is


@dataclass(frozen=True)
class GptcliTextResponse:
    text: str
    account: str
    seconds: float
    status_code: int = 200

    def json(self) -> dict:
        return {
            "text": self.text,
            "account": self.account,
            "seconds": self.seconds,
        }


def _redis():
    settings = get_settings()
    return redis.from_url(settings.redis_url, decode_responses=True)


def _sanitize(msg: str, token: str) -> str:
    if token and token in msg:
        return msg.replace(token, "***")
    return msg


def get_gptcli_config(db) -> GptcliConfig:
    row = db.query(Settings).first() if db is not None else None
    if row is None:
        return GptcliConfig(
            enabled=False,
            base_url="http://172.17.0.1:8099",
            token="",
            fanpage_ids=(),
            thread="studio",
            size="1080x1350",
            day_start="05:30",
        )

    enabled = getattr(row, "gptcli_enabled", False) is True

    raw_base_url = getattr(row, "gptcli_base_url", "http://172.17.0.1:8099")
    base_url = str(raw_base_url or "http://172.17.0.1:8099").rstrip("/")

    token_enc = getattr(row, "gptcli_token_encrypted", None)
    token = ""
    if token_enc:
        try:
            token = decrypt(token_enc)
        except Exception as e:
            logger.warning("Failed to decrypt gptcli_token_encrypted: %s", type(e).__name__)
            token = ""

    raw_fanpage_ids = getattr(row, "gptcli_fanpage_ids", [])
    if isinstance(raw_fanpage_ids, (list, tuple, set)):
        fanpage_ids = tuple(
            x for x in raw_fanpage_ids
            if isinstance(x, int) and not isinstance(x, bool)
        )
    else:
        fanpage_ids = ()

    lane_fanpage_ids = _lane_ids_of_brands(db, fanpage_ids)

    thread = str(getattr(row, "gptcli_thread", "studio") or "studio")
    size = str(getattr(row, "gptcli_size", "1080x1350") or "1080x1350")
    day_start = str(getattr(row, "ai_day_start", "05:30") or "05:30")

    return GptcliConfig(
        enabled=enabled,
        base_url=base_url,
        token=token,
        fanpage_ids=fanpage_ids,
        thread=thread,
        size=size,
        day_start=day_start,
        lane_fanpage_ids=lane_fanpage_ids,
    )


def _lane_ids_of_brands(db, brand_ids: tuple[int, ...]) -> tuple[int, ...]:
    """Group lane fanpage ids of ``brand_ids`` (empty when there are no lanes)."""
    if not brand_ids:
        return ()
    try:
        from app.models.fb_group_share import FbShareLane
        from app.services.fb_share.lanes import _lane_table_exists

        if not _lane_table_exists(db.connection()):
            return ()
        rows = db.query(FbShareLane.lane_fanpage_id).filter(FbShareLane.brand_fanpage_id.in_(brand_ids)).all()
        return tuple(sorted(lane_id for (lane_id,) in rows))
    except Exception as e:
        logger.warning("gptcli: group lane lookup failed: %s", type(e).__name__)
        return ()


def gptcli_applies(cfg: GptcliConfig, fanpage_id: int | None) -> bool:
    return bool(
        cfg.enabled
        and cfg.token
        and cfg.base_url
        and (not cfg.fanpage_ids or (fanpage_id is not None and (
            fanpage_id in cfg.fanpage_ids or fanpage_id in cfg.lane_fanpage_ids)))
    )


def request_id_for(prompt: str, images: list[str]) -> str:
    payload = (prompt + "\n" + "\n".join(images)).encode("utf-8")
    return "cs-" + hashlib.sha256(payload).hexdigest()[:24]


def job_timeout_s(n_images: int) -> int:
    if n_images <= 0:
        return 120
    if n_images in (1, 2):
        return 300
    return 600


def job_status(cfg: GptcliConfig | GptcliTextEndpoint, request_id: str) -> dict | None:
    url = f"{cfg.base_url.rstrip('/')}/v1/jobs/{request_id}"
    headers = {
        "Authorization": f"Bearer {cfg.token}",
    }
    try:
        resp = httpx.get(url, headers=headers, timeout=10.0)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
        return None
    except Exception as e:
        logger.debug("job_status error for %s: %s", request_id, e)
        return None


def serve_health(cfg: GptcliConfig) -> dict | None:
    url = f"{cfg.base_url.rstrip('/')}/health"
    headers = {"Authorization": f"Bearer {cfg.token}"} if cfg and cfg.token else {}
    try:
        resp = httpx.get(url, headers=headers, timeout=10.0)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
        return None
    except Exception as e:
        logger.debug("serve_health error: %s", e)
        return None


def gptcli_unavailable_until(now: datetime | None = None) -> datetime | None:
    try:
        r = _redis()
        val = r.get(UNAVAILABLE_KEY)
        if val is None:
            return None
        until_ts = float(val)
        ref_now = now or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        if until_ts > ref_now.timestamp():
            return datetime.fromtimestamp(until_ts, tz=timezone.utc)
        return None
    except Exception as e:
        logger.warning("Redis error in gptcli_unavailable_until: %s", e)
        return None


def gptcli_text_unavailable_until(now: datetime | None = None) -> datetime | None:
    """Like gptcli_unavailable_until, but an image-only cap (soft_cap, quota) does not block text calls."""
    until = gptcli_unavailable_until(now)
    if until is None:
        return None
    try:
        r = _redis()
        reason = r.get(UNAVAILABLE_REASON_KEY)
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8")
        if reason is not None and reason.strip() in IMAGE_ONLY_TYPES:
            return None
    except Exception as e:
        logger.warning("Redis error in gptcli_text_unavailable_until: %s", e)
    return until


def mark_gptcli_unavailable(
    type_: str,
    retry_after_s: int | None,
    *,
    now: datetime,
    day_start: str,
) -> datetime:
    ref_now = now
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    ref_now_utc = ref_now.astimezone(timezone.utc)

    if retry_after_s is not None and retry_after_s > 0:
        seconds = float(retry_after_s)
        until_dt = ref_now_utc + timedelta(seconds=seconds)
    elif type_ == "sleeping":
        try:
            parts = day_start.strip().split(":")
            hh, mm = int(parts[0]), int(parts[1])
            now_wib = ref_now.astimezone(WIB)
            target_wib = now_wib.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target_wib <= now_wib:
                target_wib += timedelta(days=1)
            until_dt = target_wib.astimezone(timezone.utc)
            seconds = max(0.0, (until_dt - ref_now_utc).total_seconds())
        except Exception as e:
            logger.warning("Failed parsing day_start %r: %s", day_start, e)
            seconds = 300.0
            until_dt = ref_now_utc + timedelta(seconds=seconds)
    else:
        seconds = float(DEFAULT_UNAVAILABLE_S.get(type_, 300))
        until_dt = ref_now_utc + timedelta(seconds=seconds)

    until_ts = until_dt.timestamp()
    ex_seconds = int(math.ceil(seconds)) + 60
    try:
        r = _redis()
        r.set(UNAVAILABLE_KEY, str(until_ts), ex=ex_seconds)
        r.set(UNAVAILABLE_REASON_KEY, type_, ex=ex_seconds)
    except Exception as e:
        logger.warning("Redis error in mark_gptcli_unavailable: %s", e)

    return until_dt


def generate_image(
    cfg: GptcliConfig,
    prompt: str,
    images: list[str],
    *,
    request_id: str,
    max_wait_s: float | None = None,
) -> GptcliResult:
    url = f"{cfg.base_url.rstrip('/')}/v1/images/generations"
    payload = {
        "prompt": prompt,
        "images": images,
        "size": cfg.size,
        "thread": cfg.thread,
    }
    headers = {
        "Authorization": f"Bearer {cfg.token}",
        "Content-Type": "application/json",
        "X-Request-Id": request_id,
    }
    effective_max_wait = max_wait_s if max_wait_s is not None else MAX_WAIT_S
    gc1_total = max(job_timeout_s(len(images)) + HTTP_MARGIN_S, effective_max_wait)
    gc1_timeout = httpx.Timeout(gc1_total, connect=10.0)
    initial_timeout = httpx.Timeout(POST_WAIT_S, connect=10.0)

    def _fail(
        type_: str,
        message: str,
        *,
        status: int | None = None,
        retry_after_s: int | None = None,
        extra: dict | None = None,
    ):
        should_mark = False
        if type_ == "unavailable":
            try:
                r = _redis()
                streak = r.incr(UNAVAILABLE_STREAK_KEY)
                r.expire(UNAVAILABLE_STREAK_KEY, UNAVAILABLE_STREAK_EXPIRE_S)
                if streak >= UNAVAILABLE_STREAK_THRESHOLD:
                    should_mark = True
            except Exception as e:
                logger.warning("Redis error tracking %s: %s", UNAVAILABLE_STREAK_KEY, e)
        elif type_ in TEMPORARY_TYPES:
            should_mark = True

        if should_mark:
            mark_gptcli_unavailable(
                type_,
                retry_after_s,
                now=datetime.now(timezone.utc),
                day_start=cfg.day_start,
            )
        clean_msg = _sanitize(message, cfg.token)
        clean_extra = {}
        if extra:
            for k, v in extra.items():
                if isinstance(v, str):
                    clean_extra[k] = _sanitize(v, cfg.token)
                else:
                    clean_extra[k] = v
        raise GptcliError(
            type_,
            clean_msg,
            status=status,
            retry_after_s=retry_after_s,
            extra=clean_extra,
        )

    def _handle_response(resp: httpx.Response) -> GptcliResult:
        if resp.status_code == 200:
            try:
                body = resp.json()
                data = body.get("data")
                if not isinstance(data, list) or not data:
                    raise ValueError("Response missing data list")
                b64 = data[0].get("b64_json")
                if not b64 or not isinstance(b64, str):
                    raise ValueError("Response missing b64_json")
                png = base64.b64decode(b64)
                im = Image.open(io.BytesIO(png))
                im.verify()
            except Exception as e:
                _fail("bad_response", f"Invalid image response: {e}", status=200)

            try:
                r = _redis()
                r.delete(UNAVAILABLE_STREAK_KEY)
            except Exception as e:
                logger.warning("Redis error deleting %s: %s", UNAVAILABLE_STREAK_KEY, e)

            meta = dict(body.get("gptcli") or {})
            return GptcliResult(png=png, meta=meta)

        # non-200
        try:
            body = resp.json()
            error_obj = body.get("error") if isinstance(body, dict) else {}
            error = error_obj if isinstance(error_obj, dict) else {}
        except Exception:
            error = {}

        type_ = error.get("type") or f"http_{resp.status_code}"
        message = error.get("message") or resp.text[:500]

        retry_after_s = None
        if "Retry-After" in resp.headers:
            try:
                retry_after_s = int(resp.headers["Retry-After"])
            except (ValueError, TypeError):
                retry_after_s = None

        extra = {k: v for k, v in error.items() if k not in ("type", "message")}
        _fail(
            type_,
            message,
            status=resp.status_code,
            retry_after_s=retry_after_s,
            extra=extra,
        )

    def _repost_and_return() -> GptcliResult:
        try:
            re_resp = httpx.post(url, json=payload, headers=headers, timeout=gc1_timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as ce:
            _fail("unreachable", f"Connect error: {ce}")
        except httpx.TimeoutException as te:
            _fail("timeout", f"Timeout: {te}")
        except httpx.HTTPError as he:
            _fail("transport", f"Transport error: {he}")
        return _handle_response(re_resp)

    t_start = time.monotonic()
    try:
        resp = httpx.post(url, json=payload, headers=headers, timeout=initial_timeout)
        return _handle_response(resp)
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        _fail("unreachable", f"Connect error: {e}")
    except httpx.ReadTimeout:
        pass
    except httpx.TimeoutException as e:
        _fail("timeout", f"Timeout: {e}")
    except httpx.HTTPError as e:
        _fail("transport", f"Transport error: {e}")

    # Follow loop on ReadTimeout
    first_poll = True
    none_streak = 0
    unknown_streak = 0
    last_log_s: float | None = None

    while True:
        now = time.monotonic()
        if now - t_start > effective_max_wait:
            _fail("timeout", f"waited {int(effective_max_wait)} s")

        st = job_status(cfg, request_id)
        if st is None:
            if first_poll:
                return _repost_and_return()
            none_streak += 1
            if none_streak >= 4:
                _fail("timeout", "gpt serve lost the job")
            time.sleep(FOLLOW_POLL_S)
            continue

        first_poll = False
        none_streak = 0
        state = st.get("state")

        if state == "unknown":
            unknown_streak += 1
            if unknown_streak >= 2:
                _fail("timeout", "gpt serve lost the job")
            time.sleep(FOLLOW_POLL_S)
            continue
        else:
            unknown_streak = 0

        if state in ("done", "failed"):
            return _repost_and_return()

        if state in ("queued", "running"):
            running_s = st.get("running_s")
            if running_s is not None:
                try:
                    if float(running_s) > RUN_LIMIT_S:
                        _fail("timeout", f"job ran longer than {RUN_LIMIT_S} s")
                except (ValueError, TypeError):
                    pass

            now = time.monotonic()
            if last_log_s is None or (now - last_log_s) >= 60.0:
                queue_pos = st.get("queue_position")
                logger.info(
                    "gptcli: job %s %s (queue_position=%s, running_s=%s)",
                    request_id,
                    state,
                    queue_pos,
                    running_s,
                )
                last_log_s = now

            time.sleep(FOLLOW_POLL_S)
            continue

        unknown_streak += 1
        if unknown_streak >= 2:
            _fail("timeout", "gpt serve lost the job")
        time.sleep(FOLLOW_POLL_S)


TEXT_SLOT_WAIT_S = 150
TEXT_SLOT_POLL_S = 5.0
NEWS_SLEEP_DEFAULT_S = 900
NEWS_SLEEP_MIN_S = 300
NEWS_SLEEP_MAX_S = 10800


@contextmanager
def _text_inflight_guard(profile: str, request_id: str, ttl_s: int):
    """Hold a per-profile Redis lock so at most one news-copy text job runs at a time."""
    from app.services.prompt_polish import PolishUnavailable

    key = f"gptcli:text_inflight:{profile}"
    r = None
    acquired = False
    try:
        r = _redis()
        acquired = bool(r.set(key, request_id, nx=True, ex=ttl_s))
    except Exception as e:
        logger.debug("gptcli: text inflight guard skipped (%s)", type(e).__name__)
        r = None
        acquired = True

    if not acquired:
        raise PolishUnavailable("chatgpt_inflight", "another ChatGPT text job is in flight on this profile")

    keep_inflight = False
    try:
        yield
    except PolishUnavailable as exc:
        keep_inflight = exc.kind == "chatgpt_unreachable"
        raise
    finally:
        if r is not None and not keep_inflight:
            try:
                r.eval(_RELEASE_LUA, 1, key, request_id)
            except Exception as e:
                logger.debug("gptcli: text inflight release skipped (%s)", type(e).__name__)


def wait_for_text_slot(
    profile: str,
    max_wait_s: float = TEXT_SLOT_WAIT_S,
    *,
    poll_s: float = TEXT_SLOT_POLL_S,
    sleep=time.sleep,
    monotonic=time.monotonic,
) -> bool:
    """Poll Redis until the profile's text_inflight key clears or max_wait_s elapses. Fails open on Redis errors."""
    key = f"gptcli:text_inflight:{profile}"
    deadline = monotonic() + max(0.0, float(max_wait_s))
    try:
        r = _redis()
        while True:
            if not r.exists(key):
                return True
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            sleep(min(poll_s, remaining))
    except Exception as e:
        logger.debug("gptcli: wait_for_text_slot skipped (%s)", type(e).__name__)
        return True


def news_sleep_until(profile: str) -> float | None:
    """Return the cached sleeping-until epoch timestamp for a news-copy profile if still in the future."""
    try:
        val = _redis().get(f"gptcli:news_sleeping_until:{profile}")
        if val is None:
            return None
        until_ts = float(val)
        return until_ts if until_ts > time.time() else None
    except Exception as e:
        logger.debug("gptcli: news_sleep_until skipped (%s)", type(e).__name__)
        return None


def mark_news_sleeping(profile: str, retry_after_s: int | None) -> None:
    """Cache a profile's sleeping state in Redis so subsequent news-copy calls skip ChatGPT immediately."""
    if isinstance(retry_after_s, int) and not isinstance(retry_after_s, bool) and retry_after_s > 0:
        seconds = max(NEWS_SLEEP_MIN_S, min(NEWS_SLEEP_MAX_S, retry_after_s))
    else:
        seconds = NEWS_SLEEP_DEFAULT_S
    try:
        _redis().set(
            f"gptcli:news_sleeping_until:{profile}",
            str(time.time() + seconds),
            ex=int(seconds),
        )
    except Exception as e:
        logger.debug("gptcli: mark_news_sleeping skipped (%s)", type(e).__name__)


def generate_text(
    cfg: GptcliConfig | GptcliTextEndpoint,
    prompt: str,
    *,
    request_id: str | None = None,
    http_post=None,
    max_wait_s: float | None = None,
    news_thread: str | None = None,
) -> GptcliTextResponse:
    from app.services.prompt_polish import PolishUnavailable

    if not cfg or not cfg.token or not cfg.base_url:
        raise PolishUnavailable("chatgpt_disabled", "ChatGPT is not configured")
    if news_thread is not None and (not isinstance(cfg, GptcliTextEndpoint) or cfg.profile in {"utama", "default"}):
        raise PolishUnavailable("chatgpt_disabled", "A designated secondary ChatGPT profile is required")

    if not request_id:
        if news_thread is not None:
            request_id = "news-copy-" + hashlib.sha256(f"{cfg.profile}\n{news_thread}\n{prompt}".encode()).hexdigest()[:24]
        else:
            request_id = "polish-" + hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:16]

    path = "news-copy" if news_thread is not None else "text"
    url = f"{cfg.base_url.rstrip('/')}/v1/{path}"
    payload = {
        "prompt": prompt,
        "thread": "polish" if news_thread is None else news_thread,
        "thinking": TEXT_THINKING,
    }
    if news_thread is not None:
        payload["profile"] = cfg.profile
    headers = {
        "Authorization": f"Bearer {cfg.token}",
        "Content-Type": "application/json",
        "X-Request-Id": request_id,
    }

    effective_max_wait = max_wait_s if max_wait_s is not None else TEXT_MAX_WAIT_S
    gc1_total = max(RUN_LIMIT_S + HTTP_MARGIN_S, effective_max_wait)
    gc1_timeout = httpx.Timeout(gc1_total, connect=10.0)
    initial_timeout = httpx.Timeout(POST_WAIT_S, connect=10.0)

    post_fn = http_post or httpx.post

    def _fail_text(
        kind: str,
        message: str,
        *,
        retry_after_s: int | None = None,
    ):
        clean_msg = _sanitize(message, cfg.token)
        raise PolishUnavailable(kind, clean_msg, retry_after_s=retry_after_s)

    def _handle_response(resp: httpx.Response) -> GptcliTextResponse:
        if resp.status_code == 200:
            try:
                body = resp.json()
            except Exception as e:
                _fail_text("chatgpt_failed", f"Invalid json response: {e}")

            if not isinstance(body, dict):
                _fail_text("chatgpt_failed", "Response body is not a dict")

            answer = str(body.get("text") or "")
            meta = body.get("gptcli") if isinstance(body.get("gptcli"), dict) else {}
            profile = meta.get("profile", "")
            if news_thread is not None and (profile != cfg.profile or meta.get("thread") != news_thread):
                _fail_text("chatgpt_failed", "The secondary ChatGPT service returned an unexpected profile or niche")
            duration_s = float(meta.get("duration_s") or 0.0)
            account = f"chatgpt:{profile}"
            return GptcliTextResponse(text=answer, account=account, seconds=duration_s)

        # non-200
        try:
            body = resp.json()
            error_obj = body.get("error") if isinstance(body, dict) else {}
            error = error_obj if isinstance(error_obj, dict) else {}
        except Exception:
            error = {}

        type_ = str(error.get("type") or "").strip()
        message = str(error.get("message") or "").strip() or (getattr(resp, "text", "")[:500] if hasattr(resp, "text") else "")

        retry_after_s = None
        headers_obj = getattr(resp, "headers", {}) or {}
        if "Retry-After" in headers_obj:
            try:
                retry_after_s = int(headers_obj["Retry-After"])
            except (ValueError, TypeError):
                retry_after_s = None
        if retry_after_s is None:
            ra = error.get("retry_after") or error.get("retry_after_s")
            if ra is not None:
                try:
                    retry_after_s = int(ra)
                except (ValueError, TypeError):
                    retry_after_s = None

        sc = resp.status_code
        if sc == 401 or type_ == "unauthorized":
            kind = "chatgpt_unauthorized"
        elif sc == 404 or type_ == "disabled":
            kind = "chatgpt_disabled"
        elif sc == 429 or type_ in ("queue_full", "quota", "text_cap_reached"):
            kind = "chatgpt_busy"
        elif sc == 503 or type_ == "sleeping":
            kind = "chatgpt_sleeping"
        elif sc == 502 and (type_ == "refused" or "refused" in message.lower()):
            kind = "chatgpt_refused"
        else:
            kind = "chatgpt_failed"

        _fail_text(kind, message or type_ or f"HTTP {sc}", retry_after_s=retry_after_s)

    def _repost_and_return() -> GptcliTextResponse:
        try:
            re_resp = post_fn(url, json=payload, headers=headers, timeout=gc1_timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as ce:
            _fail_text("chatgpt_unreachable", f"Connect error: {ce}")
        except httpx.TimeoutException as te:
            _fail_text("chatgpt_unreachable", f"Timeout: {te}")
        except httpx.HTTPError as he:
            _fail_text("chatgpt_unreachable", f"Transport error: {he}")
        except OSError as oe:
            _fail_text("chatgpt_unreachable", f"Socket error: {oe}")
        except Exception as e:
            _fail_text("chatgpt_failed", f"Unexpected error: {e}")
        return _handle_response(re_resp)

    if news_thread is not None and news_sleep_until(cfg.profile) is not None:
        raise PolishUnavailable("chatgpt_sleeping", "ChatGPT profile is sleeping (cached)")

    guard = (
        _text_inflight_guard(cfg.profile, request_id, int(effective_max_wait) + 90)
        if news_thread is not None
        else nullcontext()
    )

    try:
        with guard:
            t_start = time.monotonic()
            resp = None
            try:
                resp = post_fn(url, json=payload, headers=headers, timeout=initial_timeout)
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                _fail_text("chatgpt_unreachable", f"Connect error: {e}")
            except httpx.ReadTimeout:
                pass
            except httpx.TimeoutException as e:
                _fail_text("chatgpt_unreachable", f"Timeout: {e}")
            except httpx.HTTPError as e:
                _fail_text("chatgpt_unreachable", f"Transport error: {e}")
            except OSError as e:
                _fail_text("chatgpt_unreachable", f"Socket error: {e}")

            if resp is not None:
                return _handle_response(resp)

            # Follow loop on ReadTimeout
            first_poll = True
            none_streak = 0
            unknown_streak = 0
            last_log_s: float | None = None

            while True:
                now = time.monotonic()
                if now - t_start > effective_max_wait:
                    _fail_text("chatgpt_unreachable", f"waited {int(effective_max_wait)} s")

                st = job_status(cfg, request_id)
                if st is None:
                    if first_poll:
                        return _repost_and_return()
                    none_streak += 1
                    if none_streak >= 4:
                        _fail_text("chatgpt_failed", "gpt serve lost the job")
                    time.sleep(FOLLOW_POLL_S)
                    continue

                first_poll = False
                none_streak = 0
                state = st.get("state")

                if state == "unknown":
                    unknown_streak += 1
                    if unknown_streak >= 2:
                        _fail_text("chatgpt_failed", "gpt serve lost the job")
                    time.sleep(FOLLOW_POLL_S)
                    continue
                else:
                    unknown_streak = 0

                if state in ("done", "failed"):
                    return _repost_and_return()

                if state in ("queued", "running"):
                    running_s = st.get("running_s")
                    if running_s is not None:
                        try:
                            if float(running_s) > RUN_LIMIT_S:
                                _fail_text("chatgpt_unreachable", f"job ran longer than {RUN_LIMIT_S} s")
                        except (ValueError, TypeError):
                            pass

                    now = time.monotonic()
                    if last_log_s is None or (now - last_log_s) >= 60.0:
                        queue_pos = st.get("queue_position")
                        logger.info(
                            "gptcli text: job %s %s (queue_position=%s, running_s=%s)",
                            request_id,
                            state,
                            queue_pos,
                            running_s,
                        )
                        last_log_s = now

                    time.sleep(FOLLOW_POLL_S)
                    continue

                unknown_streak += 1
                if unknown_streak >= 2:
                    _fail_text("chatgpt_failed", "gpt serve lost the job")
                time.sleep(FOLLOW_POLL_S)
    except PolishUnavailable as exc:
        if news_thread is not None and exc.kind == "chatgpt_sleeping":
            mark_news_sleeping(cfg.profile, exc.retry_after_s)
        raise
