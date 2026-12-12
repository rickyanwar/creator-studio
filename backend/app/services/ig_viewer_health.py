"""Best-effort Redis health counters for Instagram viewer tiers."""

import json
import logging
from datetime import datetime, timezone

from app.services.ig_viewer_sanitize import sanitize_error, describe_failure, describe_success

logger = logging.getLogger(__name__)

TIERS = ("gramsnap", "anonyig", "igstoryviewer")
ERROR_KINDS = ("site_down", "blocked", "script")
ALERT_MIN_CONSECUTIVE = 5
ALERT_MIN_USERS = 2
ALERT_MIN_STREAK_MINUTES = 60
ALERT_RECENT_HOURS = 6
HEALTH_TTL_SECONDS = 14 * 24 * 60 * 60
REDIS_TIMEOUT_SECONDS = 2
_FALLBACK_COOLDOWN_SECONDS = 30 * 60


class HealthUnavailableError(Exception):
    """Redis health snapshot could not be read."""


_UPDATE_LUA = """
local ts = ARGV[2]
local username = ARGV[3]
local error_str = ARGV[4]
local error_kind = ARGV[5]
local ttl = tonumber(ARGV[6])
local event_json = ARGV[7]
local events_key = KEYS[3]

if ARGV[1] == 'success' then
    redis.call('HSET', KEYS[1], 'last_success_at', ts,
               'consecutive_failures', 0, 'streak_started_at', '')
    redis.call('DEL', KEYS[2])
else
    redis.call('HINCRBY', KEYS[1], 'consecutive_failures', 1)
    if redis.call('HGET', KEYS[1], 'streak_started_at') == false or
       redis.call('HGET', KEYS[1], 'streak_started_at') == '' then
        redis.call('HSET', KEYS[1], 'streak_started_at', ts)
    end
    redis.call('HSET', KEYS[1], 'last_failure_at', ts,
               'last_error', error_str, 'last_error_kind', error_kind,
               'last_failure_username', username)
    redis.call('SADD', KEYS[2], username)
end
redis.call('LPUSH', events_key, event_json)
redis.call('LTRIM', events_key, 0, 19)
redis.call('EXPIRE', events_key, ttl)

redis.call('EXPIRE', KEYS[1], ttl)
if redis.call('EXISTS', KEYS[2]) == 1 then
    redis.call('EXPIRE', KEYS[2], ttl)
end
"""


def _now(now):
    """Naive injected datetimes are UTC, never host-local."""
    value = now if now is not None else datetime.now(timezone.utc)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _redis(redis_client):
    if redis_client is not None:
        return redis_client
    import redis
    from app.config import get_settings

    return redis.from_url(get_settings().redis_url, decode_responses=True,
                          socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
                          socket_timeout=REDIS_TIMEOUT_SECONDS)


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


def _redis_error_types() -> tuple[type[BaseException], ...]:
    try:
        from redis.exceptions import RedisError
    except ImportError:
        return (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError)
    return (RedisError, OSError, ValueError, TypeError, AttributeError, IndexError, KeyError)


def is_unhealthy(tier_state: dict, now) -> bool:
    """Alert only for sustained script/blocked failures across accounts within the last 6 hours."""
    started = tier_state.get("streak_started_at")
    last_failure = tier_state.get("last_failure_at")
    if not started or tier_state.get("last_error_kind") not in ("script", "blocked"):
        return False
    try:
        now_utc = _now(now)
        if not last_failure:
            return False
        recent = (now_utc - _now(datetime.fromisoformat(last_failure))).total_seconds() \
            <= ALERT_RECENT_HOURS * 3600
        return (recent
                and int(tier_state.get("consecutive_failures", 0)) >= ALERT_MIN_CONSECUTIVE
                and int(tier_state.get("distinct_users", 0)) >= ALERT_MIN_USERS
                and (now_utc - _now(datetime.fromisoformat(started))).total_seconds()
                >= ALERT_MIN_STREAK_MINUTES * 60)
    except (ValueError, TypeError):
        return False


