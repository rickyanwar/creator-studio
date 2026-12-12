"""Tests for server.py and forward.py using real ThreadingHTTPServers."""

from __future__ import annotations

import http.client
import io
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import forward
import runner
import server
from server import AccountEntry, GatewayServer, ServerConfig, parse_accounts


class FakePolicy:
    """Thread-safe stub implementing PLAN.md's Policy interface."""

    def __init__(
        self,
        acquire_result: tuple[bool, str] = (True, "ok"),
        availability_result: tuple[bool, str] | None = None,
        acquire_sequence: list[tuple[bool, str]] | None = None,
    ):
        self.acquire_result = acquire_result
        self.acquire_sequence = list(acquire_sequence) if acquire_sequence else None
        self.availability_result = availability_result if availability_result is not None else acquire_result
        self.acquire_calls = 0
        self.availability_calls = 0
        self.releases: list[dict[str, Any]] = []
        self.quota_updates: list[Any] = []
        self.raise_on_acquire = False

    def availability(self) -> tuple[bool, str]:
        self.availability_calls += 1
        return self.availability_result

    def try_acquire(self) -> tuple[bool, str]:
        self.acquire_calls += 1
        if self.raise_on_acquire:
            raise RuntimeError("boom in try_acquire")
        if self.acquire_sequence:
            if len(self.acquire_sequence) > 1:
                return self.acquire_sequence.pop(0)
            return self.acquire_sequence[0]
        return self.acquire_result

    def release(
        self,
        outcome: str,
        *,
        tokens: int = 0,
        duration_s: float = 0.0,
        error_text: str = "",
    ) -> None:
        self.releases.append(
            {
                "outcome": outcome,
                "tokens": tokens,
                "duration_s": duration_s,
                "error_text": error_text,
            }
        )

    def update_quota(self, snap: Any) -> None:
        self.quota_updates.append(snap)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "banned": False,
            "would_refuse": self.acquire_result[1] if not self.acquire_result[0] else "ok",
            "in_flight": 0,
        }


class FakeScheduler:
    """Stub implementing SessionScheduler.current(available) and status()."""

    def __init__(
        self,
        result: tuple[str | None, str] = ("app1", "agy_block"),
        *,
        probe_accounts: list[str] | None = None,
    ):
        self.result = result
        self.probe_accounts = probe_accounts
        self.calls: list[dict[str, Any]] = []

    def current(self, available) -> tuple[str | None, str]:
        probed: dict[str, bool] = {}
        for acct in self.probe_accounts or []:
            probed[acct] = bool(available(acct))
        self.calls.append({"probed": probed})
        return self.result

    def status(self) -> dict[str, Any]:
        acct, why = self.result
        return {
            "block": {"kind": "agy" if acct else "codex", "account": acct, "why": why},
            "accounts": {},
        }


class _FakeUpstreamHandler(BaseHTTPRequestHandler):
    def __init__(self, recorder: list[dict[str, Any]], *args: Any, **kwargs: Any):
        self.recorder = recorder
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _handle(self, method: str) -> None:
        raw_len = self.headers.get("Content-Length")
        length = int(raw_len) if raw_len else 0
        body = self.rfile.read(length) if length > 0 else b""
        self.recorder.append(
            {
                "method": method,
                "path": self.path,
                "headers": {k: v for k, v in self.headers.items()},
                "body": body,
            }
        )
        if self.path == "/v1/error":
            out = json.dumps({"error": {"message": "upstream err"}}).encode("utf-8")
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if self.path == "/v1/redirect":
            out = b"redirecting"
            self.send_response(302)
            self.send_header("Location", "/v1/redirect-target")
            self.send_header("X-Redirect-Flag", "kept")
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if self.path == "/v1/hop-resp":
            out = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Connection", "X-Resp-Hop, X-Resp-Two")
            self.send_header("Keep-Alive", "timeout=5, max=100")
            self.send_header("Proxy-Authenticate", "Basic realm=\"p\"")
            self.send_header("Proxy-Authorization", "Basic abc")
            self.send_header("TE", "trailers")
            self.send_header("Trailer", "X-End")
            self.send_header("Upgrade", "h2c")
            self.send_header("X-Resp-Hop", "drop-1")
            self.send_header("X-Resp-Two", "drop-2")
            self.send_header("X-Keep-Resp", "preserved")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return

        if method == "GET" and self.path.startswith("/v1/models"):
            out = json.dumps({"data": [{"id": "ag/gemini-3.8-flash"}]}).encode("utf-8")
        else:
            out = json.dumps(
                {
                    "id": "upstream-1",
                    "object": "chat.completion",
                    "model": "9router/flash",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "from-9router"}}],
                }
            ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Upstream-Seen", "yes")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


class _UpstreamFixture:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        handler = partial(_FakeUpstreamHandler, self.requests)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = int(self._httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _http_call(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), dict(exc.headers.items()), exc.read()
        finally:
            exc.close()


def _make_cfg(
    tmp_path,
    upstream_url: str,
    accounts: list[tuple[str, str]] | None = None,
    *,
    queue_wait_s: float = 12.0,
    upstream_first_models: tuple[str, ...] = (),
) -> ServerConfig:
    if accounts is None:
        accounts = [("app1", str(tmp_path / "homes" / "app1"))]
    return ServerConfig(
        bind="127.0.0.1",
        port=0,
        upstream_base=upstream_url,
        allowed_keys=("secret-key-1", "secret-key-2"),
        agy_bin="/usr/local/bin/agy",
        state_dir=str(tmp_path / "state"),
        accounts=accounts,
        model="gemini-4-hydrogen-low",
        timeout_s=45,
        queue_wait_s=queue_wait_s,
        max_images=6,
        max_body_bytes=5000,
        forward_models=("cx/gpt-6-luna",),
        upstream_first_models=upstream_first_models,
        work_dir=str(tmp_path / "work"),
        log_path=str(tmp_path / "logs" / "requests.jsonl"),
        usage_refresh_s=300.0,
        conv_clean_every_s=1800.0,
    )


@pytest.fixture()
def env_setup(tmp_path):
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url)
    policy = FakePolicy()
    scheduler = FakeScheduler(("app1", "agy_block"), probe_accounts=["app1"])
    gw = GatewayServer(cfg, {"app1": policy}, scheduler)
    gw.start_background(maintenance=False)
    try:
        yield gw, cfg, policy, scheduler, upstream
    finally:
        gw.shutdown()
        upstream.close()


def test_eligible_and_acquired_runs_agy_and_releases_once(env_setup, monkeypatch):
    gw, cfg, policy, scheduler, upstream = env_setup
    seen_workdirs: list[Path] = []
    seen_homes: list[str] = []

    def fake_run_agy(job, workdir, c, home):
        seen_workdirs.append(Path(workdir))
        seen_homes.append(str(home))
        assert Path(workdir).exists()
        assert "SECRET_PROMPT_MARKER" in job.prompt
        return runner.AgyResult(
            ok=True,
            text="Gateway answer",
            outcome="ok",
            input_tokens=120,
            output_tokens=30,
            duration_s=1.4,
            error_text="",
        )

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)

    payload = {
        "model": "ag/gemini-3.8-flash",
        "messages": [{"role": "user", "content": "SECRET_PROMPT_MARKER hello"}],
    }
    raw_body = json.dumps(payload).encode("utf-8")
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "agy"
    data = json.loads(resp_body)
    assert data["id"].startswith("agygw-")
    assert data["object"] == "chat.completion"
    assert isinstance(data["created"], int)
    assert data["model"] == "agy/gemini-4-hydrogen-low"
    assert data["choices"] == [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "Gateway answer"},
            "finish_reason": "stop",
        }
    ]
    assert data["usage"] == {
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "total_tokens": 150,
    }
    assert scheduler.calls == [{"probed": {"app1": True}}]
    assert seen_homes == [cfg.accounts[0][1]]
    assert policy.acquire_calls == 1
    assert len(policy.releases) == 1
    assert policy.releases[0] == {
        "outcome": "ok",
        "tokens": 150,
        "duration_s": 1.4,
        "error_text": "",
    }
    assert upstream.requests == []
    assert len(seen_workdirs) == 1
    assert not seen_workdirs[0].exists()

    log_lines = Path(cfg.log_path).read_text(encoding="utf-8").splitlines()
    assert len(log_lines) == 1
    entry = json.loads(log_lines[0])
    assert entry["path"] == "/v1/chat/completions"
    assert entry["engine"] == "agy"
    assert entry["reason"] == "ok"
    assert entry["account"] == "app1"
    assert entry["model"] == "ag/gemini-3.8-flash"
    assert entry["images"] == 0
    assert entry["status"] == 200
    assert entry["tokens"] == 150
    assert entry["waited_ms"] == 0
    assert "Authorization" not in log_lines[0]
    assert "secret-key-1" not in log_lines[0]
    assert "SECRET_PROMPT_MARKER" not in log_lines[0]


def test_scheduler_picks_app2_runs_with_app2_home_and_releases_on_app2(tmp_path, monkeypatch):
    upstream = _UpstreamFixture()
    home1 = str(tmp_path / "homes" / "app1")
    home2 = str(tmp_path / "homes" / "app2")
    cfg = _make_cfg(tmp_path, upstream.base_url, [("app1", home1), ("app2", home2)])
    p1 = FakePolicy()
    p2 = FakePolicy()
    scheduler = FakeScheduler(("app2", "agy_block"), probe_accounts=["app1", "app2"])
    gw = GatewayServer(cfg, {"app1": p1, "app2": p2}, scheduler)
    gw.start_background(maintenance=False)

    seen_homes: list[str] = []

    def fake_run_agy(job, workdir, c, home):
        seen_homes.append(str(home))
        return runner.AgyResult(
            ok=True,
            text="From app2",
            outcome="ok",
            input_tokens=40,
            output_tokens=10,
            duration_s=0.9,
            error_text="",
        )

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)
    try:
        raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=raw_body,
        )

        assert status == 200
        assert headers.get("X-Engine") == "agy"
        assert json.loads(resp_body)["choices"][0]["message"]["content"] == "From app2"
        assert seen_homes == [home2]
        assert p1.acquire_calls == 0
        assert p1.releases == []
        assert p2.acquire_calls == 1
        assert len(p2.releases) == 1
        assert p2.releases[0]["outcome"] == "ok"
        assert upstream.requests == []

        entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
        assert entry["account"] == "app2"
        assert entry["engine"] == "agy"
    finally:
        gw.shutdown()
        upstream.close()


def test_scheduler_returns_none_codex_block_forwards_with_codex_block_reason(tmp_path):
    upstream = _UpstreamFixture()
    cfg = _make_cfg(
        tmp_path,
        upstream.base_url,
        [("app1", str(tmp_path / "h1")), ("app2", str(tmp_path / "h2"))],
    )
    p1 = FakePolicy()
    p2 = FakePolicy()
    scheduler = FakeScheduler((None, "codex_block"))
    gw = GatewayServer(cfg, {"app1": p1, "app2": p2}, scheduler)
    gw.start_background(maintenance=False)
    try:
        raw_body = b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}'
        status, headers, _ = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=raw_body,
        )

        assert status == 200
        assert headers.get("X-Engine") == "9router"
        assert p1.acquire_calls == 0
        assert p2.acquire_calls == 0
        assert len(upstream.requests) == 1
        assert upstream.requests[0]["body"] == raw_body

        entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
        assert entry["engine"] == "9router"
        assert entry["reason"] == "codex_block"
        assert entry["account"] is None
    finally:
        gw.shutdown()
        upstream.close()


