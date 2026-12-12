"""HTTP gateway server: Antigravity CLI first, 9Router fallback."""

from __future__ import annotations

import hmac
import json
import logging
import os
import random
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import forward
import runner
import translate

try:
    from policy import Policy, PolicyConfig
except ImportError:  # pragma: no cover - TASK-A creates policy.py
    Policy = None  # type: ignore[assignment,misc]
    PolicyConfig = None  # type: ignore[assignment,misc]

try:
    import quota
except ImportError:  # pragma: no cover - TASK-A creates quota.py
    quota = None  # type: ignore[assignment]

try:
    from sessions import SessionConfig, SessionScheduler
except ImportError:  # pragma: no cover - TASK-A3 creates sessions.py
    SessionConfig = None  # type: ignore[assignment,misc]
    SessionScheduler = None  # type: ignore[assignment,misc]

log = logging.getLogger("agygw.server")

_DEFAULT_ACCOUNTS = "app1:/opt/agy-gateway/homes/app1"
_DEFAULT_SESSIONS_STATE_PATH = "/var/lib/agy-gateway/state/_sessions.json"
_ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_BYPASS_VALUES = frozenset({"1", "true"})
_HEX_BYTES = frozenset(b"0123456789abcdefABCDEF")
_DROP_SEND_HEADERS = forward._HOP_BY_HOP_HEADERS | frozenset({"content-length", "x-engine"})
_USABLE_CLIENT_ERROR_STATUSES = frozenset({400, 401, 403, 404, 413, 422})
_QUOTA_ERROR_MARKERS = (
    "quota",
    "rate limit",
    "rate_limit",
    "exhausted",
    "usage limit",
    "limit reached",
    "no active credentials",
    "insufficient",
    "model_not_found",
    "not supported",
    "no available",
    "unavailable",
)


def _is_quota_like_body(body_bytes: bytes) -> bool:
    lowered = body_bytes.decode("utf-8", errors="replace").lower()
    return any(marker in lowered for marker in _QUOTA_ERROR_MARKERS)


def _is_usable_upstream_response(status: int, body_bytes: bytes) -> bool:
    if status < 400:
        return True
    if status in _USABLE_CLIENT_ERROR_STATUSES:
        return not _is_quota_like_body(body_bytes)
    return False


def _log_redacted_exception(msg: str, *args: Any) -> None:
    tb = runner.redact(traceback.format_exc()).rstrip()
    if tb:
        log.error(f"{msg}\n%s", *args, tb)
    else:
        log.error(msg, *args)


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def parse_accounts(raw: str) -> list[tuple[str, str]]:
    """Parse AGY_ACCOUNTS ('name:HOME,...') into [(name, home), ...]."""
    accounts: list[tuple[str, str]] = []
    seen_names: set[str] = set()
    for chunk in raw.split(","):
        item = chunk.strip()
        if not item:
            continue
        if ":" not in item:
            log.error("Invalid AGY_ACCOUNTS entry (expected name:HOME): %r", item)
            continue
        name, home = item.split(":", 1)
        name = name.strip()
        home = home.strip()
        if not _ACCOUNT_NAME_RE.match(name):
            log.error("Invalid AGY_ACCOUNTS account name %r; skipping", name)
            continue
        if not home:
            log.error("AGY_ACCOUNTS entry %r has empty HOME; skipping", name)
            continue
        if name in seen_names:
            log.error("Duplicate AGY_ACCOUNTS account name %r; skipping", name)
            continue
        seen_names.add(name)
        accounts.append((name, home))
    return accounts


