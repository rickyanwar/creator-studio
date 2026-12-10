from datetime import datetime, timezone
from types import SimpleNamespace

import httpx

from app.services import nine_router
from app.tasks import agy_gateway_watchdog


class FakeRedis:
    def __init__(self):
        self.store: dict[str, tuple[str, int | None]] = {}

    def set(self, key: str, val: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.store:
            return False
        self.store[key] = (val, ex)
        return True


def _setup_common(monkeypatch, *, url: str = "http://gateway.local/status", api_key: str = "secret-key-123"):
    if url:
        monkeypatch.setenv("AGY_GATEWAY_STATUS_URL", url)
    else:
        monkeypatch.delenv("AGY_GATEWAY_STATUS_URL", raising=False)
    monkeypatch.setattr(
        nine_router,
        "get_nine_router_config",
        lambda: SimpleNamespace(api_key=api_key),
    )
    fake_redis = FakeRedis()
    monkeypatch.setattr(agy_gateway_watchdog, "_redis", lambda: fake_redis)
    return fake_redis


def test_empty_url_makes_no_http_call(monkeypatch):
    _setup_common(monkeypatch, url="")
    called = []
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: called.append((a, kw)))
    sent: list[str] = []

    agy_gateway_watchdog.check_agy_gateway(notifier=sent.append)
    assert called == []
    assert sent == []


def test_http_error_and_network_error_make_no_alert(monkeypatch):
    _setup_common(monkeypatch)
    sent: list[str] = []

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: SimpleNamespace(status_code=503))
    agy_gateway_watchdog.check_agy_gateway(notifier=sent.append)
    assert sent == []

    def raise_err(*a, **kw):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", raise_err)
    agy_gateway_watchdog.check_agy_gateway(notifier=sent.append)
    assert sent == []


def test_banned_alerts_once_and_never_leaks_api_key(monkeypatch):
    api_key = "super-secret-9router-key"
    _setup_common(monkeypatch, api_key=api_key)
    sent: list[str] = []

    payload = {
        "model": "gemini-4-hydrogen-low",
        "accounts": {
            "app1": {
                "banned": True,
                "banned_reason": f"account suspended ({api_key})",
                "cooldown_until": None,
                "would_refuse": "banned",
            }
        },
    }
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: payload),
    )

    now = datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc)
    agy_gateway_watchdog.check_agy_gateway(now=now, notifier=sent.append)
    agy_gateway_watchdog.check_agy_gateway(now=now, notifier=sent.append)

    assert len(sent) == 1
    assert "app1" in sent[0]
    assert "banned or blocked" in sent[0]
    assert api_key not in sent[0]


def test_cooldown_threshold_and_daily_dedupe(monkeypatch):
    api_key = "super-secret-9router-key"
    _setup_common(monkeypatch, api_key=api_key)
    sent: list[str] = []

    now = datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc)
    now_ts = now.timestamp()

    # < 2h ahead -> no alert
    short_payload = {
        "model": "gemini-4-hydrogen-low",
        "accounts": {
            "app1": {
                "banned": False,
                "banned_reason": None,
                "cooldown_until": now_ts + 3600,  # 1h
                "would_refuse": "cooldown",
            }
        },
    }
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: short_payload),
    )
    agy_gateway_watchdog.check_agy_gateway(now=now, notifier=sent.append)
    assert sent == []

    # > 2h ahead -> alerts once per day
    long_payload = {
        "model": "gemini-4-hydrogen-low",
        "accounts": {
            "app1": {
                "banned": False,
                "banned_reason": None,
                "cooldown_until": now_ts + 3 * 3600,  # 3h -> 08:00 UTC = 15:00 WIB
                "would_refuse": "cooldown",
            }
        },
    }
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: long_payload),
    )
    agy_gateway_watchdog.check_agy_gateway(now=now, notifier=sent.append)
    agy_gateway_watchdog.check_agy_gateway(now=now, notifier=sent.append)

    assert len(sent) == 1
    assert "app1" in sent[0]
    assert "15:00 WIB" in sent[0]
    assert api_key not in sent[0]