def test_scheduler_picks_app1_refuses_break_forwards_without_trying_app2(tmp_path):
    upstream = _UpstreamFixture()
    cfg = _make_cfg(
        tmp_path,
        upstream.base_url,
        [("app1", str(tmp_path / "h1")), ("app2", str(tmp_path / "h2"))],
    )
    p1 = FakePolicy(acquire_result=(False, "break"), availability_result=(True, "ok"))
    p2 = FakePolicy(acquire_result=(True, "ok"))
    scheduler = FakeScheduler(("app1", "agy_block"))
    gw = GatewayServer(cfg, {"app1": p1, "app2": p2}, scheduler)
    gw.start_background(maintenance=False)
    try:
        raw_body = b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}'
        t0 = time.monotonic()
        status, headers, _ = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=raw_body,
        )
        elapsed = time.monotonic() - t0

        assert status == 200
        assert headers.get("X-Engine") == "9router"
        assert elapsed < 0.25
        assert p1.acquire_calls == 1
        assert p2.acquire_calls == 0
        assert len(upstream.requests) == 1
        assert upstream.requests[0]["body"] == raw_body

        entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
        assert entry["engine"] == "9router"
        assert entry["reason"] == "break"
        assert entry["account"] == "app1"
        assert entry["waited_ms"] == 0
    finally:
        gw.shutdown()
        upstream.close()


def test_queue_wait_gap_twice_then_accepts(tmp_path, monkeypatch):
    upstream = _UpstreamFixture()
    home1 = str(tmp_path / "h1")
    home2 = str(tmp_path / "h2")
    cfg = _make_cfg(tmp_path, upstream.base_url, [("app1", home1), ("app2", home2)], queue_wait_s=5.0)
    p1 = FakePolicy(
        availability_result=(True, "ok"),
        acquire_sequence=[(False, "gap"), (False, "gap"), (True, "ok")],
    )
    p2 = FakePolicy(acquire_result=(True, "ok"))
    scheduler = FakeScheduler(("app1", "agy_block"))
    gw = GatewayServer(cfg, {"app1": p1, "app2": p2}, scheduler)
    gw.start_background(maintenance=False)

    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text=f"ok:{home}",
            outcome="ok",
            input_tokens=10,
            output_tokens=5,
            duration_s=0.2,
            error_text="",
        ),
    )

    try:
        raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=raw_body,
        )

        assert status == 200
        assert headers.get("X-Engine") == "agy"
        assert json.loads(resp_body)["choices"][0]["message"]["content"] == f"ok:{home1}"
        assert len(scheduler.calls) == 1
        assert p1.acquire_calls == 3
        assert p2.acquire_calls == 0
        assert len(p1.releases) == 1
        assert upstream.requests == []

        entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
        assert entry["engine"] == "agy"
        assert entry["reason"] == "ok"
        assert entry["account"] == "app1"
        assert isinstance(entry["waited_ms"], int)
        assert entry["waited_ms"] > 0
    finally:
        gw.shutdown()
        upstream.close()


def test_queue_wait_busy_timeout_forwards(tmp_path):
    upstream = _UpstreamFixture()
    cfg = _make_cfg(
        tmp_path,
        upstream.base_url,
        [("app1", str(tmp_path / "h1")), ("app2", str(tmp_path / "h2"))],
        queue_wait_s=0.5,
    )
    p1 = FakePolicy(acquire_result=(False, "busy"), availability_result=(True, "ok"))
    p2 = FakePolicy(acquire_result=(True, "ok"))
    scheduler = FakeScheduler(("app1", "agy_block"))
    gw = GatewayServer(cfg, {"app1": p1, "app2": p2}, scheduler)
    gw.start_background(maintenance=False)
    try:
        raw_body = b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}'
        t0 = time.monotonic()
        status, headers, _ = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=raw_body,
        )
        elapsed = time.monotonic() - t0

        assert status == 200
        assert headers.get("X-Engine") == "9router"
        assert 0.45 <= elapsed <= 1.5
        assert len(scheduler.calls) == 1
        assert p1.acquire_calls >= 2
        assert p2.acquire_calls == 0
        assert len(upstream.requests) == 1
        assert upstream.requests[0]["body"] == raw_body

        entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
        assert entry["engine"] == "9router"
        assert entry["reason"] == "busy_timeout"
        assert entry["account"] == "app1"
        assert entry["waited_ms"] >= 450
    finally:
        gw.shutdown()
        upstream.close()


@pytest.mark.parametrize("bypass_val", ["1", "true", "TRUE", " True "])
def test_bypass_header_forwards_and_is_stripped(env_setup, bypass_val):
    gw, cfg, policy, scheduler, upstream = env_setup
    raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")

    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer secret-key-1",
            "Content-Type": "application/json",
            "X-Agy-Bypass": bypass_val,
        },
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert json.loads(resp_body)["choices"][0]["message"]["content"] == "from-9router"
    assert scheduler.calls == []
    assert policy.acquire_calls == 0
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body
    forwarded_keys = {k.lower() for k in upstream.requests[0]["headers"].keys()}
    assert "x-agy-bypass" not in forwarded_keys

    entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
    assert entry["engine"] == "9router"
    assert entry["reason"] == "bypass"
    assert entry["account"] is None


def test_bypass_header_zero_does_not_bypass_and_is_stripped_on_forward(env_setup):
    gw, _cfg, policy, _scheduler, upstream = env_setup
    policy.acquire_result = (False, "break")

    raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
    status, headers, _ = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer secret-key-1",
            "Content-Type": "application/json",
            "X-Agy-Bypass": "0",
        },
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert policy.acquire_calls == 1
    forwarded_keys = {k.lower() for k in upstream.requests[0]["headers"].keys()}
    assert "x-agy-bypass" not in forwarded_keys


def test_policy_refusal_forwards_byte_identical_body_and_auth(env_setup):
    gw, cfg, policy, _scheduler, upstream = env_setup
    policy.acquire_result = (False, "break")

    raw_body = b'{"model":"ag/gemini-3.8-flash",  "messages":[{"role":"user","content":"PROMPT_TXT"}]}'
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-2", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert json.loads(resp_body)["choices"][0]["message"]["content"] == "from-9router"
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body
    assert upstream.requests[0]["headers"].get("Authorization") == "Bearer secret-key-2"
    assert policy.releases == []

    log_text = Path(cfg.log_path).read_text(encoding="utf-8")
    entry = json.loads(log_text.strip())
    assert entry["engine"] == "9router"
    assert entry["reason"] == "break"
    assert entry["waited_ms"] == 0
    assert "Authorization" not in log_text
    assert "secret-key-2" not in log_text
    assert "PROMPT_TXT" not in log_text


def test_disallowed_key_on_chat_completions_forwards_to_upstream(env_setup):
    gw, _cfg, policy, _scheduler, upstream = env_setup
    raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")

    status, headers, _ = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer other-caller-key", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert policy.acquire_calls == 0
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["headers"].get("Authorization") == "Bearer other-caller-key"
    assert upstream.requests[0]["body"] == raw_body


def test_agy_failure_releases_and_forwards_original_body(env_setup, monkeypatch):
    gw, cfg, policy, _scheduler, upstream = env_setup
    seen_workdirs: list[Path] = []

    def fake_run_agy(job, workdir, c, home):
        seen_workdirs.append(Path(workdir))
        return runner.AgyResult(
            ok=False,
            text="",
            outcome="quota",
            input_tokens=5,
            output_tokens=0,
            duration_s=0.8,
            error_text="429 quota hit",
        )

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)

    raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert json.loads(resp_body)["choices"][0]["message"]["content"] == "from-9router"
    assert len(policy.releases) == 1
    assert policy.releases[0]["outcome"] == "quota"
    assert policy.releases[0]["tokens"] == 5
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body
    assert not seen_workdirs[0].exists()

    entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
    assert entry["engine"] == "9router"
    assert entry["reason"] == "quota"
    assert entry["account"] == "app1"


def test_unexpected_exception_in_agy_path_releases_error_and_forwards(env_setup, monkeypatch):
    gw, _cfg, policy, _scheduler, upstream = env_setup

    def fake_run_agy(job, workdir, c, home):
        raise RuntimeError("unexpected crash")

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)

    raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")
    status, headers, _ = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert len(policy.releases) == 1
    assert policy.releases[0]["outcome"] == "error"
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body