@dataclass(frozen=True)
class ServerConfig:
    bind: str = "172.17.0.1"
    port: int = 8097
    upstream_base: str = "http://127.0.0.1:20128"
    allowed_keys: tuple[str, ...] = ()
    agy_bin: str = "/usr/local/bin/agy"
    state_dir: str = "/var/lib/agy-gateway/state"
    accounts: list[tuple[str, str]] = field(
        default_factory=lambda: [("app1", "/opt/agy-gateway/homes/app1")]
    )
    model: str = "gemini-4-hydrogen-low"
    timeout_s: int = 45
    queue_wait_s: float = 12.0
    max_images: int = 6
    max_body_bytes: int = 25000000
    forward_models: tuple[str, ...] = ()
    upstream_first_models: tuple[str, ...] = ()
    work_dir: str = "/var/lib/agy-gateway/work"
    log_path: str = "/var/log/agy-gateway/requests.jsonl"
    usage_refresh_s: float = 300.0
    conv_clean_every_s: float = 1800.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ServerConfig":
        src = os.environ if env is None else env

        def _get(key: str, default: str) -> str:
            val = src.get(key)
            if val is None:
                return default
            stripped = val.strip()
            return default if stripped == "" else stripped

        raw_accounts = src.get("AGY_ACCOUNTS")
        accounts = parse_accounts(_DEFAULT_ACCOUNTS if raw_accounts is None else raw_accounts)

        return cls(
            bind=_get("AGY_GW_BIND", "172.17.0.1"),
            port=int(_get("AGY_GW_PORT", "8097")),
            upstream_base=_get("AGY_UPSTREAM_BASE", "http://127.0.0.1:20128"),
            allowed_keys=_split_csv(src.get("AGY_GW_ALLOWED_KEYS", "")),
            agy_bin=_get("AGY_BIN", "/usr/local/bin/agy"),
            state_dir=_get("AGY_STATE_DIR", "/var/lib/agy-gateway/state"),
            accounts=accounts,
            model=_get("AGY_MODEL", "gemini-4-hydrogen-low"),
            timeout_s=int(_get("AGY_TIMEOUT_S", "45")),
            queue_wait_s=float(_get("AGY_QUEUE_WAIT_S", "12")),
            max_images=int(_get("AGY_MAX_IMAGES", "6")),
            max_body_bytes=int(_get("AGY_MAX_BODY_BYTES", "25000000")),
            forward_models=_split_csv(src.get("AGY_FORWARD_MODELS", "")),
            upstream_first_models=_split_csv(src.get("AGY_UPSTREAM_FIRST_MODELS", "")),
            work_dir=_get("AGY_WORK_DIR", "/var/lib/agy-gateway/work"),
            log_path=_get("AGY_LOG_PATH", "/var/log/agy-gateway/requests.jsonl"),
            usage_refresh_s=float(_get("AGY_USAGE_REFRESH_S", "300")),
            conv_clean_every_s=float(_get("AGY_CONV_CLEAN_EVERY_S", "1800")),
        )


@dataclass(frozen=True)
class AccountEntry:
    name: str
    home: str
    policy: Any


def _wait_pause(pause: float, stop_event: threading.Event | None) -> bool:
    if pause <= 0.0:
        return stop_event.is_set() if stop_event is not None else False
    if stop_event is not None:
        return stop_event.wait(pause)
    time.sleep(pause)
    return False


def refresh_usage_once(policy: Any, cfg: ServerConfig, home: str) -> bool:
    """Fetch `agy usage` for one account home, parse it, and update policy quota."""
    text = runner.fetch_usage(cfg, home)
    if not text:
        return False
    qmod = quota
    if qmod is None:
        import quota as qmod  # type: ignore[no-redef]
    snap = qmod.parse_usage(text, now=time.time())
    if snap is None:
        return False
    policy.update_quota(snap)
    return True


def refresh_all_usage(
    accounts: Sequence[AccountEntry],
    cfg: ServerConfig,
    *,
    stop_event: threading.Event | None = None,
    rng: random.Random | None = None,
    pause_range: tuple[float, float] = (5.0, 30.0),
) -> None:
    """Refresh usage across all configured accounts with a random pause between accounts."""
    rand = rng if rng is not None else random.Random()
    for idx, acc in enumerate(accounts):
        if idx > 0:
            pause = rand.uniform(pause_range[0], pause_range[1])
            if _wait_pause(pause, stop_event):
                return
        if stop_event is not None and stop_event.is_set():
            return
        try:
            refresh_usage_once(acc.policy, cfg, acc.home)
        except Exception as exc:
            _log_redacted_exception("usage refresher error account=%s: %s", acc.name, runner.redact(str(exc)))


def clean_all_conversations(
    accounts: Sequence[AccountEntry],
    cfg: ServerConfig,
    *,
    stop_event: threading.Event | None = None,
    rng: random.Random | None = None,
    pause_range: tuple[float, float] = (5.0, 30.0),
) -> None:
    """Clean old agy conversations across all accounts with a random pause between accounts."""
    rand = rng if rng is not None else random.Random()
    for idx, acc in enumerate(accounts):
        if idx > 0:
            pause = rand.uniform(pause_range[0], pause_range[1])
            if _wait_pause(pause, stop_event):
                return
        if stop_event is not None and stop_event.is_set():
            return
        try:
            runner.clean_conversations(cfg, acc.home)
        except Exception as exc:
            _log_redacted_exception("conversation cleaner error account=%s: %s", acc.name, runner.redact(str(exc)))