def get_tier_deferral_reason(tier: str, *, redis_client=None, now=None) -> str | None:
    """Return a short deferral reason if `tier` is unhealthy within the 30m window, else None."""
    if tier not in TIERS:
        return None
    key = f"ig_viewer:health:{tier}"
    try:
        r = _redis(redis_client)
        with r.pipeline(transaction=True) as pipe:
            pipe.hgetall(key)
            pipe.scard(f"{key}:users")
            results = pipe.execute()
        if not isinstance(results, (list, tuple)) or len(results) != 2:
            raise ValueError("partial pipeline result")
        state = {_text(k): _text(v) for k, v in results[0].items()}
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0)
        state["distinct_users"] = int(results[1])
        now_utc = _now(now)
        if not is_unhealthy(state, now_utc):
            return None
        elapsed = (now_utc - _now(datetime.fromisoformat(state["last_failure_at"]))).total_seconds()
    except _redis_error_types() as exc:
        logger.warning("IG viewer health Redis read failed for %s: %s", tier, type(exc).__name__)
        return None
    if not (0 <= elapsed < _FALLBACK_COOLDOWN_SECONDS):
        return None
    kind = state.get("last_error_kind") or "script"
    return f"deferred for 30m after repeated {kind} failures"


def record_tier_result(tier: str, username: str, ok: bool,
                       error_kind: str | None = None, error: str | None = None,
                       posts: int | None = None,
                       *, redis_client=None, now=None) -> None:
    if tier not in TIERS or error_kind not in (ERROR_KINDS if not ok else (None, *ERROR_KINDS)):
        logger.warning("IG viewer health ignored invalid tier or error kind")
        return
    key = f"ig_viewer:health:{tier}"
    try:
        r = _redis(redis_client)
        timestamp = _now(now).isoformat()
        sanitized_error = sanitize_error(error or "")
        reason = describe_success(posts) if ok else describe_failure(error_kind, sanitized_error)
        event = {
            "at": timestamp,
            "username": username,
            "ok": ok,
            "kind": error_kind,
            "reason": reason,
            "detail": sanitized_error[:200] if not ok else None
        }
        r.eval(_UPDATE_LUA, 3, key, f"{key}:users", f"{key}:events", "success" if ok else "failure",
               timestamp, username, sanitized_error, error_kind or "", HEALTH_TTL_SECONDS, json.dumps(event))
    except Exception as exc:
        logger.warning("IG viewer health Redis write failed for %s: %s", tier, type(exc).__name__)


def get_health(*, redis_client=None, now=None, strict=False) -> dict:
    timestamp = _now(now)
    tiers = {}
    try:
        r = _redis(redis_client)
        with r.pipeline(transaction=True) as pipe:
            for tier in TIERS:
                key = f"ig_viewer:health:{tier}"
                pipe.hgetall(key)
                pipe.scard(f"{key}:users")
                pipe.lrange(f"{key}:events", 0, -1)
            results = pipe.execute()
    except Exception as exc:
        logger.warning("IG viewer health Redis read failed: %s", type(exc).__name__)
        if strict:
            raise HealthUnavailableError("health_unavailable") from exc
        results = [{}, 0, []] * len(TIERS)
    for index, tier in enumerate(TIERS):
        state = {field: "" for field in ("last_success_at", "last_failure_at",
                                        "streak_started_at", "last_error", "last_error_kind",
                                        "last_failure_username")}
        state.update(consecutive_failures=0, distinct_users=0, events=[])
        try:
            state.update({_text(k): _text(v) for k, v in results[index * 3].items()})
            state["consecutive_failures"] = int(state["consecutive_failures"])
            state["distinct_users"] = int(results[index * 3 + 1])
            events_raw = results[index * 3 + 2]
            state["events"] = [json.loads(_text(ev)) for ev in events_raw]
        except Exception as exc:
            logger.warning("IG viewer health Redis read failed for %s: %s", tier, type(exc).__name__)
            if strict:
                raise HealthUnavailableError("health_unavailable") from exc
        state["last_error"] = sanitize_error(state["last_error"])
        state["unhealthy"] = is_unhealthy(state, timestamp)
        tiers[tier] = state
    return {"tiers": tiers, "all_tiers_down": all(
        state["consecutive_failures"] >= 3
        and (state["unhealthy"] or state["last_error_kind"] == "site_down")
        for state in tiers.values()), "generated_at": timestamp.isoformat()}