def test_stream_request_is_forwarded(env_setup):
    gw, _cfg, policy, _scheduler, upstream = env_setup
    raw_body = json.dumps(
        {"model": "flash", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    ).encode("utf-8")

    status, headers, _ = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert policy.acquire_calls == 0
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body


def test_get_models_and_other_paths_forwarded(env_setup):
    gw, _cfg, policy, _scheduler, upstream = env_setup
    status, headers, resp_body = _http_call(
        gw.port,
        "GET",
        "/v1/models?filter=text",
        headers={"Authorization": "Bearer secret-key-1"},
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert headers.get("X-Upstream-Seen") == "yes"
    assert json.loads(resp_body)["data"][0]["id"] == "ag/gemini-3.8-flash"
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["method"] == "GET"
    assert upstream.requests[0]["path"] == "/v1/models?filter=text"
    assert policy.acquire_calls == 0


def test_body_over_max_bytes_forwarded_without_parsing(env_setup):
    gw, cfg, policy, _scheduler, upstream = env_setup
    raw_body = b"{" + b"x" * 6000
    status, headers, _ = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert policy.acquire_calls == 0
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body
    entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
    assert entry["reason"] == "body_too_large"


def test_status_and_health_auth_and_sessions_shape(tmp_path):
    upstream = _UpstreamFixture()
    cfg = _make_cfg(
        tmp_path,
        upstream.base_url,
        [("app1", str(tmp_path / "h1")), ("app2", str(tmp_path / "h2"))],
    )
    p1 = FakePolicy((True, "ok"))
    p2 = FakePolicy((False, "cooldown"))
    scheduler = FakeScheduler(("app1", "agy_block"))
    gw = GatewayServer(cfg, {"app1": p1, "app2": p2}, scheduler)
    gw.start_background(maintenance=False)
    try:
        s1, _, _ = _http_call(gw.port, "GET", "/status")
        assert s1 == 401

        s2, _, _ = _http_call(gw.port, "GET", "/status", headers={"Authorization": "Bearer wrong"})
        assert s2 == 401

        s3, _, b3 = _http_call(gw.port, "GET", "/status", headers={"Authorization": "Bearer secret-key-1"})
        assert s3 == 200
        d3 = json.loads(b3)
        assert d3 == {
            "model": "gemini-4-hydrogen-low",
            "agy_only_supported": True,
            "accounts": {
                "app1": p1.status(),
                "app2": p2.status(),
            },
            "sessions": scheduler.status(),
        }

        h1, _, _ = _http_call(gw.port, "GET", "/health")
        assert h1 == 401

        h2, _, hb = _http_call(gw.port, "GET", "/health", headers={"Authorization": "Bearer secret-key-2"})
        assert h2 == 200
        assert json.loads(hb) == {"ok": True}
        assert upstream.requests == []
    finally:
        gw.shutdown()
        upstream.close()


def test_upstream_http_error_and_unreachable_502(env_setup):
    gw, _cfg, _policy, _scheduler, upstream = env_setup
    s_err, h_err, b_err = _http_call(gw.port, "GET", "/v1/error")
    assert s_err == 429
    assert h_err.get("X-Engine") == "9router"
    assert json.loads(b_err)["error"]["message"] == "upstream err"

    upstream.close()
    s_down, h_down, b_down = _http_call(gw.port, "GET", "/v1/models")
    assert s_down == 502
    assert h_down.get("X-Engine") == "9router"
    assert json.loads(b_down) == {"error": {"message": "upstream unreachable", "type": "agy_gateway"}}


def test_server_config_from_env_defaults_and_accounts_parsing(caplog):
    cfg = ServerConfig.from_env({})
    assert cfg.bind == "172.17.0.1"
    assert cfg.port == 8097
    assert cfg.upstream_base == "http://127.0.0.1:20128"
    assert cfg.allowed_keys == ()
    assert cfg.agy_bin == "/usr/local/bin/agy"
    assert cfg.state_dir == "/var/lib/agy-gateway/state"
    assert cfg.accounts == [("app1", "/opt/agy-gateway/homes/app1")]
    assert cfg.model == "gemini-4-hydrogen-low"
    assert cfg.timeout_s == 45
    assert cfg.queue_wait_s == 12.0
    assert cfg.max_images == 6
    assert cfg.max_body_bytes == 25000000
    assert cfg.forward_models == ()
    assert cfg.upstream_first_models == ()
    assert cfg.work_dir == "/var/lib/agy-gateway/work"
    assert cfg.log_path == "/var/log/agy-gateway/requests.jsonl"
    assert cfg.usage_refresh_s == 300
    assert cfg.conv_clean_every_s == 1800

    cfg_blank = ServerConfig.from_env(
        {"AGY_GW_PORT": "", "AGY_TIMEOUT_S": "  ", "AGY_QUEUE_WAIT_S": "", "AGY_ACCOUNTS": ""}
    )
    assert cfg_blank.port == 8097
    assert cfg_blank.timeout_s == 45
    assert cfg_blank.queue_wait_s == 12.0
    assert cfg_blank.accounts == []

    cfg_custom = ServerConfig.from_env({"AGY_QUEUE_WAIT_S": "0.5"})
    assert cfg_custom.queue_wait_s == 0.5

    with caplog.at_level(logging.ERROR):
        parsed = parse_accounts(
            " app1:/opt/h1 , , bad name:/opt/bad, app-2_ok:/opt/h2, missingcolon, emptyhome:, too$bad:/x, "
            + ("x" * 41)
            + ":/long"
        )
    assert parsed == [("app1", "/opt/h1"), ("app-2_ok", "/opt/h2")]
    assert any("bad name" in rec.message for rec in caplog.records)


def test_refresh_all_usage_and_clean_all_conversations(monkeypatch):
    cfg = ServerConfig.from_env({})
    p1 = FakePolicy()
    p2 = FakePolicy()
    accounts = [
        AccountEntry(name="app1", home="/tmp/h1", policy=p1),
        AccountEntry(name="app2", home="/tmp/h2", policy=p2),
    ]
    fetched_homes: list[str] = []
    cleaned_homes: list[str] = []

    monkeypatch.setattr(
        runner,
        "fetch_usage",
        lambda _cfg, home: (fetched_homes.append(str(home)) or "Weekly\t90%\t2026-12-15T05:11:32Z\n"),
    )
    monkeypatch.setattr(
        runner,
        "clean_conversations",
        lambda _cfg, home: cleaned_homes.append(str(home)),
    )
    monkeypatch.setattr(
        server,
        "quota",
        type("Q", (), {"parse_usage": staticmethod(lambda txt, *, now: {"txt": txt, "now": now})})(),
    )

    server.refresh_all_usage(accounts, cfg, pause_range=(0.0, 0.0))
    server.clean_all_conversations(accounts, cfg, pause_range=(0.0, 0.0))

    assert fetched_homes == ["/tmp/h1", "/tmp/h2"]
    assert cleaned_homes == ["/tmp/h1", "/tmp/h2"]
    assert len(p1.quota_updates) == 1
    assert len(p2.quota_updates) == 1


def test_invalid_json_and_accept_encoding_stripped_on_forward(env_setup):
    gw, cfg, policy, _scheduler, upstream = env_setup
    raw_body = b"{not-valid-json"

    status, headers, _ = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer secret-key-1",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip, deflate",
        },
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert policy.acquire_calls == 0
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body
    # Client's "gzip, deflate" must be stripped (urllib only sends "identity" when absent).
    assert upstream.requests[0]["headers"].get("Accept-Encoding") in (None, "identity")
    assert upstream.requests[0]["headers"].get("Host") == f"127.0.0.1:{upstream.port}"
    entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
    assert entry["reason"] == "invalid_json"
    assert entry["account"] is None


@pytest.mark.parametrize(
    "exc_to_raise",
    [
        http.client.IncompleteRead(b"partial"),
        TimeoutError("timed out reading error body"),
        socket.timeout("socket read timed out"),
        OSError("connection reset"),
    ],
)
def test_forward_http_error_read_failure_returns_502(monkeypatch, exc_to_raise):
    class FakeHTTPError(urllib.error.HTTPError):
        def __init__(self):
            super().__init__("http://127.0.0.1:20128/v1/chat/completions", 500, "err", {}, None)
            self.closed = False

        def read(self, amt=None):
            raise exc_to_raise

        def close(self):
            self.closed = True
            super().close()

    fake_exc = FakeHTTPError()

    def fake_open(_req, timeout=None):
        raise fake_exc

    monkeypatch.setattr(forward._OPENER, "open", fake_open)
    cfg = SimpleNamespace(upstream_base="http://127.0.0.1:20128")
    status, headers, body = forward.forward("POST", "/v1/chat/completions", "", {}, b"{}", cfg)

    assert status == 502
    assert headers == [("Content-Type", "application/json")]
    assert body == forward._BAD_GATEWAY_BODY
    assert fake_exc.closed is True


def test_hop_by_hop_headers_dropped_on_request_and_response(env_setup):
    gw, _cfg, _policy, _scheduler, upstream = env_setup
    conn = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
    try:
        conn.request(
            "GET",
            "/v1/hop-resp",
            headers={
                "Connection": "X-Custom-Hop, X-Second-Hop",
                "Keep-Alive": "timeout=10",
                "Proxy-Authenticate": "Basic",
                "Proxy-Authorization": "Basic secret",
                "TE": "trailers",
                "Trailer": "X-Check",
                "Upgrade": "websocket",
                "X-Custom-Hop": "secret-1",
                "X-Second-Hop": "secret-2",
                "X-Agy-Bypass": "1",
                "X-Agy-Only": "0",
                "Accept-Encoding": "gzip",
                "X-Keep-Req": "ok",
            },
        )
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()

    assert resp.status == 200
    assert json.loads(resp_body) == {"ok": True}
    assert resp_headers.get("x-engine") == "9router"
    assert resp_headers.get("x-keep-resp") == "preserved"
    for dropped in (
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-resp-hop",
        "x-resp-two",
    ):
        assert dropped not in resp_headers

    assert len(upstream.requests) == 1
    up_headers = {k.lower(): v for k, v in upstream.requests[0]["headers"].items()}
    assert up_headers.get("x-keep-req") == "ok"
    for dropped_req in (
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-custom-hop",
        "x-second-hop",
        "x-agy-bypass",
        "x-agy-only",
    ):
        assert dropped_req not in up_headers


def _raw_http_exchange(port: int, raw_request: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(raw_request)
        chunks = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw_resp = b"".join(chunks)
    head, _, body = raw_resp.partition(b"\r\n\r\n")
    lines = head.decode("latin1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    hdrs: dict[str, str] = {}
    for line in lines[1:]:
        k, _, v = line.partition(":")
        hdrs[k.lower()] = v.strip()
    return status, hdrs, body


def _encode_chunked(chunks: list[bytes], *, ext: bool = False, trailer: bool = False) -> bytes:
    parts = []
    for idx, chunk in enumerate(chunks):
        size_line = f"{len(chunk):x}"
        if ext and idx == 0:
            size_line += ";ext=1"
        parts.append(size_line.encode("ascii") + b"\r\n" + chunk + b"\r\n")
    parts.append(b"0\r\n")
    if trailer:
        parts.append(b"X-Trailer: done\r\n")
    parts.append(b"\r\n")
    return b"".join(parts)


def test_chunked_request_decoded_and_respects_max_body_bytes(env_setup, monkeypatch):
    gw, cfg, policy, _scheduler, upstream = env_setup
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text="chunked ok",
            outcome="ok",
            input_tokens=12,
            output_tokens=4,
            duration_s=0.3,
            error_text="",
        ),
    )

    payload = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "chunked hi"}]}).encode("utf-8")
    chunked_body = _encode_chunked([payload[:15], payload[15:]], ext=True, trailer=True)
    req = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: 127.0.0.1\r\n"
        b"Authorization: Bearer secret-key-1\r\n"
        b"Content-Type: application/json\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"Connection: close\r\n"
        b"\r\n"
        + chunked_body
    )
    status, hdrs, body = _raw_http_exchange(gw.port, req)
    assert status == 200
    assert hdrs.get("x-engine") == "agy"
    assert json.loads(body)["choices"][0]["message"]["content"] == "chunked ok"
    assert policy.acquire_calls == 1
    assert upstream.requests == []

    # Oversized chunked request must be detected via AGY_MAX_BODY_BYTES and forwarded.
    big_payload = b'{"model":"flash","messages":[{"role":"user","content":"' + (b"x" * 6000) + b'"}]}'
    big_chunked = _encode_chunked([big_payload[:2500], big_payload[2500:]])
    big_req = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: 127.0.0.1\r\n"
        b"Authorization: Bearer secret-key-1\r\n"
        b"Content-Type: application/json\r\n"
        b"Transfer-Encoding: chunked\r\n"
        b"Connection: close\r\n"
        b"\r\n"
        + big_chunked
    )
    s2, h2, _ = _raw_http_exchange(gw.port, big_req)
    assert s2 == 200
    assert h2.get("x-engine") == "9router"
    assert policy.acquire_calls == 1
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == big_payload
    up_hdrs = {k.lower() for k in upstream.requests[0]["headers"].keys()}
    assert "transfer-encoding" not in up_hdrs

    log_lines = [json.loads(line) for line in Path(cfg.log_path).read_text(encoding="utf-8").splitlines()]
    assert log_lines[-1]["reason"] == "body_too_large"


def test_double_slash_path_preserved_and_handler_timeout_set(env_setup, monkeypatch):
    gw, _cfg, _policy, _scheduler, _upstream = env_setup
    assert server._RequestHandler.timeout == 120

    s1, s2 = socket.socketpair()
    try:
        sock_handler = server._RequestHandler.__new__(server._RequestHandler)
        sock_handler.request = s1
        sock_handler.rbufsize = -1
        sock_handler.wbufsize = 0
        sock_handler.disable_nagle_algorithm = False
        sock_handler.setup()
        assert s1.gettimeout() == 120.0
    finally:
        s1.close()
        s2.close()

    forwarded: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        forward,
        "forward",
        lambda method, path, query, headers, body, cfg: (
            forwarded.append((method, path, query)) or (200, [], b"ok")
        ),
    )

    h = server._RequestHandler.__new__(server._RequestHandler)
    h.gateway = gw
    h.path = "//v1/models?filter=text"
    h.headers = http.client.HTTPMessage()
    h.rfile = io.BytesIO(b"")
    h.wfile = io.BytesIO()
    monkeypatch.setattr(h, "_send_bytes", lambda *a, **kw: None)

    h._handle_any("GET")

    assert forwarded == [("GET", "//v1/models", "filter=text")]


def test_upstream_redirect_not_followed_and_returned_as_is(env_setup):
    gw, _cfg, _policy, _scheduler, upstream = env_setup
    conn = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
    try:
        conn.request("GET", "/v1/redirect")
        resp = conn.getresponse()
        body = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()

    assert resp.status == 302
    assert hdrs.get("location") == "/v1/redirect-target"
    assert hdrs.get("x-redirect-flag") == "kept"
    assert hdrs.get("x-engine") == "9router"
    assert body == b"redirecting"
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["path"] == "/v1/redirect"