class _GatewayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class GatewayServer:
    """Threaded HTTP gateway server routing eligible requests to agy or 9Router."""

    def __init__(
        self,
        cfg: ServerConfig,
        accounts: Mapping[str, Any] | Sequence[AccountEntry | tuple[str, str, Any]],
        scheduler: Any,
    ):
        self.cfg = cfg
        self.scheduler = scheduler
        self.accounts: list[AccountEntry] = []

        if isinstance(accounts, Mapping):
            for name, home in cfg.accounts:
                if name not in accounts:
                    raise ValueError(f"missing policy for account {name!r}")
                self.accounts.append(AccountEntry(name=name, home=home, policy=accounts[name]))
        else:
            for item in accounts:
                if isinstance(item, AccountEntry):
                    self.accounts.append(item)
                else:
                    name, home, pol = item
                    self.accounts.append(AccountEntry(name=name, home=home, policy=pol))

        self.accounts_by_name: dict[str, AccountEntry] = {acc.name: acc for acc in self.accounts}

        self.port = cfg.port
        self._httpd: ThreadingHTTPServer | None = None
        self._stop_event = threading.Event()
        self._shutdown_lock = threading.Lock()
        self._shutting_down = False
        self._log_lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    def is_account_available(self, name: str) -> bool:
        acc = self.accounts_by_name.get(name)
        if acc is None:
            return False
        ok, _ = acc.policy.availability()
        return bool(ok)

    def all_usable_accounts_quota_exhausted(self) -> bool:
        """Return True when >=1 enabled, unbanned account exists and all are quota exhausted."""
        eligible = 0
        for acc in self.accounts:
            try:
                avail_ok, avail_reason = acc.policy.availability()
            except Exception:
                return False
            if not avail_ok and avail_reason in ("disabled", "banned"):
                continue
            eligible += 1
            checker = getattr(acc.policy, "is_quota_exhausted", None)
            if not callable(checker):
                return False
            try:
                if checker() is not True:
                    return False
            except Exception:
                return False
        return eligible > 0

    def is_allowed_auth(self, auth_header: str | None) -> bool:
        if not auth_header or not self.cfg.allowed_keys:
            return False
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        token = parts[1].strip()
        if not token:
            return False
        token_b = token.encode("utf-8")
        matched = False
        for allowed in self.cfg.allowed_keys:
            if allowed and hmac.compare_digest(token_b, allowed.encode("utf-8")):
                matched = True
        return matched

    def append_log(
        self,
        *,
        path: str,
        engine: str,
        reason: str,
        account: str | None,
        model: str,
        images: int,
        duration_ms: int,
        status: int,
        tokens: int,
        waited_ms: int | None = None,
    ) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "path": path,
            "engine": engine,
            "reason": reason,
            "account": account,
            "model": model,
            "images": images,
            "duration_ms": duration_ms,
            "status": status,
            "tokens": tokens,
        }
        if waited_ms is not None:
            record["waited_ms"] = waited_ms
        line = json.dumps(record, separators=(",", ":")) + "\n"
        log_file = Path(self.cfg.log_path)
        try:
            with self._log_lock:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        except OSError as exc:
            log.warning("Failed writing request log %s: %s", log_file, runner.redact(str(exc)))

    def _start_maintenance_threads(self) -> None:
        def _usage_loop() -> None:
            interval = max(0.05, float(self.cfg.usage_refresh_s))
            maint_rng = random.Random()
            while not self._stop_event.is_set():
                refresh_all_usage(
                    self.accounts,
                    self.cfg,
                    stop_event=self._stop_event,
                    rng=maint_rng,
                )
                if self._stop_event.wait(interval):
                    break

        def _clean_loop() -> None:
            interval = max(0.05, float(self.cfg.conv_clean_every_s))
            maint_rng = random.Random()
            while not self._stop_event.wait(interval):
                clean_all_conversations(
                    self.accounts,
                    self.cfg,
                    stop_event=self._stop_event,
                    rng=maint_rng,
                )

        t_usage = threading.Thread(target=_usage_loop, name="agygw-usage", daemon=True)
        t_clean = threading.Thread(target=_clean_loop, name="agygw-clean", daemon=True)
        t_usage.start()
        t_clean.start()
        self._threads.extend([t_usage, t_clean])

    def _bind_server(self) -> ThreadingHTTPServer:
        handler_cls = partial(_RequestHandler, self)
        httpd = _GatewayHTTPServer((self.cfg.bind, self.cfg.port), handler_cls)
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        return httpd

    def start_background(self, *, maintenance: bool = False) -> None:
        """Start the HTTP server in a daemon thread (used by tests)."""
        httpd = self._bind_server()
        if maintenance:
            self._start_maintenance_threads()
        t_http = threading.Thread(target=httpd.serve_forever, name="agygw-http", daemon=True)
        t_http.start()
        self._threads.append(t_http)

    def start(self, *, maintenance: bool = True) -> None:
        """Start maintenance threads and run the HTTP server until SIGTERM/SIGINT."""
        httpd = self._bind_server()
        if maintenance:
            self._start_maintenance_threads()

        def _on_signal(signum: int, _frame: Any) -> None:
            log.info("Received signal %d, shutting down", signum)
            # Call shutdown on a helper thread so serve_forever() on the main thread cannot deadlock.
            threading.Thread(target=self.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
        log.info(
            "Listening on %s:%d (upstream=%s, accounts=%d)",
            self.cfg.bind,
            self.port,
            self.cfg.upstream_base,
            len(self.accounts),
        )
        try:
            httpd.serve_forever()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutting_down:
                return
            self._shutting_down = True
        self._stop_event.set()
        httpd = self._httpd
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass


def _is_truthy_header(headers: Any, name: str) -> bool:
    val = headers.get(name)
    if val is None:
        return False
    return str(val).strip().lower() in _BYPASS_VALUES


def _is_bypass_header(headers: Any) -> bool:
    return _is_truthy_header(headers, "X-Agy-Bypass")


def _is_agy_only_header(headers: Any) -> bool:
    return _is_truthy_header(headers, "X-Agy-Only")


def _is_wait_gap_header(headers: Any) -> bool:
    return _is_truthy_header(headers, "X-Agy-Wait-Gap")


_STRICT_BAD_REQUEST_REASONS = frozenset({
    "invalid_request_body",
    "invalid_json",
    "invalid_body",
    "stream",
    "tools",
    "functions",
    "tool_choice",
    "n",
    "invalid_model",
    "image_model",
    "forward_model",
    "no_messages",
    "invalid_message",
    "invalid_content",
    "invalid_part",
    "invalid_text_part",
    "non_data_image_url",
    "invalid_image_url",
    "non_base64_image_url",
    "unsupported_image_type",
    "bad_image",
    "too_many_images",
    "unsupported_part_type",
})

_STRICT_RATE_LIMIT_REASONS = frozenset({
    "busy",
    "busy_timeout",
    "gap",
    "gap_timeout",
    "break",
    "weekly_pace",
    "rate_limit",
    "quota",
})

_STRICT_UNAVAILABLE_REASONS = frozenset({
    "codex_block",
    "all_unavailable",
    "no_accounts",
    "unknown_account",
    "disabled",
    "banned",
    "cooldown",
    "quiet",
    "five_hour_floor",
    "timeout",
    "error",
})

_STRICT_QUOTA_EVIDENCE_REASONS = frozenset({
    "codex_block",
    "all_unavailable",
    "cooldown",
    "five_hour_floor",
    "weekly_pace",
})


def _resolve_strict_error(reason: str) -> tuple[int, str, str, str]:
    """Map an internal gateway/policy/runner reason to a safe OpenAI-style error tuple."""
    if reason == "unauthorized_key":
        return 401, "authentication_error", "unauthorized", "Invalid or missing API key"
    if reason == "bypass_conflict":
        return 400, "invalid_request_error", "bypass_conflict", "Conflicting X-Agy-Only and X-Agy-Bypass headers"
    if reason == "body_too_large":
        return 413, "invalid_request_error", "body_too_large", "Request body exceeds maximum allowed size"
    if reason in _STRICT_BAD_REQUEST_REASONS:
        return 400, "invalid_request_error", reason, "Invalid or ineligible request for agy"
    if reason in _STRICT_RATE_LIMIT_REASONS:
        return 429, "rate_limit_error", reason, "AGY capacity or pacing limit active"
    code = reason if reason in _STRICT_UNAVAILABLE_REASONS else "agy_unavailable"
    return 503, "service_unavailable_error", code, "AGY is currently unavailable"


class _RequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler dispatching local endpoints, agy path, and 9Router proxy."""

    timeout = 120

    def __init__(self, gateway: GatewayServer, *args: Any, **kwargs: Any):
        self.gateway = gateway
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        log.info("%s - %s", self.address_string(), format % args)

    def _is_chunked_request(self) -> bool:
        if hasattr(self.headers, "get_all"):
            te_headers = self.headers.get_all("Transfer-Encoding") or []
        else:
            val = self.headers.get("Transfer-Encoding")
            te_headers = [val] if val is not None else []
        return any(
            tok.strip().lower() == "chunked"
            for hdr in te_headers
            for tok in str(hdr).split(",")
        )

    def _read_chunked_body(self) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline()
            if not line:
                raise ValueError("unexpected EOF reading chunk size")
            size_part = line.rstrip(b"\r\n").split(b";", 1)[0].strip()
            if not size_part or any(b not in _HEX_BYTES for b in size_part):
                raise ValueError("invalid chunk size")
            chunk_size = int(size_part, 16)
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline()
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            remaining = chunk_size
            while remaining > 0:
                piece = self.rfile.read(min(remaining, 65536))
                if not piece:
                    raise ValueError("unexpected EOF reading chunk data")
                chunks.append(piece)
                total += len(piece)
                remaining -= len(piece)
            crlf = self.rfile.readline()
            if crlf not in (b"\r\n", b"\n"):
                raise ValueError("missing CRLF after chunk data")
        return b"".join(chunks), total > self.gateway.cfg.max_body_bytes

    def _read_body(self) -> tuple[bytes, bool]:
        if self._is_chunked_request():
            return self._read_chunked_body()
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b"", False
        try:
            length = int(raw_len.strip())
        except (TypeError, ValueError):
            return b"", False
        if length <= 0:
            return b"", False
        too_large = length > self.gateway.cfg.max_body_bytes
        return self.rfile.read(length), too_large

    def _send_bytes(
        self,
        status: int,
        headers: list[tuple[str, str]],
        body: bytes,
        *,
        engine: str | None = None,
        send_body: bool = True,
    ) -> None:
        self.send_response(status)
        for k, v in forward.filter_headers(headers, _DROP_SEND_HEADERS):
            self.send_header(k, v)
        if engine is not None:
            self.send_header("X-Engine", engine)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        engine: str | None = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(
            status,
            [("Content-Type", "application/json")],
            body,
            engine=engine,
            send_body=True,
        )

    def _log_and_send_upstream(
        self,
        method: str,
        path: str,
        status: int,
        resp_headers: list[tuple[str, str]],
        resp_body: bytes,
        *,
        t0: float,
        reason: str,
        account: str | None,
        model: str,
        images: int,
        waited_ms: int | None = None,
    ) -> None:
        duration_ms = int(round((time.monotonic() - t0) * 1000))
        self.gateway.append_log(
            path=path,
            engine="9router",
            reason=reason,
            account=account,
            model=model,
            images=images,
            duration_ms=duration_ms,
            status=status,
            tokens=0,
            waited_ms=waited_ms,
        )
        self._send_bytes(
            status,
            resp_headers,
            resp_body,
            engine="9router",
            send_body=method.upper() != "HEAD",
        )

    def _forward_and_send(
        self,
        method: str,
        path: str,
        query: str,
        body_bytes: bytes,
        *,
        t0: float,
        reason: str,
        account: str | None,
        model: str,
        images: int,
        waited_ms: int | None = None,
    ) -> None:
        status, resp_headers, resp_body = forward.forward(
            method, path, query, self.headers, body_bytes, self.gateway.cfg
        )
        self._log_and_send_upstream(
            method,
            path,
            status,
            resp_headers,
            resp_body,
            t0=t0,
            reason=reason,
            account=account,
            model=model,
            images=images,
            waited_ms=waited_ms,
        )

    def _handle_local_get(self, path: str, *, t0: float) -> None:
        if not self.gateway.is_allowed_auth(self.headers.get("Authorization")):
            duration_ms = int(round((time.monotonic() - t0) * 1000))
            self.gateway.append_log(
                path=path,
                engine="gateway",
                reason="unauthorized",
                account=None,
                model="",
                images=0,
                duration_ms=duration_ms,
                status=401,
                tokens=0,
            )
            self._send_json(401, {"error": "unauthorized"})
            return

        if path == "/health":
            payload: dict[str, Any] = {"ok": True}
        else:
            payload = {
                "model": self.gateway.cfg.model,
                "agy_only_supported": True,
                "accounts": {acc.name: acc.policy.status() for acc in self.gateway.accounts},
                "sessions": self.gateway.scheduler.status(),
            }

        duration_ms = int(round((time.monotonic() - t0) * 1000))
        self.gateway.append_log(
            path=path,
            engine="gateway",
            reason="ok",
            account=None,
            model=self.gateway.cfg.model if path == "/status" else "",
            images=0,
            duration_ms=duration_ms,
            status=200,
            tokens=0,
        )
        self._send_json(200, payload)

    def _send_strict_error(
        self,
        path: str,
        reason: str,
        *,
        t0: float,
        account: str | None = None,
        model: str = "",
        images: int = 0,
        waited_ms: int | None = 0,
    ) -> None:
        status, err_type, err_code, message = _resolve_strict_error(reason)
        duration_ms = int(round((time.monotonic() - t0) * 1000))
        self.gateway.append_log(
            path=path,
            engine="gateway",
            reason=reason,
            account=account,
            model=model,
            images=images,
            duration_ms=duration_ms,
            status=status,
            tokens=0,
            waited_ms=waited_ms,
        )
        self._send_json(
            status,
            {"error": {"message": message, "type": err_type, "code": err_code}},
        )

    def _handle_strict_chat_completions(
        self,
        path: str,
        body_bytes: bytes,
        too_large: bool,
        *,
        bypass: bool,
        t0: float,
    ) -> None:
        if not self.gateway.is_allowed_auth(self.headers.get("Authorization")):
            self._send_strict_error(path, "unauthorized_key", t0=t0)
            return

        if bypass:
            self._send_strict_error(path, "bypass_conflict", t0=t0)
            return

        if too_large:
            self._send_strict_error(path, "body_too_large", t0=t0)
            return

        body_obj: dict[str, Any] | None = None
        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                body_obj = parsed
        except (UnicodeDecodeError, json.JSONDecodeError):
            body_obj = None

        if body_obj is None:
            self._send_strict_error(path, "invalid_json", t0=t0)
            return

        req_model = (
            str(body_obj.get("model") or "")
            if isinstance(body_obj.get("model"), str)
            else ""
        )
        img_count = translate.count_request_images(body_obj)

        wait_reasons = ("gap",) if _is_wait_gap_header(self.headers) else ()
        agy_status, account, waited_ms = self._try_agy_chat_completions(
            path,
            body_obj,
            req_model,
            img_count,
            t0=t0,
            wait_reasons=wait_reasons,
        )
        if agy_status == "served":
            return

        if (
            agy_status in _STRICT_QUOTA_EVIDENCE_REASONS
            and self.gateway.all_usable_accounts_quota_exhausted()
        ):
            agy_status = "quota"

        self._send_strict_error(
            path,
            agy_status,
            t0=t0,
            account=account,
            model=req_model,
            images=img_count,
            waited_ms=waited_ms,
        )

    def _handle_chat_completions(
        self,
        path: str,
        query: str,
        body_bytes: bytes,
        too_large: bool,
        *,
        t0: float,
    ) -> None:
        bypass = _is_bypass_header(self.headers)
        if _is_agy_only_header(self.headers):
            self._handle_strict_chat_completions(
                path,
                body_bytes,
                too_large,
                bypass=bypass,
                t0=t0,
            )
            return
        if too_large:
            self._forward_and_send(
                "POST",
                path,
                query,
                body_bytes,
                t0=t0,
                reason="bypass" if bypass else "body_too_large",
                account=None,
                model="",
                images=0,
                waited_ms=0,
            )
            return

        body_obj: dict[str, Any] | None = None
        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
            if isinstance(parsed, dict):
                body_obj = parsed
        except (UnicodeDecodeError, json.JSONDecodeError):
            body_obj = None

        req_model = (
            str(body_obj.get("model") or "")
            if isinstance(body_obj, dict) and isinstance(body_obj.get("model"), str)
            else ""
        )
        img_count = translate.count_request_images(body_obj)

        if bypass:
            self._forward_and_send(
                "POST",
                path,
                query,
                body_bytes,
                t0=t0,
                reason="bypass",
                account=None,
                model=req_model,
                images=img_count,
                waited_ms=0,
            )
            return

        if not self.gateway.is_allowed_auth(self.headers.get("Authorization")):
            self._forward_and_send(
                "POST",
                path,
                query,
                body_bytes,
                t0=t0,
                reason="unauthorized_key",
                account=None,
                model=req_model,
                images=img_count,
                waited_ms=0,
            )
            return

        if body_obj is None:
            self._forward_and_send(
                "POST",
                path,
                query,
                body_bytes,
                t0=t0,
                reason="invalid_json",
                account=None,
                model="",
                images=0,
                waited_ms=0,
            )
            return

        if req_model and req_model.strip() in self.gateway.cfg.upstream_first_models:
            self._handle_upstream_first_chat_completions(
                path,
                query,
                body_bytes,
                body_obj,
                req_model,
                img_count,
                t0=t0,
            )
            return

        agy_status, account, waited_ms = self._try_agy_chat_completions(
            path,
            body_obj,
            req_model,
            img_count,
            t0=t0,
        )
        if agy_status == "served":
            return

        forward_reason = "quota" if agy_status == "rate_limit" else agy_status
        self._forward_and_send(
            "POST",
            path,
            query,
            body_bytes,
            t0=t0,
            reason=forward_reason,
            account=account,
            model=req_model,
            images=img_count,
            waited_ms=waited_ms,
        )

    def _handle_upstream_first_chat_completions(
        self,
        path: str,
        query: str,
        body_bytes: bytes,
        body_obj: dict[str, Any],
        req_model: str,
        img_count: int,
        *,
        t0: float,
    ) -> None:
        up_status, up_headers, up_body = forward.forward(
            "POST", path, query, self.headers, body_bytes, self.gateway.cfg
        )
        if _is_usable_upstream_response(up_status, up_body):
            self._log_and_send_upstream(
                "POST",
                path,
                up_status,
                up_headers,
                up_body,
                t0=t0,
                reason="upstream_first",
                account=None,
                model=req_model,
                images=img_count,
                waited_ms=0,
            )
            return

        self.gateway.append_log(
            path=path,
            engine="9router",
            reason=f"upstream_failed_{up_status}",
            account=None,
            model=req_model,
            images=img_count,
            duration_ms=int(round((time.monotonic() - t0) * 1000)),
            status=up_status,
            tokens=0,
            waited_ms=0,
        )
        agy_status, account, waited_ms = self._try_agy_chat_completions(
            path,
            body_obj,
            req_model,
            img_count,
            t0=t0,
        )
        if agy_status == "served":
            return

        forward_reason = "quota" if agy_status == "rate_limit" else agy_status
        self._log_and_send_upstream(
            "POST",
            path,
            up_status,
            up_headers,
            up_body,
            t0=t0,
            reason=f"upstream_first_no_agy:{forward_reason}",
            account=account,
            model=req_model,
            images=img_count,
            waited_ms=waited_ms,
        )

    def _try_agy_chat_completions(
        self,
        path: str,
        body_obj: dict[str, Any],
        req_model: str,
        img_count: int,
        *,
        t0: float,
        wait_reasons: tuple[str, ...] = ("gap", "busy"),
    ) -> tuple[str, str | None, int]:
        eligible, elig_reason = translate.is_eligible(body_obj, self.gateway.cfg)
        if not eligible:
            return elig_reason, None, 0

        try:
            name, why = self.gateway.scheduler.current(self.gateway.is_account_available)
        except Exception as exc:
            _log_redacted_exception("Unexpected error in scheduler.current: %s", runner.redact(str(exc)))
            return "error", None, 0

        if name is None:
            return why, None, 0

        chosen = self.gateway.accounts_by_name.get(name)
        if chosen is None:
            log.error("scheduler returned unknown account %r", name)
            return "unknown_account", None, 0

        acquired = False
        acq_reason = "error"
        wait_t0 = time.monotonic()
        max_wait = max(0.0, float(self.gateway.cfg.queue_wait_s)) if wait_reasons else 0.0
        slept = False

        while True:
            try:
                acquired, acq_reason = chosen.policy.try_acquire()
            except Exception as exc:
                _log_redacted_exception(
                    "Unexpected error in policy.try_acquire account=%s: %s",
                    chosen.name,
                    runner.redact(str(exc)),
                )
                acquired = False
                acq_reason = "error"
                break

            if acquired:
                break

            if acq_reason not in wait_reasons:
                break

            if max_wait <= 0.0:
                break

            waited = time.monotonic() - wait_t0
            if waited >= max_wait:
                acq_reason = f"{acq_reason}_timeout"
                break

            sleep_for = min(0.25, max_wait - waited)
            if sleep_for > 0:
                slept = True
                if self.gateway._stop_event.wait(sleep_for):
                    acq_reason = f"{acq_reason}_timeout"
                    break

        waited_ms = int(round((time.monotonic() - wait_t0) * 1000)) if slept else 0

        if not acquired:
            return acq_reason, chosen.name, waited_ms

        workdir: Path | None = None
        released = False
        outcome = "error"
        tokens_in = 0
        tokens_out = 0
        duration_s = 0.0
        error_text = ""
        result: runner.AgyResult | None = None

        try:
            work_root = Path(self.gateway.cfg.work_dir)
            work_root.mkdir(parents=True, exist_ok=True)
            workdir = Path(tempfile.mkdtemp(dir=str(work_root)))
            job = translate.build_job(body_obj, workdir)
            result = runner.run_agy(job, workdir, self.gateway.cfg, chosen.home)
            outcome = result.outcome
            tokens_in = result.input_tokens
            tokens_out = result.output_tokens
            duration_s = result.duration_s
            error_text = result.error_text
        except Exception as exc:
            _log_redacted_exception(
                "Unexpected error in agy path account=%s: %s",
                chosen.name,
                runner.redact(str(exc)),
            )
            outcome = "error"
            error_text = runner.redact(str(exc))[:500]
            result = None
        finally:
            if not released:
                released = True
                try:
                    chosen.policy.release(
                        outcome,
                        tokens=tokens_in + tokens_out,
                        duration_s=duration_s,
                        error_text=error_text,
                    )
                except Exception as rel_exc:
                    _log_redacted_exception(
                        "Unexpected error in policy.release account=%s: %s",
                        chosen.name,
                        runner.redact(str(rel_exc)),
                    )
            if workdir is not None:
                shutil.rmtree(workdir, ignore_errors=True)

        if result is not None and result.ok:
            total_tokens = tokens_in + tokens_out
            resp_payload = {
                "id": f"agygw-{uuid.uuid4().hex}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": f"agy/{self.gateway.cfg.model}",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": result.text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": tokens_in,
                    "completion_tokens": tokens_out,
                    "total_tokens": total_tokens,
                },
            }
            duration_ms = int(round((time.monotonic() - t0) * 1000))
            self.gateway.append_log(
                path=path,
                engine="agy",
                reason="ok",
                account=chosen.name,
                model=req_model,
                images=img_count,
                duration_ms=duration_ms,
                status=200,
                tokens=total_tokens,
                waited_ms=waited_ms,
            )
            self._send_json(200, resp_payload, engine="agy")
            return "served", chosen.name, waited_ms

        return outcome, chosen.name, waited_ms

    def _handle_any(self, method: str) -> None:
        t0 = time.monotonic()
        raw_path, _, query = self.path.partition("?")
        path = raw_path or "/"

        if method == "GET" and path in ("/status", "/health"):
            self._handle_local_get(path, t0=t0)
            return

        try:
            body_bytes, too_large = self._read_body()
        except ValueError as exc:
            log.warning("Invalid request body on %s %s: %s", method, path, runner.redact(str(exc)))
            if method == "POST" and path == "/v1/chat/completions" and _is_agy_only_header(self.headers):
                if not self.gateway.is_allowed_auth(self.headers.get("Authorization")):
                    self._send_strict_error(path, "unauthorized_key", t0=t0)
                else:
                    self._send_strict_error(path, "invalid_request_body", t0=t0)
                return
            self._send_json(400, {"error": "invalid request body"})
            return

        if method == "POST" and path == "/v1/chat/completions":
            self._handle_chat_completions(path, query, body_bytes, too_large, t0=t0)
            return

        self._forward_and_send(
            method,
            path,
            query,
            body_bytes,
            t0=t0,
            reason="",
            account=None,
            model="",
            images=0,
        )

    def do_GET(self) -> None:
        self._handle_any("GET")

    def do_POST(self) -> None:
        self._handle_any("POST")

    def do_PUT(self) -> None:
        self._handle_any("PUT")

    def do_PATCH(self) -> None:
        self._handle_any("PATCH")

    def do_DELETE(self) -> None:
        self._handle_any("DELETE")

    def do_OPTIONS(self) -> None:
        self._handle_any("OPTIONS")

    def do_HEAD(self) -> None:
        self._handle_any("HEAD")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    cfg = ServerConfig.from_env()

    p_cls = Policy
    pc_cls = PolicyConfig
    if p_cls is None or pc_cls is None:
        from policy import Policy as p_cls, PolicyConfig as pc_cls  # type: ignore[no-redef]

    s_cls = SessionScheduler
    sc_cls = SessionConfig
    if s_cls is None or sc_cls is None:
        from sessions import SessionScheduler as s_cls, SessionConfig as sc_cls  # type: ignore[no-redef]

    p_cfg = pc_cls.from_env()
    entries = [
        AccountEntry(
            name=name,
            home=home,
            policy=p_cls(p_cfg, os.path.join(cfg.state_dir, f"{name}.json")),
        )
        for name, home in cfg.accounts
    ]
    sessions_state_path = (
        os.environ.get("AGY_SESSIONS_STATE_PATH", _DEFAULT_SESSIONS_STATE_PATH).strip()
        or _DEFAULT_SESSIONS_STATE_PATH
    )
    scheduler = s_cls(
        sc_cls.from_env(),
        [name for name, _ in cfg.accounts],
        sessions_state_path,
    )
    srv = GatewayServer(cfg, entries, scheduler)
    srv.start(maintenance=True)


if __name__ == "__main__":
    main()
