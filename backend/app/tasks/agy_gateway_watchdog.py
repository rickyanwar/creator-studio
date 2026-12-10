"""Watchdog for the agy-gateway service: alerts when an Antigravity account is banned or resting."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os

import httpx
import redis

from app.config import get_settings
from app.database import SessionLocal
from app.tasks.celery_app import celery_app

logger = logging.getLogger(__name__)

_WIB = timezone(timedelta(hours=7))
_BANNED_DEDUPE_TTL_S = 7 * 86400
_COOLDOWN_DEDUPE_TTL_S = 86400
_COOLDOWN_ALERT_MIN_S = 2 * 3600


def _redis():
    settings = get_settings()
    return redis.from_url(settings.redis_url, decode_responses=True)


def _send_notification(message: str, *, dedupe_key: str, db, notifier=None) -> None:
    if notifier is not None:
        notifier(message)
        return

    sent_ok = False
    try:
        from app.services.phone_runner_client import PhoneRunnerClient
        from app.services.social_delivery_dispatch import notify_owner_via_hermes

        client = PhoneRunnerClient()
        sent_ok, _ = notify_owner_via_hermes(
            message,
            dedupe_key=dedupe_key,
            db=db,
            runner_client=client,
        )
    except Exception as exc:
        logger.warning("notify_owner_via_hermes failed: %s", exc)
        sent_ok = False

    if not sent_ok:
        try:
            from app.tasks.phone_watchdog import send_telegram_fallback

            send_telegram_fallback(message, db)
        except Exception as exc:
            logger.warning("send_telegram_fallback failed: %s", exc)


def _acquire_dedupe(key: str, ttl_s: int) -> bool:
    try:
        r = _redis()
        return bool(r.set(key, "1", nx=True, ex=ttl_s))
    except Exception as exc:
        logger.warning("Redis unreachable when setting %s: %s; notifying anyway", key, exc)
        return True


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "<redacted>")
    return text


@celery_app.task(name="app.tasks.agy_gateway_watchdog.check_agy_gateway", ignore_result=True)
def check_agy_gateway(db=None, now=None, notifier=None) -> None:
    """Poll agy-gateway /status and alert on banned or long-cooldown accounts."""
    url = os.getenv("AGY_GATEWAY_STATUS_URL", "").strip()
    if not url:
        return

    from app.services.nine_router import get_nine_router_config

    api_key = get_nine_router_config().api_key or ""
    try:
        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
    except Exception as exc:
        logger.warning("agy-gateway status fetch failed: %s", _redact_secret(str(exc), api_key))
        return

    if resp.status_code != 200:
        logger.warning("agy-gateway status returned HTTP %s", resp.status_code)
        return

    try:
        payload = resp.json()
    except Exception as exc:
        logger.warning("agy-gateway status returned invalid JSON: %s", exc)
        return

    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, dict):
        return

    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    today_utc = now_dt.astimezone(timezone.utc).strftime("%Y-%m-%d")

    opened_session = False
    try:
        for name, info in accounts.items():
            if not isinstance(info, dict):
                continue

            if info.get("banned"):
                dedupe_key = f"agy_gateway:banned:{name}"
                if not _acquire_dedupe(dedupe_key, _BANNED_DEDUPE_TTL_S):
                    continue
                reason = _redact_secret(
                    str(info.get("banned_reason") or "unknown").strip(),
                    api_key,
                )[:200]
                msg = (
                    f"Antigravity account {name} looks banned or blocked ({reason}). "
                    f"The gateway stopped using it; 9Router serves its share."
                )
            elif info.get("would_refuse") == "cooldown":
                cooldown_until = info.get("cooldown_until")
                if not isinstance(cooldown_until, (int, float)):
                    continue
                if (cooldown_until - now_ts) <= _COOLDOWN_ALERT_MIN_S:
                    continue
                dedupe_key = f"agy_gateway:cooldown:{name}:{today_utc}"
                if not _acquire_dedupe(dedupe_key, _COOLDOWN_DEDUPE_TTL_S):
                    continue
                until_wib = datetime.fromtimestamp(cooldown_until, tz=_WIB).strftime("%H:%M")
                msg = (
                    f"Antigravity account {name} is resting until {until_wib} WIB "
                    f"(quota or repeated errors)."
                )
            else:
                continue

            if db is None and notifier is None:
                db = SessionLocal()
                opened_session = True
            _send_notification(msg, dedupe_key=dedupe_key, db=db, notifier=notifier)
    except Exception as exc:
        logger.exception("Error in check_agy_gateway: %s", _redact_secret(str(exc), api_key))
    finally:
        if opened_session and db is not None:
            db.close()