@pytest.mark.parametrize("queue_wait_s", [0.0, -1.0])
@pytest.mark.parametrize("refusal_reason", ["gap", "busy"])
def test_zero_or_negative_queue_wait_logs_plain_reason(tmp_path, queue_wait_s, refusal_reason):
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url, queue_wait_s=queue_wait_s)
    policy = FakePolicy(acquire_result=(False, refusal_reason), availability_result=(True, "ok"))
    scheduler = FakeScheduler(("app1", "agy_block"))
    gw = GatewayServer(cfg, {"app1": policy}, scheduler)
    gw.start_background(maintenance=False)
    try:
        raw_body = b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}'
        status, headers, _ = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=raw_body,
        )
        assert status == 200
        assert headers.get("X-Engine") == "9router"
        assert policy.acquire_calls == 1
        entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
        assert entry["reason"] == refusal_reason
        assert entry["waited_ms"] == 0
    finally:
        gw.shutdown()
        upstream.close()


def test_server_redacts_secrets_in_exception_logs_and_release(env_setup, monkeypatch, caplog):
    gw, _cfg, policy, _scheduler, _upstream = env_setup

    def fake_run_agy(job, workdir, c, home):
        raise RuntimeError("boom with Bearer super-secret-bearer and key sk-proj-VerySecret123")

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)
    raw_body = json.dumps({"model": "flash", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8")

    with caplog.at_level(logging.ERROR):
        status, headers, _ = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=raw_body,
        )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert len(policy.releases) == 1
    err_txt = policy.releases[0]["error_text"]
    assert "super-secret-bearer" not in err_txt
    assert "sk-proj-VerySecret123" not in err_txt
    assert "<redacted>" in err_txt
    assert "super-secret-bearer" not in caplog.text
    assert "sk-proj-VerySecret123" not in caplog.text
    assert "<redacted>" in caplog.text


def test_broken_base64_image_forwarded_as_bad_image_without_account_error(env_setup):
    gw, cfg, policy, _scheduler, upstream = env_setup
    raw_body = json.dumps(
        {
            "model": "flash",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "check"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,"}},
                    ],
                }
            ],
        }
    ).encode("utf-8")

    status, headers, _ = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
        body=raw_body,
    )

    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert policy.acquire_calls == 0
    assert policy.releases == []
    assert len(upstream.requests) == 1
    entry = json.loads(Path(cfg.log_path).read_text(encoding="utf-8").strip())
    assert entry["reason"] == "bad_image"


class _FixedUpstreamHandler(BaseHTTPRequestHandler):
    def __init__(
        self,
        recorder: list[dict[str, Any]],
        responses: list[tuple[int, dict[str, str], bytes]],
        *args: Any,
        **kwargs: Any,
    ):
        self.recorder = recorder
        self.responses = responses
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_POST(self) -> None:
        raw_len = self.headers.get("Content-Length")
        length = int(raw_len) if raw_len else 0
        body = self.rfile.read(length) if length > 0 else b""
        self.recorder.append(
            {
                "method": "POST",
                "path": self.path,
                "headers": {k: v for k, v in self.headers.items()},
                "body": body,
            }
        )
        idx = min(len(self.recorder) - 1, len(self.responses) - 1)
        status, resp_headers, resp_body = self.responses[idx]
        self.send_response(status)
        for k, v in resp_headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        if resp_body:
            self.wfile.write(resp_body)


class _FixedUpstreamFixture:
    def __init__(self, responses: list[tuple[int, dict[str, str], bytes]]) -> None:
        self.requests: list[dict[str, Any]] = []
        handler = partial(_FixedUpstreamHandler, self.requests, responses)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = int(self._httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _make_upstream_first_gw(
    tmp_path,
    responses: list[tuple[int, dict[str, str], bytes]],
    *,
    policy: FakePolicy | None = None,
    scheduler: FakeScheduler | None = None,
    upstream_first_models: tuple[str, ...] = ("cx/gpt-6-luna[1m]",),
):
    upstream = _FixedUpstreamFixture(responses)
    cfg = _make_cfg(
        tmp_path,
        upstream.base_url,
        upstream_first_models=upstream_first_models,
    )
    pol = policy or FakePolicy()
    sched = scheduler or FakeScheduler(("app1", "agy_block"), probe_accounts=["app1"])
    gw = GatewayServer(cfg, {"app1": pol}, sched)
    gw.start_background(maintenance=False)
    return gw, cfg, pol, sched, upstream


def _read_log_entries(cfg: ServerConfig) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(cfg.log_path).read_text(encoding="utf-8").splitlines()]


def test_upstream_first_200_returns_upstream_without_agy(tmp_path, monkeypatch):
    up_body = json.dumps(
        {
            "id": "codex-1",
            "object": "chat.completion",
            "model": "cx/gpt-6-luna[1m]",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "from-codex"}}],
        }
    ).encode("utf-8")
    gw, cfg, policy, scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(200, {"Content-Type": "application/json", "X-Codex-Trace": "t-200"}, up_body)],
    )
    agy_calls = 0

    def fail_if_called(*_args, **_kwargs):
        nonlocal agy_calls
        agy_calls += 1
        raise AssertionError("run_agy must not be called")

    monkeypatch.setattr(runner, "run_agy", fail_if_called)
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 200
        assert headers.get("X-Engine") == "9router"
        assert headers.get("X-Codex-Trace") == "t-200"
        assert resp_body == up_body
        assert agy_calls == 0
        assert scheduler.calls == []
        assert policy.acquire_calls == 0
        assert len(upstream.requests) == 1
        assert upstream.requests[0]["body"] == req_body

        entries = _read_log_entries(cfg)
        assert len(entries) == 1
        assert entries[0]["engine"] == "9router"
        assert entries[0]["reason"] == "upstream_first"
        assert entries[0]["account"] is None
        assert entries[0]["model"] == "cx/gpt-6-luna[1m]"
        assert entries[0]["status"] == 200
    finally:
        gw.shutdown()
        upstream.close()


def test_upstream_first_429_falls_back_to_agy_and_returns_agy_response(tmp_path, monkeypatch):
    gw, cfg, policy, scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(429, {"Content-Type": "application/json"}, b'{"error":"rate limit"}')],
    )
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text="agy-fallback-answer",
            outcome="ok",
            input_tokens=20,
            output_tokens=10,
            duration_s=0.5,
            error_text="",
        ),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 200
        assert headers.get("X-Engine") == "agy"
        assert json.loads(resp_body)["choices"][0]["message"]["content"] == "agy-fallback-answer"
        assert len(upstream.requests) == 1
        assert len(scheduler.calls) == 1
        assert policy.acquire_calls == 1
        assert len(policy.releases) == 1
        assert policy.releases[0]["outcome"] == "ok"

        entries = _read_log_entries(cfg)
        assert len(entries) == 2
        assert entries[0]["engine"] == "9router"
        assert entries[0]["reason"] == "upstream_failed_429"
        assert entries[0]["status"] == 429
        assert entries[0]["account"] is None
        assert entries[1]["engine"] == "agy"
        assert entries[1]["reason"] == "ok"
        assert entries[1]["status"] == 200
        assert entries[1]["account"] == "app1"
    finally:
        gw.shutdown()
        upstream.close()


@pytest.mark.parametrize(
    ("up_status", "up_body"),
    [
        (400, b'{"error":"quota exceeded"}'),
        (400, b'{"error":"rate limit"}'),
        (403, b'{"error":"RATE_LIMIT hit"}'),
        (422, b'{"error":"capacity exhausted"}'),
        (404, b'{"error":"Usage Limit exceeded"}'),
        (413, b'{"error":"limit reached"}'),
        (401, b'{"error":"No active credentials"}'),
        (400, b'{"error":"insufficient quota"}'),
        (400, b'\xff\xfeQuota Exceeded'),
        (400, b'{"detail":"The \'gpt-6.2-sol\' model is not supported when using Codex with a ChatGPT account.","error":{"code":"model_not_found"}}'),
        (503, b'{"error":"No available accounts"}'),
        (404, b'{"error":"provider unavailable"}'),
    ],
)
def test_upstream_first_quota_like_client_errors_fall_back_to_agy(tmp_path, monkeypatch, up_status, up_body):
    gw, cfg, policy, _scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(up_status, {"Content-Type": "application/json"}, up_body)],
    )
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text="recovered-by-agy",
            outcome="ok",
            input_tokens=15,
            output_tokens=5,
            duration_s=0.4,
            error_text="",
        ),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 200
        assert headers.get("X-Engine") == "agy"
        assert json.loads(resp_body)["choices"][0]["message"]["content"] == "recovered-by-agy"
        assert len(upstream.requests) == 1
        assert policy.acquire_calls == 1

        entries = _read_log_entries(cfg)
        assert [e["reason"] for e in entries] == [f"upstream_failed_{up_status}", "ok"]
    finally:
        gw.shutdown()
        upstream.close()


@pytest.mark.parametrize(
    ("up_status", "up_body"),
    [
        (400, b'{"error":"bad request"}'),
        (401, b'{"error":"invalid api key"}'),
        (403, b'{"error":"forbidden"}'),
        (404, b'{"error":"model not found"}'),
        (413, b'{"error":"payload too large"}'),
        (422, b'{"error":"unprocessable entity"}'),
    ],
)
def test_upstream_first_non_quota_client_errors_return_upstream_without_agy(
    tmp_path, monkeypatch, up_status, up_body
):
    gw, cfg, policy, scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(up_status, {"Content-Type": "application/json"}, up_body)],
    )
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("run_agy must not be called")),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == up_status
        assert headers.get("X-Engine") == "9router"
        assert resp_body == up_body
        assert len(upstream.requests) == 1
        assert scheduler.calls == []
        assert policy.acquire_calls == 0

        entries = _read_log_entries(cfg)
        assert len(entries) == 1
        assert entries[0]["engine"] == "9router"
        assert entries[0]["reason"] == "upstream_first"
        assert entries[0]["status"] == up_status
    finally:
        gw.shutdown()
        upstream.close()


def test_upstream_first_503_and_agy_not_eligible_returns_original_503_once(tmp_path, monkeypatch):
    orig_body = b'{"error":"service unavailable"}'
    gw, cfg, policy, scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(503, {"Content-Type": "application/json", "X-Orig-Header": "kept-503"}, orig_body)],
    )
    forward_calls = 0
    real_forward = forward.forward

    def spy_forward(*args, **kwargs):
        nonlocal forward_calls
        forward_calls += 1
        return real_forward(*args, **kwargs)

    monkeypatch.setattr(forward, "forward", spy_forward)
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 503
        assert headers.get("X-Engine") == "9router"
        assert headers.get("X-Orig-Header") == "kept-503"
        assert resp_body == orig_body
        assert forward_calls == 1
        assert len(upstream.requests) == 1
        assert scheduler.calls == []
        assert policy.acquire_calls == 0

        entries = _read_log_entries(cfg)
        assert len(entries) == 2
        assert entries[0]["engine"] == "9router"
        assert entries[0]["reason"] == "upstream_failed_503"
        assert entries[0]["status"] == 503
        assert entries[1]["engine"] == "9router"
        assert entries[1]["reason"] == "upstream_first_no_agy:stream"
        assert entries[1]["account"] is None
        assert entries[1]["status"] == 503
    finally:
        gw.shutdown()
        upstream.close()


def test_upstream_first_429_and_agy_run_failure_returns_original_429_once(tmp_path, monkeypatch):
    orig_body = b'{"error":"codex quota exhausted"}'
    gw, cfg, policy, _scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(429, {"Content-Type": "application/json", "X-Retry-After": "42"}, orig_body)],
    )
    forward_calls = 0
    real_forward = forward.forward

    def spy_forward(*args, **kwargs):
        nonlocal forward_calls
        forward_calls += 1
        return real_forward(*args, **kwargs)

    monkeypatch.setattr(forward, "forward", spy_forward)
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=False,
            text="",
            outcome="quota",
            input_tokens=3,
            output_tokens=0,
            duration_s=0.4,
            error_text="agy quota",
        ),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 429
        assert headers.get("X-Engine") == "9router"
        assert headers.get("X-Retry-After") == "42"
        assert resp_body == orig_body
        assert forward_calls == 1
        assert len(upstream.requests) == 1
        assert len(policy.releases) == 1
        assert policy.releases[0]["outcome"] == "quota"

        entries = _read_log_entries(cfg)
        assert len(entries) == 2
        assert entries[0]["engine"] == "9router"
        assert entries[0]["reason"] == "upstream_failed_429"
        assert entries[1]["engine"] == "9router"
        assert entries[1]["reason"] == "upstream_first_no_agy:quota"
        assert entries[1]["account"] == "app1"
        assert entries[1]["status"] == 429
    finally:
        gw.shutdown()
        upstream.close()


def test_upstream_first_429_and_codex_block_returns_original_429_once(tmp_path):
    orig_body = b'{"error":"rate limit"}'
    gw, cfg, _policy, _scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(429, {"Content-Type": "application/json"}, orig_body)],
        scheduler=FakeScheduler((None, "codex_block")),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 429
        assert headers.get("X-Engine") == "9router"
        assert resp_body == orig_body
        assert len(upstream.requests) == 1

        entries = _read_log_entries(cfg)
        assert [e["reason"] for e in entries] == [
            "upstream_failed_429",
            "upstream_first_no_agy:codex_block",
        ]
        assert entries[1]["account"] is None
    finally:
        gw.shutdown()
        upstream.close()


def test_upstream_first_429_and_policy_refusal_returns_original_429_once(tmp_path):
    orig_body = b'{"error":"rate limit"}'
    gw, cfg, policy, _scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(429, {"Content-Type": "application/json"}, orig_body)],
        policy=FakePolicy(acquire_result=(False, "break"), availability_result=(True, "ok")),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 429
        assert headers.get("X-Engine") == "9router"
        assert resp_body == orig_body
        assert len(upstream.requests) == 1
        assert policy.acquire_calls == 1

        entries = _read_log_entries(cfg)
        assert [e["reason"] for e in entries] == [
            "upstream_failed_429",
            "upstream_first_no_agy:break",
        ]
        assert entries[1]["account"] == "app1"
    finally:
        gw.shutdown()
        upstream.close()


def test_unauthorized_key_with_upstream_first_model_forwards_once_without_agy(tmp_path, monkeypatch):
    orig_body = b'{"error":"rate limit"}'
    gw, cfg, policy, scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(429, {"Content-Type": "application/json"}, orig_body)],
    )
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("run_agy must not be called")),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer wrong-key", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 429
        assert headers.get("X-Engine") == "9router"
        assert resp_body == orig_body
        assert len(upstream.requests) == 1
        assert scheduler.calls == []
        assert policy.acquire_calls == 0

        entries = _read_log_entries(cfg)
        assert len(entries) == 1
        assert entries[0]["engine"] == "9router"
        assert entries[0]["reason"] == "unauthorized_key"
    finally:
        gw.shutdown()
        upstream.close()


def test_model_not_in_upstream_first_list_keeps_agy_first_behaviour(tmp_path, monkeypatch):
    gw, cfg, policy, _scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(200, {"Content-Type": "application/json"}, b'{"choices":[]}')],
    )
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text="agy-normal",
            outcome="ok",
            input_tokens=10,
            output_tokens=5,
            duration_s=0.2,
            error_text="",
        ),
    )
    try:
        req_body = json.dumps(
            {"model": "ag/gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 200
        assert headers.get("X-Engine") == "agy"
        assert json.loads(resp_body)["choices"][0]["message"]["content"] == "agy-normal"
        assert upstream.requests == []
        assert policy.acquire_calls == 1

        entries = _read_log_entries(cfg)
        assert len(entries) == 1
        assert entries[0]["engine"] == "agy"
        assert entries[0]["reason"] == "ok"
    finally:
        gw.shutdown()
        upstream.close()


def test_bypass_header_wins_over_upstream_first_model_even_on_429(tmp_path, monkeypatch):
    orig_body = b'{"error":"rate limit"}'
    gw, cfg, policy, scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(429, {"Content-Type": "application/json"}, orig_body)],
    )
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("run_agy must not be called")),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer secret-key-1",
                "Content-Type": "application/json",
                "X-Agy-Bypass": "1",
            },
            body=req_body,
        )
        assert status == 429
        assert headers.get("X-Engine") == "9router"
        assert resp_body == orig_body
        assert len(upstream.requests) == 1
        assert scheduler.calls == []
        assert policy.acquire_calls == 0

        entries = _read_log_entries(cfg)
        assert len(entries) == 1
        assert entries[0]["engine"] == "9router"
        assert entries[0]["reason"] == "bypass"
    finally:
        gw.shutdown()
        upstream.close()


def test_server_config_upstream_first_models_env_parsing():
    cfg = ServerConfig.from_env(
        {"AGY_UPSTREAM_FIRST_MODELS": " cx/gpt-6-luna[1m] , ,  other/model , cx/alt[1m]  "}
    )
    assert cfg.upstream_first_models == ("cx/gpt-6-luna[1m]", "other/model", "cx/alt[1m]")

    cfg_empty = ServerConfig.from_env({"AGY_UPSTREAM_FIRST_MODELS": "   "})
    assert cfg_empty.upstream_first_models == ()


def _forbid_forwarding(monkeypatch) -> None:
    def _fail(name: str):
        return lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError(f"{name} must not be called"))

    monkeypatch.setattr(forward, "forward", _fail("forward.forward"))
    monkeypatch.setattr(server._RequestHandler, "_forward_and_send", _fail("_forward_and_send"))
    monkeypatch.setattr(
        server._RequestHandler,
        "_handle_upstream_first_chat_completions",
        _fail("_handle_upstream_first_chat_completions"),
    )


def _assert_openai_error_payload(
    raw_body: bytes,
    *,
    expected_type: str | None = None,
    expected_code: str | None = None,
    forbidden_substrings: tuple[str, ...] = (),
) -> dict[str, Any]:
    data = json.loads(raw_body)
    assert isinstance(data, dict)
    err = data.get("error")
    assert isinstance(err, dict)
    assert isinstance(err.get("message"), str) and err["message"].strip()
    assert isinstance(err.get("type"), str) and err["type"].strip()
    if expected_type is not None:
        assert err.get("type") == expected_type
    if expected_code is not None:
        assert err.get("code") == expected_code
    body_text = raw_body.decode("utf-8", errors="replace")
    for secret in forbidden_substrings:
        assert secret not in body_text
    return data


@pytest.mark.parametrize(
    "extra_headers",
    [
        {"X-Agy-Only": "1"},
        {"X-Agy-Only": "true"},
        {"X-Agy-Only": "TRUE"},
        {"X-Agy-Only": " True "},
        {"X-Agy-Only": "1", "X-Agy-Bypass": "0"},
    ],
)
def test_strict_agy_only_success_never_forwards(env_setup, monkeypatch, extra_headers):
    gw, cfg, policy, scheduler, upstream = env_setup
    _forbid_forwarding(monkeypatch)
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text="Strict AGY answer",
            outcome="ok",
            input_tokens=30,
            output_tokens=12,
            duration_s=0.4,
            error_text="",
        ),
    )

    payload = {
        "model": "ag/gemini-3.8-flash",
        "messages": [{"role": "user", "content": "STRICT_PROMPT_MARKER hello"}],
    }
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", **extra_headers},
        body=json.dumps(payload).encode("utf-8"),
    )

    assert status == 200
    assert headers.get("X-Engine") == "agy"
    data = json.loads(resp_body)
    assert data["id"].startswith("agygw-")
    assert data["object"] == "chat.completion"
    assert data["model"] == "agy/gemini-4-hydrogen-low"
    assert data["choices"][0]["message"]["content"] == "Strict AGY answer"
    assert len(scheduler.calls) == 1
    assert policy.acquire_calls == 1
    assert len(policy.releases) == 1 and policy.releases[0]["outcome"] == "ok"
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "agy"
    assert entries[0]["reason"] == "ok"
    assert entries[0]["status"] == 200


@pytest.mark.parametrize(
    ("sched_result", "expected_status", "expected_engine", "expected_reason"),
    [
        (("app1", "agy_block"), 200, "agy", "ok"),
        ((None, "codex_block"), 503, "gateway", "codex_block"),
    ],
)
def test_strict_agy_only_upstream_first_model_never_reaches_upstream(
    env_setup, monkeypatch, sched_result, expected_status, expected_engine, expected_reason
):
    gw, cfg, policy, scheduler, upstream = env_setup
    monkeypatch.setattr(gw, "cfg", replace(cfg, upstream_first_models=("cx/gpt-6-luna[1m]",)))
    scheduler.result = sched_result
    _forbid_forwarding(monkeypatch)
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text="Strict bypassed upstream-first",
            outcome="ok",
            input_tokens=18,
            output_tokens=7,
            duration_s=0.3,
            error_text="",
        ),
    )

    req_body = json.dumps(
        {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "STRICT_PROMPT"}]}
    ).encode("utf-8")
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", "X-Agy-Only": "1"},
        body=req_body,
    )

    assert status == expected_status
    assert upstream.requests == []
    assert len(scheduler.calls) == 1
    if expected_status == 200:
        assert headers.get("X-Engine") == "agy"
        data = json.loads(resp_body)
        assert data["model"] == "agy/gemini-4-hydrogen-low"
        assert data["choices"][0]["message"]["content"] == "Strict bypassed upstream-first"
        assert policy.acquire_calls == 1
    else:
        assert headers.get("X-Engine") != "9router"
        _assert_openai_error_payload(
            resp_body,
            expected_type="service_unavailable_error",
            expected_code=expected_reason,
            forbidden_substrings=("STRICT_PROMPT", "secret-key-1"),
        )
        assert policy.acquire_calls == 0

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == expected_engine
    assert entries[0]["reason"] == expected_reason
    assert entries[0]["status"] == expected_status


@pytest.mark.parametrize(
    ("sched_result", "acquire_result", "expected_status", "expected_type"),
    [
        ((None, "codex_block"), (True, "ok"), 503, "service_unavailable_error"),
        ((None, "all_unavailable"), (True, "ok"), 503, "service_unavailable_error"),
        ((None, "no_accounts"), (True, "ok"), 503, "service_unavailable_error"),
        (("app1", "agy_block"), (False, "quiet"), 503, "service_unavailable_error"),
        (("app1", "agy_block"), (False, "banned"), 503, "service_unavailable_error"),
        (("app1", "agy_block"), (False, "disabled"), 503, "service_unavailable_error"),
        (("app1", "agy_block"), (False, "cooldown"), 503, "service_unavailable_error"),
        (("app1", "agy_block"), (False, "five_hour_floor"), 503, "service_unavailable_error"),
        (("app1", "agy_block"), (False, "busy"), 429, "rate_limit_error"),
        (("app1", "agy_block"), (False, "gap"), 429, "rate_limit_error"),
        (("app1", "agy_block"), (False, "break"), 429, "rate_limit_error"),
        (("app1", "agy_block"), (False, "weekly_pace"), 429, "rate_limit_error"),
    ],
)
def test_strict_agy_only_scheduler_and_policy_refusals_never_forward(
    env_setup, monkeypatch, sched_result, acquire_result, expected_status, expected_type
):
    gw, cfg, policy, scheduler, upstream = env_setup
    monkeypatch.setattr(gw, "cfg", replace(cfg, queue_wait_s=0.0))
    scheduler.result = sched_result
    policy.acquire_result = acquire_result
    policy.availability_result = (True, "ok")
    _forbid_forwarding(monkeypatch)

    req_body = json.dumps(
        {"model": "flash", "messages": [{"role": "user", "content": "SECRET_USER_PROMPT"}]}
    ).encode("utf-8")
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", "X-Agy-Only": "1"},
        body=req_body,
    )

    expected_reason = sched_result[1] if sched_result[0] is None else acquire_result[1]
    assert status == expected_status
    assert headers.get("X-Engine") != "9router"
    _assert_openai_error_payload(
        resp_body,
        expected_type=expected_type,
        expected_code=expected_reason,
        forbidden_substrings=("SECRET_USER_PROMPT", "secret-key-1"),
    )
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "gateway"
    assert entries[0]["reason"] == expected_reason
    assert entries[0]["status"] == expected_status


@pytest.mark.parametrize("refusal_reason", ["busy", "gap"])
def test_strict_agy_only_busy_or_gap_fails_immediately_without_waiting_or_forwarding(
    env_setup, monkeypatch, refusal_reason
):
    gw, cfg, policy, _scheduler, upstream = env_setup
    monkeypatch.setattr(gw, "cfg", replace(cfg, queue_wait_s=5.0))
    policy.acquire_sequence = [(False, refusal_reason), (True, "ok")]
    policy.availability_result = (True, "ok")
    _forbid_forwarding(monkeypatch)

    wait_calls: list[float] = []
    real_wait = gw._stop_event.wait

    def spy_wait(timeout=None):
        wait_calls.append(float(timeout or 0.0))
        return real_wait(timeout)

    monkeypatch.setattr(gw._stop_event, "wait", spy_wait)

    t0 = time.monotonic()
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", "X-Agy-Only": "1"},
        body=b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}',
    )
    elapsed = time.monotonic() - t0

    assert status == 429
    assert headers.get("X-Engine") != "9router"
    _assert_openai_error_payload(resp_body, expected_type="rate_limit_error", expected_code=refusal_reason)
    assert elapsed < 0.25
    assert wait_calls == []
    assert policy.acquire_calls == 1
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "gateway"
    assert entries[0]["reason"] == refusal_reason
    assert entries[0]["account"] == "app1"
    assert entries[0]["waited_ms"] == 0
    assert entries[0]["status"] == 429


@pytest.mark.parametrize(
    ("outcome", "raise_exc", "expected_status", "expected_type", "expected_code"),
    [
        ("quota", False, 429, "rate_limit_error", "quota"),
        ("error", False, 503, "service_unavailable_error", "error"),
        ("timeout", False, 503, "service_unavailable_error", "timeout"),
        ("banned", False, 503, "service_unavailable_error", "banned"),
        ("error", True, 503, "service_unavailable_error", "error"),
    ],
)
def test_strict_agy_only_runner_failures_return_safe_error_no_forward(
    env_setup, monkeypatch, outcome, raise_exc, expected_status, expected_type, expected_code
):
    gw, cfg, policy, _scheduler, upstream = env_setup
    _forbid_forwarding(monkeypatch)

    def fake_run_agy(*_a, **_kw):
        if raise_exc:
            raise RuntimeError("RAW_CRASH Bearer tok-abc sk-proj-SecretXYZ")
        return runner.AgyResult(
            ok=False,
            text="",
            outcome=outcome,
            input_tokens=4,
            output_tokens=0,
            duration_s=0.5,
            error_text="RAW_PROVIDER_ERR Bearer secret-tok sk-proj-Leak999",
        )

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)

    req_body = json.dumps(
        {"model": "flash", "messages": [{"role": "user", "content": "PRIVATE_PROMPT"}]}
    ).encode("utf-8")
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", "X-Agy-Only": "1"},
        body=req_body,
    )

    assert status == expected_status
    assert headers.get("X-Engine") != "9router"
    _assert_openai_error_payload(
        resp_body,
        expected_type=expected_type,
        expected_code=expected_code,
        forbidden_substrings=(
            "RAW_PROVIDER_ERR",
            "RAW_CRASH",
            "secret-tok",
            "tok-abc",
            "sk-proj-Leak999",
            "sk-proj-SecretXYZ",
            "PRIVATE_PROMPT",
        ),
    )
    assert len(policy.releases) == 1
    assert policy.releases[0]["outcome"] == expected_code
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "gateway"
    assert entries[0]["reason"] == expected_code
    assert entries[0]["account"] == "app1"
    assert entries[0]["status"] == expected_status


@pytest.mark.parametrize(
    ("auth_headers", "allowed_keys", "extra_headers", "body_size"),
    [
        ({}, ("secret-key-1",), {}, 64),
        ({"Authorization": "Bearer wrong-key"}, ("secret-key-1",), {}, 64),
        ({"Authorization": "Basic dXNlcjpwYXNz"}, ("secret-key-1",), {}, 64),
        ({"Authorization": "Bearer "}, ("secret-key-1",), {}, 64),
        ({"Authorization": "Bearer wrong-key"}, ("secret-key-1",), {"X-Agy-Bypass": "1"}, 6000),
        ({"Authorization": "Bearer any-key"}, (), {"X-Agy-Bypass": "1"}, 6000),
    ],
)
def test_strict_agy_only_invalid_credentials_return_401_without_forward(
    env_setup, monkeypatch, auth_headers, allowed_keys, extra_headers, body_size
):
    gw, cfg, policy, scheduler, upstream = env_setup
    monkeypatch.setattr(gw, "cfg", replace(cfg, allowed_keys=allowed_keys))
    _forbid_forwarding(monkeypatch)

    body = (
        b'{"model":"flash","messages":[{"role":"user","content":"' + (b"x" * body_size) + b'"}]}'
    )
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Content-Type": "application/json", "X-Agy-Only": "1", **extra_headers, **auth_headers},
        body=body,
    )

    assert status == 401
    assert headers.get("X-Engine") != "9router"
    _assert_openai_error_payload(
        resp_body,
        expected_type="authentication_error",
        expected_code="unauthorized",
        forbidden_substrings=("secret-key-1", "secret-key-2", "wrong-key", "any-key"),
    )
    assert scheduler.calls == []
    assert policy.acquire_calls == 0
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "gateway"
    assert entries[0]["reason"] == "unauthorized_key"
    assert entries[0]["status"] == 401


@pytest.mark.parametrize(
    ("case", "expected_status", "expected_code"),
    [
        ("bypass_conflict", 400, "bypass_conflict"),
        ("oversized_content_length", 413, "body_too_large"),
        ("oversized_chunked", 413, "body_too_large"),
        ("malformed_chunked", 400, "invalid_request_body"),
    ],
)
def test_strict_agy_only_conflict_oversized_and_framing_errors_never_forward(
    env_setup, monkeypatch, case, expected_status, expected_code
):
    gw, cfg, policy, scheduler, upstream = env_setup
    _forbid_forwarding(monkeypatch)

    if case == "bypass_conflict":
        status, hdrs, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={
                "Authorization": "Bearer secret-key-1",
                "Content-Type": "application/json",
                "X-Agy-Only": "1",
                "X-Agy-Bypass": "1",
            },
            body=b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}',
        )
    elif case == "oversized_content_length":
        big_payload = b'{"model":"flash","messages":[{"role":"user","content":"' + (b"x" * 6000) + b'"}]}'
        status, hdrs, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", "X-Agy-Only": "1"},
            body=big_payload,
        )
    else:
        if case == "oversized_chunked":
            big_payload = b'{"model":"flash","messages":[{"role":"user","content":"' + (b"x" * 6000) + b'"}]}'
            chunked_payload = _encode_chunked([big_payload[:2500], big_payload[2500:]])
        else:
            chunked_payload = b"ZZZ\r\n"
        raw_req = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer secret-key-1\r\n"
            b"Content-Type: application/json\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"X-Agy-Only: 1\r\n"
            b"Connection: close\r\n"
            b"\r\n"
            + chunked_payload
        )
        status, hdrs, resp_body = _raw_http_exchange(gw.port, raw_req)

    assert status == expected_status
    assert {k.lower(): v for k, v in hdrs.items()}.get("x-engine") != "9router"
    _assert_openai_error_payload(resp_body, expected_type="invalid_request_error", expected_code=expected_code)
    assert scheduler.calls == []
    assert policy.acquire_calls == 0
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "gateway"
    assert entries[0]["reason"] == expected_code
    assert entries[0]["status"] == expected_status


def _chat_body(**overrides: Any) -> bytes:
    payload: dict[str, Any] = {"model": "flash", "messages": [{"role": "user", "content": "hi"}]}
    payload.update(overrides)
    return json.dumps(payload).encode("utf-8")


@pytest.mark.parametrize(
    ("raw_body", "expected_code"),
    [
        (b"{not-valid-json", "invalid_json"),
        (b"[]", "invalid_json"),
        (b"", "invalid_json"),
        (_chat_body(stream=True), "stream"),
        (_chat_body(tools=[{"type": "function"}]), "tools"),
        (_chat_body(n=2), "n"),
        (_chat_body(messages=[]), "no_messages"),
        (_chat_body(model="cx/gpt-6-luna"), "forward_model"),
        (_chat_body(model="dall-e-image"), "image_model"),
        (
            _chat_body(
                messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,"}}]}]
            ),
            "bad_image",
        ),
        (
            _chat_body(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw=="}}
                            for _ in range(7)
                        ],
                    }
                ]
            ),
            "too_many_images",
        ),
    ],
)
def test_strict_agy_only_invalid_or_ineligible_requests_return_400_before_selection(
    env_setup, monkeypatch, raw_body, expected_code
):
    gw, cfg, policy, scheduler, upstream = env_setup
    _forbid_forwarding(monkeypatch)
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", "X-Agy-Only": "1"},
        body=raw_body,
    )

    assert status == 400
    assert headers.get("X-Engine") != "9router"
    _assert_openai_error_payload(resp_body, expected_type="invalid_request_error", expected_code=expected_code)
    assert scheduler.calls == []
    assert policy.acquire_calls == 0
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "gateway"
    assert entries[0]["reason"] == expected_code
    assert entries[0]["status"] == 400


def test_non_truthy_agy_only_header_keeps_ordinary_forwarding_unchanged(env_setup):
    gw, _cfg, policy, _scheduler, upstream = env_setup
    policy.acquire_result = (False, "break")

    raw_body = b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}'
    status, headers, resp_body = _http_call(
        gw.port,
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json", "X-Agy-Only": "0"},
        body=raw_body,
    )
    assert status == 200
    assert headers.get("X-Engine") == "9router"
    assert json.loads(resp_body)["choices"][0]["message"]["content"] == "from-9router"
    assert len(upstream.requests) == 1
    assert upstream.requests[0]["body"] == raw_body
    up_headers = {k.lower() for k in upstream.requests[0]["headers"].keys()}
    assert "x-agy-only" not in up_headers


def test_ordinary_upstream_first_fallthrough_honors_queue_wait(tmp_path, monkeypatch):
    policy = FakePolicy(
        availability_result=(True, "ok"),
        acquire_sequence=[(False, "gap"), (False, "gap"), (True, "ok")],
    )
    gw, cfg, _policy, _scheduler, upstream = _make_upstream_first_gw(
        tmp_path,
        [(429, {"Content-Type": "application/json"}, b'{"error":"rate limit"}')],
        policy=policy,
    )
    wait_calls: list[float] = []
    monkeypatch.setattr(
        gw._stop_event,
        "wait",
        lambda timeout=None: (wait_calls.append(float(timeout or 0.0)) or False),
    )
    monkeypatch.setattr(
        runner,
        "run_agy",
        lambda job, wd, c, home: runner.AgyResult(
            ok=True,
            text="upstream-first-waited-agy",
            outcome="ok",
            input_tokens=15,
            output_tokens=6,
            duration_s=0.2,
            error_text="",
        ),
    )
    try:
        req_body = json.dumps(
            {"model": "cx/gpt-6-luna[1m]", "messages": [{"role": "user", "content": "hi"}]}
        ).encode("utf-8")
        status, headers, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=req_body,
        )
        assert status == 200
        assert headers.get("X-Engine") == "agy"
        assert json.loads(resp_body)["choices"][0]["message"]["content"] == "upstream-first-waited-agy"
        assert len(upstream.requests) == 1
        assert policy.acquire_calls == 3
        assert len(wait_calls) == 2
        assert all(0.0 < w <= 0.25 for w in wait_calls)
        assert len(policy.releases) == 1 and policy.releases[0]["outcome"] == "ok"

        entries = _read_log_entries(cfg)
        assert [e["reason"] for e in entries] == ["upstream_failed_429", "ok"]
    finally:
        gw.shutdown()
        upstream.close()


class _MutableFakeClock:
    def __init__(self, start: float = 1_796_880_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


def _strict_post(
    port: int,
    content: str = "STRICT_QUOTA_CHECK",
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    return _http_call(
        port,
        "POST",
        "/v1/chat/completions",
        headers={
            "Authorization": "Bearer secret-key-1",
            "Content-Type": "application/json",
            "X-Agy-Only": "1",
            **(extra_headers or {}),
        },
        body=json.dumps(
            {"model": "flash", "messages": [{"role": "user", "content": content}]}
        ).encode("utf-8"),
    )


def test_strict_agy_only_runner_quota_persists_across_scheduler_rest_restart_and_expires(
    tmp_path: Path, monkeypatch
):
    from policy import Policy, PolicyConfig
    from sessions import SessionConfig, SessionScheduler

    _forbid_forwarding(monkeypatch)
    clk = _MutableFakeClock()
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url, queue_wait_s=0.0)
    state_path = tmp_path / "state" / "app1.json"
    sess_path = tmp_path / "state" / "_sessions.json"
    p_cfg = PolicyConfig(gap_min_s=1.0, gap_max_s=1.0)
    s_cfg = SessionConfig(
        session_min_s=3600.0,
        session_max_s=3600.0,
        rest_min_s=1800.0,
        rest_max_s=1800.0,
        sleep_enabled=False,
    )
    pol = Policy(p_cfg, str(state_path), clock=clk)
    sched = SessionScheduler(s_cfg, ["app1"], str(sess_path), clock=clk)
    gw = GatewayServer(cfg, {"app1": pol}, sched)
    gw.start_background()

    run_calls = 0

    def fake_run_agy(*_a, **_kw):
        nonlocal run_calls
        run_calls += 1
        if run_calls == 1:
            return runner.AgyResult(
                ok=False,
                text="",
                outcome="quota",
                input_tokens=0,
                output_tokens=0,
                duration_s=0.1,
                error_text="429 resource_exhausted",
            )
        return runner.AgyResult(
            ok=True,
            text="recovered-after-expiry",
            outcome="ok",
            input_tokens=10,
            output_tokens=5,
            duration_s=0.1,
            error_text="",
        )

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)

    try:
        # 1. Direct runner quota failure -> 429 quota
        status, hdrs, body = _strict_post(gw.port)
        assert status == 429
        assert hdrs.get("X-Engine") != "9router"
        _assert_openai_error_payload(body, expected_type="rate_limit_error", expected_code="quota")
        assert run_calls == 1

        # 2. Subsequent strict call hits codex_block in scheduler, mapped to 429 quota via evidence
        status2, hdrs2, body2 = _strict_post(gw.port)
        assert status2 == 429
        assert hdrs2.get("X-Engine") != "9router"
        _assert_openai_error_payload(body2, expected_type="rate_limit_error", expected_code="quota")
        assert run_calls == 1
        assert upstream.requests == []
    finally:
        gw.shutdown()

    # 3. Gateway restart: reloaded Policy + SessionScheduler still surface 429 quota
    pol2 = Policy(p_cfg, str(state_path), clock=clk)
    sched2 = SessionScheduler(s_cfg, ["app1"], str(sess_path), clock=clk)
    gw2 = GatewayServer(cfg, {"app1": pol2}, sched2)
    gw2.start_background()
    try:
        clk.advance(600.0)
        status3, _hdrs3, body3 = _strict_post(gw2.port)
        assert status3 == 429
        _assert_openai_error_payload(body3, expected_type="rate_limit_error", expected_code="quota")
        assert run_calls == 1

        # 4. Expiry after 3600s fallback cooldown + rest block -> agy serves 200
        clk.advance(3100.0)
        status4, hdrs4, body4 = _strict_post(gw2.port)
        assert status4 == 200
        assert hdrs4.get("X-Engine") == "agy"
        assert json.loads(body4)["choices"][0]["message"]["content"] == "recovered-after-expiry"
        assert run_calls == 2
        assert upstream.requests == []
    finally:
        gw2.shutdown()
        upstream.close()


def test_ordinary_forwarding_unchanged_when_all_accounts_quota_exhausted(tmp_path: Path):
    from policy import Policy, PolicyConfig
    from sessions import SessionConfig, SessionScheduler

    clk = _MutableFakeClock()
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url, queue_wait_s=0.0)
    pol = Policy(PolicyConfig(), str(tmp_path / "state" / "app1.json"), clock=clk)
    pol.release("quota")
    sched = SessionScheduler(SessionConfig(sleep_enabled=False), ["app1"], str(tmp_path / "state" / "_sessions.json"), clock=clk)
    gw = GatewayServer(cfg, {"app1": pol}, sched)
    gw.start_background()
    try:
        status, hdrs, resp_body = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}',
        )
        assert status == 200
        assert hdrs.get("X-Engine") == "9router"
        assert json.loads(resp_body)["choices"][0]["message"]["content"] == "from-9router"
        assert len(upstream.requests) == 1
    finally:
        gw.shutdown()
        upstream.close()


@pytest.mark.parametrize(
    ("cli_stderr", "refresh_zero_after_first", "first_code", "second_status", "second_code"),
    [
        ("HTTP 429 RESOURCE_EXHAUSTED", False, "rate_limit", 503, "codex_block"),
        ("HTTP 429 RESOURCE_EXHAUSTED", True, "rate_limit", 429, "quota"),
        ("You have exhausted your quota for today", False, "quota", 429, "quota"),
        ("429 daily quota used: 25%", False, "rate_limit", 503, "codex_block"),
        ("Quota exceeded", False, "rate_limit", 503, "codex_block"),
        (
            "Quota exceeded for quota metric 'Generate Content API requests per minute'",
            False,
            "rate_limit",
            503,
            "codex_block",
        ),
    ],
)
def test_strict_agy_only_cli_rate_limit_vs_explicit_quota_end_to_end(
    tmp_path: Path, monkeypatch, cli_stderr, refresh_zero_after_first, first_code, second_status, second_code
):
    import subprocess
    from policy import Policy, PolicyConfig
    from quota import QuotaSnapshot
    from sessions import SessionConfig, SessionScheduler

    _forbid_forwarding(monkeypatch)
    clk = _MutableFakeClock()
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url, queue_wait_s=0.0)
    state_path = tmp_path / "state" / "app1.json"
    pol = Policy(PolicyConfig(), str(state_path), clock=clk)
    sched = SessionScheduler(
        SessionConfig(sleep_enabled=False),
        ["app1"],
        str(tmp_path / "state" / "_sessions.json"),
        clock=clk,
    )
    gw = GatewayServer(cfg, {"app1": pol}, sched)
    gw.start_background()

    sub_calls = 0

    def fake_run(cmd, **_kw):
        nonlocal sub_calls
        sub_calls += 1
        return subprocess.CompletedProcess(
            cmd, 1, stdout=json.dumps({"status": "ERROR", "response": ""}), stderr=cli_stderr
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    try:
        st1, hdrs1, body1 = _strict_post(gw.port)
        assert st1 == 429
        assert hdrs1.get("X-Engine") != "9router"
        _assert_openai_error_payload(body1, expected_type="rate_limit_error", expected_code=first_code)
        assert sub_calls == 1
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        if first_code == "quota":
            assert saved["quota_cooldown_until"] > clk.now
        else:
            assert saved["quota_cooldown_until"] == 0.0

        if refresh_zero_after_first:
            pol.update_quota(QuotaSnapshot(0.0, clk.now + 1800.0, 80.0, clk.now + 500000.0, clk.now))

        st2, hdrs2, body2 = _strict_post(gw.port)
        assert st2 == second_status
        assert hdrs2.get("X-Engine") != "9router"
        expected_type = "rate_limit_error" if second_status == 429 else "service_unavailable_error"
        _assert_openai_error_payload(body2, expected_type=expected_type, expected_code=second_code)
        assert sub_calls == 1
        assert upstream.requests == []
    finally:
        gw.shutdown()
        upstream.close()


def test_ordinary_forwarding_logs_quota_for_ambiguous_cli_429(tmp_path: Path, monkeypatch):
    import subprocess
    from policy import Policy, PolicyConfig
    from sessions import SessionConfig, SessionScheduler

    clk = _MutableFakeClock()
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url, queue_wait_s=0.0)
    pol = Policy(PolicyConfig(), str(tmp_path / "state" / "app1.json"), clock=clk)
    sched = SessionScheduler(
        SessionConfig(sleep_enabled=False),
        ["app1"],
        str(tmp_path / "state" / "_sessions.json"),
        clock=clk,
    )
    gw = GatewayServer(cfg, {"app1": pol}, sched)
    gw.start_background()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="HTTP 429 RESOURCE_EXHAUSTED"
        ),
    )
    try:
        st, hdrs, _ = _http_call(
            gw.port,
            "POST",
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-key-1", "Content-Type": "application/json"},
            body=b'{"model":"flash","messages":[{"role":"user","content":"hi"}]}',
        )
        assert st == 200
        assert hdrs.get("X-Engine") == "9router"
        assert len(upstream.requests) == 1
        entries = _read_log_entries(cfg)
        assert entries[0]["reason"] == "quota"
        assert pol.status()["today"]["quota"] == 1
        assert pol.is_quota_exhausted() is False
    finally:
        gw.shutdown()
        upstream.close()


def test_strict_agy_only_structured_429_json_is_rate_limit_without_quota_marker(
    tmp_path: Path, monkeypatch
):
    import subprocess
    from policy import Policy, PolicyConfig
    from sessions import SessionConfig, SessionScheduler

    _forbid_forwarding(monkeypatch)
    clk = _MutableFakeClock()
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url, queue_wait_s=0.0)
    state_path = tmp_path / "state" / "app1.json"
    pol = Policy(PolicyConfig(), str(state_path), clock=clk)
    sched = SessionScheduler(
        SessionConfig(sleep_enabled=False),
        ["app1"],
        str(tmp_path / "state" / "_sessions.json"),
        clock=clk,
    )
    gw = GatewayServer(cfg, {"app1": pol}, sched)
    gw.start_background()
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            1,
            stdout=json.dumps(
                {
                    "status": "FAILED",
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "Quota exceeded for quota metric 'Generate Content API requests per minute'",
                    },
                }
            ),
            stderr="",
        ),
    )
    try:
        st1, hdrs1, body1 = _strict_post(gw.port)
        assert st1 == 429
        assert hdrs1.get("X-Engine") != "9router"
        _assert_openai_error_payload(body1, expected_type="rate_limit_error", expected_code="rate_limit")
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["quota_cooldown_until"] == 0.0
        assert pol.is_quota_exhausted() is False
        assert upstream.requests == []
    finally:
        gw.shutdown()
        upstream.close()


@pytest.mark.parametrize(
    ("case", "sched_res", "expected_status", "expected_type", "expected_code"),
    [
        ("one_of_two_quota", (None, "codex_block"), 503, "service_unavailable_error", "codex_block"),
        ("all_two_quota", (None, "all_unavailable"), 429, "rate_limit_error", "quota"),
        ("ignore_disabled_and_banned", ("app1", "agy_block"), 429, "rate_limit_error", "quota"),
        ("none_eligible", (None, "all_unavailable"), 503, "service_unavailable_error", "all_unavailable"),
        ("missing_evidence_conservative", (None, "codex_block"), 503, "service_unavailable_error", "codex_block"),
    ],
)
def test_strict_agy_only_multi_account_quota_checks_all_enabled_usable_accounts(
    tmp_path: Path, monkeypatch, case, sched_res, expected_status, expected_type, expected_code
):
    from policy import Policy, PolicyConfig
    from quota import QuotaSnapshot

    _forbid_forwarding(monkeypatch)
    clk = _MutableFakeClock()
    upstream = _UpstreamFixture()

    p_quota = Policy(PolicyConfig(), str(tmp_path / "q1.json"), clock=clk)
    p_quota.release("quota")
    p_snap_zero = Policy(PolicyConfig(), str(tmp_path / "q2.json"), clock=clk)
    p_snap_zero.update_quota(
        QuotaSnapshot(0.0, clk.now + 1200.0, 50.0, clk.now + 400000.0, clk.now)
    )
    p_fresh = Policy(PolicyConfig(), str(tmp_path / "fresh.json"), clock=clk)
    p_dis = Policy(PolicyConfig(enabled=False), str(tmp_path / "dis.json"), clock=clk)
    p_ban = Policy(PolicyConfig(), str(tmp_path / "ban.json"), clock=clk)
    p_ban.release("banned", error_text="403 suspended")

    accounts_by_case = {
        "one_of_two_quota": [("app1", p_quota), ("app2", p_fresh)],
        "all_two_quota": [("app1", p_quota), ("app2", p_snap_zero)],
        "ignore_disabled_and_banned": [("app1", p_quota), ("app2", p_dis), ("app3", p_ban)],
        "none_eligible": [("app1", p_dis), ("app2", p_ban)],
        "missing_evidence_conservative": [
            ("app1", p_quota),
            ("app2", FakePolicy(acquire_result=(False, "cooldown"), availability_result=(False, "cooldown"))),
        ],
    }
    specs = accounts_by_case[case]
    cfg = _make_cfg(
        tmp_path,
        upstream.base_url,
        accounts=[(name, str(tmp_path / "homes" / name)) for name, _ in specs],
        queue_wait_s=0.0,
    )
    gw = GatewayServer(cfg, dict(specs), FakeScheduler(sched_res))
    gw.start_background()
    try:
        status, _, body = _strict_post(gw.port)
        assert status == expected_status
        _assert_openai_error_payload(body, expected_type=expected_type, expected_code=expected_code)
        assert upstream.requests == []
    finally:
        gw.shutdown()
        upstream.close()


@pytest.mark.parametrize(
    ("case", "sched_res", "expected_status", "expected_type", "expected_code"),
    [
        ("ordinary_rest", (None, "codex_block"), 503, "service_unavailable_error", "codex_block"),
        ("busy", ("app1", "agy_block"), 429, "rate_limit_error", "busy"),
        ("error_cooldown", ("app1", "agy_block"), 503, "service_unavailable_error", "cooldown"),
        ("positive_floor_reserve", ("app1", "agy_block"), 503, "service_unavailable_error", "five_hour_floor"),
        ("positive_weekly_pace", ("app1", "agy_block"), 429, "rate_limit_error", "weekly_pace"),
        ("weekly_zero_quota", ("app1", "agy_block"), 429, "rate_limit_error", "quota"),
        ("stale_zero_snapshot", (None, "codex_block"), 503, "service_unavailable_error", "codex_block"),
    ],
)
def test_strict_agy_only_non_quota_pacing_error_cooldown_reserve_and_stale_stay_non_quota(
    tmp_path: Path, monkeypatch, case, sched_res, expected_status, expected_type, expected_code
):
    from policy import Policy, PolicyConfig
    from quota import QuotaSnapshot

    _forbid_forwarding(monkeypatch)
    clk = _MutableFakeClock()
    upstream = _UpstreamFixture()
    cfg = _make_cfg(tmp_path, upstream.base_url, queue_wait_s=0.0)
    pol = Policy(PolicyConfig(gap_min_s=10.0, gap_max_s=10.0), str(tmp_path / "p.json"), clock=clk)

    if case == "ordinary_rest":
        pol.update_quota(QuotaSnapshot(60.0, clk.now + 3600.0, 80.0, clk.now + 500000.0, clk.now))
    elif case == "busy":
        assert pol.try_acquire() == (True, "ok")
    elif case == "error_cooldown":
        assert pol.try_acquire() == (True, "ok")
        pol.release("error")
        clk.advance(11.0)
        assert pol.try_acquire() == (True, "ok")
        pol.release("timeout")
    elif case == "positive_floor_reserve":
        pol.update_quota(QuotaSnapshot(5.0, clk.now + 1800.0, 80.0, clk.now + 500000.0, clk.now))
    elif case == "positive_weekly_pace":
        pol.update_quota(QuotaSnapshot(80.0, clk.now + 1800.0, 50.0, clk.now + 0.9 * 604800.0, clk.now))
    elif case == "weekly_zero_quota":
        pol.update_quota(QuotaSnapshot(80.0, clk.now + 1800.0, 0.0, clk.now + 500000.0, clk.now))
    elif case == "stale_zero_snapshot":
        pol.update_quota(QuotaSnapshot(0.0, clk.now + 3600.0, 0.0, clk.now + 500000.0, clk.now))
        clk.advance(3 * 3600.0 + 1.0)

    gw = GatewayServer(cfg, {"app1": pol}, FakeScheduler(sched_res))
    gw.start_background()
    try:
        st, _, body = _strict_post(gw.port)
        assert st == expected_status
        _assert_openai_error_payload(body, expected_type=expected_type, expected_code=expected_code)
        assert upstream.requests == []
    finally:
        gw.shutdown()
        upstream.close()


def test_strict_agy_only_wait_gap_opt_in_serves_second_photo_after_gap(env_setup, monkeypatch):
    gw, cfg, policy, _scheduler, upstream = env_setup
    monkeypatch.setattr(gw, "cfg", replace(cfg, queue_wait_s=5.0))
    policy.acquire_sequence = [(True, "ok"), (False, "gap"), (False, "gap"), (True, "ok")]
    policy.availability_result = (True, "ok")
    _forbid_forwarding(monkeypatch)

    wait_calls: list[float] = []
    monkeypatch.setattr(
        gw._stop_event,
        "wait",
        lambda timeout=None: (wait_calls.append(float(timeout or 0.0)) or False),
    )
    run_calls = 0

    def fake_run_agy(*_a, **_kw):
        nonlocal run_calls
        run_calls += 1
        return runner.AgyResult(
            ok=True,
            text=f"photo-{run_calls}",
            outcome="ok",
            input_tokens=10,
            output_tokens=5,
            duration_s=0.1,
            error_text="",
        )

    monkeypatch.setattr(runner, "run_agy", fake_run_agy)

    st1, hdrs1, body1 = _strict_post(gw.port, "photo-1", extra_headers={"X-Agy-Wait-Gap": "1"})
    st2, hdrs2, body2 = _strict_post(gw.port, "photo-2", extra_headers={"X-Agy-Wait-Gap": "1"})

    assert st1 == 200 and hdrs1.get("X-Engine") == "agy"
    assert json.loads(body1)["choices"][0]["message"]["content"] == "photo-1"
    assert st2 == 200 and hdrs2.get("X-Engine") == "agy"
    assert json.loads(body2)["choices"][0]["message"]["content"] == "photo-2"
    assert run_calls == 2
    assert policy.acquire_calls == 4
    assert len(wait_calls) == 2
    assert all(0.0 < w <= 0.25 for w in wait_calls)
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert [e["reason"] for e in entries] == ["ok", "ok"]
    assert entries[0]["waited_ms"] == 0


@pytest.mark.parametrize(
    ("sched_res", "acquire_seq", "expected_status", "expected_type", "expected_code", "expected_waits", "expected_acquires"),
    [
        (("app1", "agy_block"), [(False, "busy"), (True, "ok")], 429, "rate_limit_error", "busy", 0, 1),
        (("app1", "agy_block"), [(False, "gap"), (False, "busy"), (True, "ok")], 429, "rate_limit_error", "busy", 1, 2),
        ((None, "codex_block"), [(True, "ok")], 503, "service_unavailable_error", "codex_block", 0, 0),
    ],
)
def test_strict_agy_only_wait_gap_opt_in_does_not_wait_on_busy_or_rest(
    env_setup,
    monkeypatch,
    sched_res,
    acquire_seq,
    expected_status,
    expected_type,
    expected_code,
    expected_waits,
    expected_acquires,
):
    gw, cfg, policy, scheduler, upstream = env_setup
    monkeypatch.setattr(gw, "cfg", replace(cfg, queue_wait_s=5.0))
    scheduler.result = sched_res
    policy.acquire_sequence = acquire_seq
    policy.availability_result = (True, "ok")
    _forbid_forwarding(monkeypatch)

    wait_calls: list[float] = []
    monkeypatch.setattr(
        gw._stop_event,
        "wait",
        lambda timeout=None: (wait_calls.append(float(timeout or 0.0)) or False),
    )

    st, hdrs, body = _strict_post(gw.port, extra_headers={"X-Agy-Wait-Gap": "1"})
    assert st == expected_status
    assert hdrs.get("X-Engine") != "9router"
    _assert_openai_error_payload(body, expected_type=expected_type, expected_code=expected_code)
    assert len(wait_calls) == expected_waits
    assert policy.acquire_calls == expected_acquires
    assert upstream.requests == []


def test_strict_agy_only_wait_gap_opt_in_gap_timeout_returns_429_without_forwarding(env_setup, monkeypatch):
    gw, cfg, policy, _scheduler, upstream = env_setup
    monkeypatch.setattr(gw, "cfg", replace(cfg, queue_wait_s=0.05))
    policy.acquire_result = (False, "gap")
    policy.availability_result = (True, "ok")
    _forbid_forwarding(monkeypatch)

    st, hdrs, body = _strict_post(gw.port, extra_headers={"X-Agy-Wait-Gap": "1"})
    assert st == 429
    assert hdrs.get("X-Engine") != "9router"
    _assert_openai_error_payload(body, expected_type="rate_limit_error", expected_code="gap_timeout")
    assert policy.acquire_calls >= 2
    assert upstream.requests == []

    entries = _read_log_entries(cfg)
    assert len(entries) == 1
    assert entries[0]["engine"] == "gateway"
    assert entries[0]["reason"] == "gap_timeout"
    assert entries[0]["waited_ms"] >= 40
