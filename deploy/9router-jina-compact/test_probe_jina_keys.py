#!/usr/bin/env python3
"""Unit tests for probe_jina_keys.py using fake SQLite DBs and mocked transport."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import jina_pool_watchdog as watchdog
import probe_jina_keys as probe


SCHEMA_SQL = """
CREATE TABLE providerConnections (
    id TEXT PRIMARY KEY,
    provider TEXT,
    authType TEXT,
    name TEXT,
    email TEXT,
    priority INTEGER,
    isActive INTEGER DEFAULT 1,
    data TEXT JSON,
    createdAt TEXT,
    updatedAt TEXT
);
CREATE TABLE proxyPools (
    id TEXT PRIMARY KEY,
    isActive INTEGER DEFAULT 1,
    testStatus TEXT,
    data TEXT JSON,
    createdAt TEXT,
    updatedAt TEXT
);
"""


def make_conn_data(
    api_key: str,
    *,
    test_status: str = "untested",
    proxy_pool_id: str | None = "pool-1",
    error_code: object = None,
    last_error: object = None,
    last_error_at: str | None = None,
    extra: dict[str, object] | None = None,
) -> str:
    psd: dict[str, object] = {"connectionProxyEnabled": False}
    if proxy_pool_id is not None:
        psd["proxyPoolId"] = proxy_pool_id
    payload: dict[str, object] = {
        "apiKey": api_key,
        "testStatus": test_status,
        "providerSpecificData": psd,
    }
    if error_code is not None:
        payload["errorCode"] = error_code
    if last_error is not None:
        payload["lastError"] = last_error
    if last_error_at is not None:
        payload["lastErrorAt"] = last_error_at
    if extra:
        payload.update(extra)
    return json.dumps(payload, separators=(",", ":"))


def make_pool_data(proxy_url: str, *, pool_type: str = "vercel", name: str = "Relay 1") -> str:
    return json.dumps(
        {"proxyUrl": proxy_url, "type": pool_type, "name": name},
        separators=(",", ":"),
    )


def ok_reader_body(tokens: int | object = 42, content: str = "# Example Domains\nHello", *, top_level_usage: bool = False) -> bytes:
    if top_level_usage:
        payload: dict[str, object] = {
            "code": 200,
            "data": {"content": content},
            "usage": {"tokens": tokens},
        }
    else:
        payload = {
            "code": 200,
            "data": {"content": content, "usage": {"tokens": tokens}},
        }
    return json.dumps(payload).encode("utf-8")


class ProbeJinaKeysTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "data.sqlite"
        self.lock_path = self.tmp_dir / "9router-update.lock"
        self.marker_path = self.tmp_dir / "transaction.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _init_db(
        self,
        connections: list[tuple[str, str, str, int, str, str | None]],
        pools: list[tuple[str, int, str | None, str]],
        *,
        name_from_apikey: bool = False,
    ) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(SCHEMA_SQL)
            for idx, (row_id, provider, auth_type, is_active, data_json, updated_at) in enumerate(
                connections, start=1
            ):
                row_name = f"Jina Reader {idx:02d}"
                if name_from_apikey:
                    try:
                        parsed = json.loads(data_json)
                        if isinstance(parsed, dict) and isinstance(parsed.get("apiKey"), str):
                            row_name = parsed["apiKey"]
                    except json.JSONDecodeError:
                        pass
                conn.execute(
                    """
                    INSERT INTO providerConnections
                    (id, provider, authType, name, email, priority, isActive, data, createdAt, updatedAt)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row_id,
                        provider,
                        auth_type,
                        row_name,
                        None,
                        idx,
                        is_active,
                        data_json,
                        "2026-12-20T00:00:00.000Z",
                        updated_at,
                    ),
                )
            for pool_id, is_active, test_status, data_json in pools:
                conn.execute(
                    """
                    INSERT INTO proxyPools
                    (id, isActive, testStatus, data, createdAt, updatedAt)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pool_id,
                        is_active,
                        test_status,
                        data_json,
                        "2026-12-20T00:00:00.000Z",
                        "2026-12-20T00:00:00.000Z",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def _fetch_row(self, row_id: str) -> sqlite3.Row:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM providerConnections WHERE id = ?", (row_id,)
            ).fetchone()
            assert row is not None
            return row
        finally:
            conn.close()

    def _run_cli(
        self,
        *extra_args: str,
        transport: probe.TransportFn,
        now_ts: float = 1_700_000_000.0,
    ) -> tuple[int, str, str]:
        argv = [
            "--database",
            str(self.db_path),
            "--lock",
            str(self.lock_path),
            "--transaction-marker",
            str(self.marker_path),
            *extra_args,
        ]
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            code = probe.run_cli(argv, transport=transport, now_ts=now_ts)
        return code, stdout_buf.getvalue(), stderr_buf.getvalue()

    def test_verified_clears_stale_unsupported_and_preserves_metadata(self) -> None:
        key_1 = "jina_fake_key_verified_00001"
        key_2 = "jina_fake_key_verified_00002"
        relay_url = "https://relay-secret-host.example/proxy"
        self._init_db(
            connections=[
                (
                    "row-1",
                    "jina-reader",
                    "apikey",
                    1,
                    make_conn_data(
                        key_1,
                        test_status="error",
                        last_error="Provider test not supported",
                        last_error_at="2026-12-20T01:00:00.000Z",
                        extra={"customLock": {"held": False}},
                    ),
                    "2026-12-20T01:00:00.000Z",
                ),
                (
                    "row-2",
                    "jina-reader",
                    "apikey",
                    1,
                    make_conn_data(
                        key_2,
                        test_status="untested",
                        error_code=429,
                        last_error="Earlier rate limit metadata",
                        last_error_at="2026-12-20T01:00:00.000Z",
                    ),
                    None,
                ),
            ],
            pools=[("pool-1", 1, "active", make_pool_data(relay_url))],
        )

        captured_requests: list[tuple[str, str, dict[str, str], bytes, float]] = []
        lock = threading.Lock()

        def fake_transport(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
            hdrs = {k.lower(): v for k, v in req.header_items()}
            with lock:
                captured_requests.append(
                    (req.full_url, req.get_method(), hdrs, req.data or b"", timeout)
                )
            if hdrs.get("authorization") == f"Bearer {key_1}":
                return 200, ok_reader_body(tokens=0)
            return 200, ok_reader_body(tokens=5000, top_level_usage=True)

        code, out, err = self._run_cli("--workers", "2", transport=fake_transport)
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(err, "")

        summary = json.loads(out)
        self.assertEqual(summary["verified"], 2)
        self.assertEqual(summary["exhausted"], 0)
        self.assertEqual(summary["unverified"], 0)
        self.assertEqual(summary["skipped"], 0)
        self.assertEqual(summary["updated"], 2)
        self.assertEqual(summary["race_skipped"], 0)
        self.assertFalse(summary["write_skipped_updater_active"])
        self.assertEqual(sorted(summary["reported_tokens"]), [0, 5000])
        self.assertEqual(summary["total_reported_tokens"], 5000)

        # Verify secret-free output
        self.assertNotIn(key_1, out)
        self.assertNotIn(key_2, out)
        self.assertNotIn("relay-secret-host.example", out)

        # Verify request shape
        self.assertEqual(len(captured_requests), 2)
        for url, method, hdrs, body, timeout in captured_requests:
            self.assertEqual(url, relay_url)
            self.assertEqual(method, "POST")
            self.assertEqual(hdrs.get("x-relay-target"), "https://r.jina.ai")
            self.assertEqual(hdrs.get("x-relay-path"), "/")
            self.assertEqual(hdrs.get("content-type"), "application/json")
            self.assertEqual(hdrs.get("accept"), "application/json")
            self.assertEqual(hdrs.get("user-agent"), "node")
            self.assertEqual(hdrs.get("x-respond-with"), "markdown")
            self.assertEqual(hdrs.get("x-token-budget"), "5000")
            self.assertEqual(hdrs.get("x-timeout"), "15")
            self.assertEqual(
                json.loads(body.decode("utf-8")),
                {"url": "https://www.iana.org/help/example-domains"},
            )
            self.assertGreaterEqual(timeout, 25.0)
            self.assertLessEqual(timeout, 30.0)

        # Verify DB updates
        r1 = self._fetch_row("row-1")
        self.assertEqual(r1["isActive"], 1)
        d1 = json.loads(r1["data"])
        self.assertEqual(d1["testStatus"], "active")
        self.assertEqual(d1["apiKey"], key_1)
        self.assertEqual(d1["providerSpecificData"]["proxyPoolId"], "pool-1")
        self.assertEqual(d1["customLock"], {"held": False})
        self.assertNotIn("lastError", d1)
        self.assertNotIn("lastErrorAt", d1)

        r2 = self._fetch_row("row-2")
        self.assertEqual(r2["isActive"], 1)
        d2 = json.loads(r2["data"])
        self.assertEqual(d2["testStatus"], "active")
        self.assertEqual(d2["errorCode"], 429)
        self.assertEqual(d2["lastError"], "Earlier rate limit metadata")

    def test_confirmed_402_and_ambiguous_402(self) -> None:
        key_true_http = "jina_fake_key_402_http_0001"
        key_true_env = "jina_fake_key_402_env_00002"
        key_ambig = "jina_fake_key_402_ambig_003"
        self._init_db(
            connections=[
                ("r-http", "jina-reader", "apikey", 1, make_conn_data(key_true_http), "t1"),
                ("r-env", "jina-reader", "apikey", 1, make_conn_data(key_true_env), "t1"),
                ("r-ambig", "jina-reader", "apikey", 1, make_conn_data(key_ambig), "t1"),
            ],
            pools=[("pool-1", 1, "active", make_pool_data("https://relay.example/api"))],
        )

        def fake_transport(req: urllib.request.Request, _timeout: float) -> tuple[int, bytes]:
            auth = req.get_header("Authorization")
            if auth == f"Bearer {key_true_http}":
                return 402, json.dumps(
                    {
                        "code": 402,
                        "name": "InsufficientBalanceError",
                        "message": "Account balance not enough to run this query",
                    }
                ).encode("utf-8")
            if auth == f"Bearer {key_true_env}":
                return 200, json.dumps(
                    {
                        "code": 402,
                        "error": "InsufficientBalanceError: Account balance not enough",
                    }
                ).encode("utf-8")
            return 402, json.dumps(
                {
                    "code": 402,
                    "name": "InsufficientBalanceError",
                    "message": "Generic secret-upstream-detail",
                }
            ).encode("utf-8")

        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertEqual(summary["verified"], 0)
        self.assertEqual(summary["exhausted"], 2)
        self.assertEqual(summary["unverified"], 1)
        self.assertEqual(summary["updated"], 2)
        self.assertNotIn("secret-upstream-detail", out)

        for row_id in ("r-http", "r-env"):
            row = self._fetch_row(row_id)
            self.assertEqual(row["isActive"], 1)
            parsed = json.loads(row["data"])
            self.assertEqual(parsed["errorCode"], 402)
            self.assertEqual(parsed["testStatus"], "unavailable")
            self.assertIn("InsufficientBalanceError", parsed["lastError"])
            self.assertIn("Account balance not enough", parsed["lastError"])
            self.assertTrue(parsed["lastErrorAt"])
            is_exhausted, is_malformed = watchdog.is_confirmed_balance_error("apikey", row["data"])
            self.assertTrue(is_exhausted)
            self.assertFalse(is_malformed)

        ambig_row = self._fetch_row("r-ambig")
        self.assertEqual(ambig_row["isActive"], 1)
        ambig_data = json.loads(ambig_row["data"])
        self.assertEqual(ambig_data["testStatus"], "untested")
        self.assertNotIn("errorCode", ambig_data)

    def test_malformed_timeout_and_non_5000_cap(self) -> None:
        keys = [f"jina_fake_key_bad_{i:04d}" for i in range(9)]
        self._init_db(
            connections=[
                (f"r-{i}", "jina-reader", "apikey", 1, make_conn_data(k), "t1")
                for i, k in enumerate(keys)
            ],
            pools=[("pool-1", 1, "active", make_pool_data("https://relay.example/api"))],
        )

        def fake_transport(req: urllib.request.Request, _timeout: float) -> tuple[int, bytes]:
            auth = req.get_header("Authorization") or ""
            idx = int(auth.split("_")[-1])
            if idx == 0:
                return 200, b"{not-json"
            if idx == 1:
                raise TimeoutError("timed out")
            if idx == 2:
                raise urllib.error.URLError("relay down")
            if idx == 3:
                return 200, ok_reader_body(tokens=5001)
            if idx == 4:
                return 200, ok_reader_body(tokens=-1)
            if idx == 5:
                return 200, ok_reader_body(tokens=12.5)
            if idx == 6:
                return 200, ok_reader_body(tokens="100")
            if idx == 7:
                return 200, ok_reader_body(tokens=True)
            return 401, b'{"error":"invalid key"}'

        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertEqual(summary["verified"], 0)
        self.assertEqual(summary["exhausted"], 0)
        self.assertEqual(summary["unverified"], 9)
        self.assertEqual(summary["updated"], 0)

        for i in range(9):
            row = self._fetch_row(f"r-{i}")
            self.assertEqual(row["isActive"], 1)
            self.assertEqual(json.loads(row["data"])["testStatus"], "untested")

    def test_no_configured_relay_fails_closed_without_direct_fallback(self) -> None:
        self._init_db(
            connections=[
                ("r-missing-id", "jina-reader", "apikey", 1, make_conn_data("jina_fake_no_pool_01", proxy_pool_id=None), "t1"),
                ("r-unknown-id", "jina-reader", "apikey", 1, make_conn_data("jina_fake_no_pool_02", proxy_pool_id="missing"), "t1"),
                ("r-inactive-pool", "jina-reader", "apikey", 1, make_conn_data("jina_fake_no_pool_03", proxy_pool_id="pool-off"), "t1"),
                ("r-unhealthy-pool", "jina-reader", "apikey", 1, make_conn_data("jina_fake_no_pool_04", proxy_pool_id="pool-err"), "t1"),
                ("r-http-pool", "jina-reader", "apikey", 1, make_conn_data("jina_fake_no_pool_05", proxy_pool_id="pool-http"), "t1"),
            ],
            pools=[
                ("pool-off", 0, "active", make_pool_data("https://relay.example/off")),
                ("pool-err", 1, "error", make_pool_data("https://relay.example/err")),
                ("pool-http", 1, "active", make_pool_data("http://relay.example/insecure")),
            ],
        )

        called = []

        def fake_transport(req: urllib.request.Request, _timeout: float) -> tuple[int, bytes]:
            called.append(req.full_url)
            return 200, ok_reader_body(tokens=10)

        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertEqual(summary["unverified"], 5)
        self.assertEqual(summary["updated"], 0)
        self.assertEqual(called, [])

    def test_skips_already_active_exhausted_inactive_and_other_providers(self) -> None:
        self._init_db(
            connections=[
                ("r-active", "jina-reader", "apikey", 1, make_conn_data("jina_fake_skip_01", test_status="active"), "t1"),
                (
                    "r-exhausted",
                    "jina-reader",
                    "apikey",
                    1,
                    make_conn_data(
                        "jina_fake_skip_02",
                        test_status="unavailable",
                        error_code=402,
                        last_error="InsufficientBalanceError: Account balance not enough",
                    ),
                    "t1",
                ),
                ("r-inactive", "jina-reader", "apikey", 0, make_conn_data("jina_fake_skip_03", test_status="untested"), "t1"),
                ("r-other-prov", "openai", "apikey", 1, make_conn_data("sk-other-provider-01", test_status="untested"), "t1"),
                ("r-other-auth", "jina-reader", "oauth", 1, make_conn_data("jina_fake_oauth_01", test_status="untested"), "t1"),
            ],
            pools=[("pool-1", 1, "active", make_pool_data("https://relay.example/api"))],
        )

        called = []

        def fake_transport(req: urllib.request.Request, _timeout: float) -> tuple[int, bytes]:
            called.append(req.full_url)
            return 200, ok_reader_body(tokens=10)

        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertEqual(summary["skipped"], 2)
        self.assertEqual(summary["verified"], 0)
        self.assertEqual(summary["unverified"], 0)
        self.assertEqual(called, [])

        self.assertEqual(json.loads(self._fetch_row("r-other-prov")["data"])["testStatus"], "untested")
        self.assertEqual(json.loads(self._fetch_row("r-other-auth")["data"])["testStatus"], "untested")
        self.assertEqual(self._fetch_row("r-inactive")["isActive"], 0)

    def test_verify_only_writes_nothing(self) -> None:
        self._init_db(
            connections=[
                ("r-1", "jina-reader", "apikey", 1, make_conn_data("jina_fake_vo_01", test_status="untested"), "t1"),
            ],
            pools=[("pool-1", 1, "active", make_pool_data("https://relay.example/api"))],
        )

        code, out, err = self._run_cli(
            "--verify-only",
            transport=lambda _req, _t: (200, ok_reader_body(tokens=77)),
        )
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertTrue(summary["verify_only"])
        self.assertEqual(summary["verified"], 1)
        self.assertEqual(summary["updated"], 0)
        self.assertEqual(summary["reported_tokens"], [77])
        self.assertEqual(json.loads(self._fetch_row("r-1")["data"])["testStatus"], "untested")

    def test_race_update_skips_modified_row(self) -> None:
        self._init_db(
            connections=[
                ("r-race", "jina-reader", "apikey", 1, make_conn_data("jina_fake_race_01", test_status="untested"), "t1"),
            ],
            pools=[("pool-1", 1, "active", make_pool_data("https://relay.example/api"))],
        )

        def racing_transport(_req: urllib.request.Request, _t: float) -> tuple[int, bytes]:
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute(
                    "UPDATE providerConnections SET updatedAt = ? WHERE id = ?",
                    ("t2-concurrent", "r-race"),
                )
                conn.commit()
            finally:
                conn.close()
            return 200, ok_reader_body(tokens=55)

        code, out, err = self._run_cli(transport=racing_transport)
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertEqual(summary["verified"], 1)
        self.assertEqual(summary["updated"], 0)
        self.assertEqual(summary["race_skipped"], 1)
        row = self._fetch_row("r-race")
        self.assertEqual(row["updatedAt"], "t2-concurrent")
        self.assertEqual(json.loads(row["data"])["testStatus"], "untested")

    def test_updater_lock_and_transaction_marker_skip_writes_and_no_lock_during_network(self) -> None:
        self._init_db(
            connections=[
                ("r-1", "jina-reader", "apikey", 1, make_conn_data("jina_fake_lock_01", test_status="untested"), "t1"),
            ],
            pools=[("pool-1", 1, "active", make_pool_data("https://relay.example/api"))],
        )

        # 1. Verify lock is NOT held during transport call.
        lock_free_during_network = []

        def check_lock_transport(_req: urllib.request.Request, _t: float) -> tuple[int, bytes]:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_free_during_network.append(True)
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                lock_free_during_network.append(False)
            finally:
                os.close(fd)
            return 200, ok_reader_body(tokens=33)

        code, out, err = self._run_cli("--verify-only", transport=check_lock_transport)
        self.assertEqual(code, 0, msg=err)
        self.assertEqual(lock_free_during_network, [True])

        # 2. Held updater lock skips writes cleanly.
        held_fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(held_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, out, err = self._run_cli(transport=lambda _r, _t: (200, ok_reader_body(tokens=33)))
        finally:
            fcntl.flock(held_fd, fcntl.LOCK_UN)
            os.close(held_fd)

        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertTrue(summary["write_skipped_updater_active"])
        self.assertEqual(summary["updated"], 0)
        self.assertEqual(json.loads(self._fetch_row("r-1")["data"])["testStatus"], "untested")

        # 3. Transaction marker skips writes cleanly.
        self.marker_path.write_text('{"active":true}', encoding="utf-8")
        code, out, err = self._run_cli(transport=lambda _r, _t: (200, ok_reader_body(tokens=33)))
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertTrue(summary["write_skipped_updater_active"])
        self.assertEqual(summary["updated"], 0)

    def test_invalid_workers_rejected(self) -> None:
        self._init_db(connections=[], pools=[])
        for bad_workers in ("0", "4"):
            code, out, err = self._run_cli(
                "--workers",
                bad_workers,
                transport=lambda _r, _t: (200, ok_reader_body(tokens=1)),
            )
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("invalid CLI arguments", err)

    def test_build_probe_request_headers_and_iana_marker(self) -> None:
        req = probe.build_probe_request("https://relay.example/cf", "jina_fake_build_0001")
        hdrs = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(hdrs.get("user-agent"), "node")
        self.assertEqual(hdrs.get("authorization"), "Bearer jina_fake_build_0001")
        self.assertEqual(
            json.loads((req.data or b"").decode("utf-8")),
            {"url": "https://www.iana.org/help/example-domains"},
        )
        self.assertEqual(probe.TEST_PAGE_URL, "https://www.iana.org/help/example-domains")
        self.assertEqual(probe.EXPECTED_CONTENT_MARKER, "Example Domains")

        # Singular "Example Domain" must not verify; "Example Domains" with 669 tokens verifies.
        self.assertEqual(
            probe.classify_probe_response(200, ok_reader_body(tokens=669, content="# Example Domain")),
            ("unverified", None),
        )
        self.assertEqual(
            probe.classify_probe_response(200, ok_reader_body(tokens=669, content="Title: Example Domains")),
            ("verified", 669),
        )

    def test_unknown_and_null_pools_accepted_error_rejected(self) -> None:
        self._init_db(
            connections=[
                ("r-act", "jina-reader", "apikey", 1, make_conn_data("jina_fake_pool_01", proxy_pool_id="pool-active"), "t1"),
                ("r-unk", "jina-reader", "apikey", 1, make_conn_data("jina_fake_pool_02", proxy_pool_id="pool-unknown"), "t1"),
                ("r-nil", "jina-reader", "apikey", 1, make_conn_data("jina_fake_pool_03", proxy_pool_id="pool-null"), "t1"),
                ("r-err", "jina-reader", "apikey", 1, make_conn_data("jina_fake_pool_04", proxy_pool_id="pool-error"), "t1"),
                ("r-unv", "jina-reader", "apikey", 1, make_conn_data("jina_fake_pool_05", proxy_pool_id="pool-unavail"), "t1"),
            ],
            pools=[
                ("pool-active", 1, "active", make_pool_data("https://cf-active.example/p", pool_type="cloudflare")),
                ("pool-unknown", 1, "unknown", make_pool_data("https://cf-unknown.example/p", pool_type="cloudflare")),
                ("pool-null", 1, None, make_pool_data("https://cf-null.example/p", pool_type="cloudflare")),
                ("pool-error", 1, "error", make_pool_data("https://cf-error.example/p", pool_type="cloudflare")),
                ("pool-unavail", 1, "unavailable", make_pool_data("https://cf-unavail.example/p", pool_type="cloudflare")),
            ],
        )

        probed_urls: list[str] = []

        def fake_transport(req: urllib.request.Request, _t: float) -> tuple[int, bytes]:
            probed_urls.append(req.full_url)
            return 200, ok_reader_body(tokens=669)

        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 0, msg=err)
        summary = json.loads(out)
        self.assertEqual(summary["verified"], 3)
        self.assertEqual(summary["unverified"], 2)
        self.assertEqual(summary["updated"], 3)
        self.assertEqual(
            set(probed_urls),
            {
                "https://cf-active.example/p",
                "https://cf-unknown.example/p",
                "https://cf-null.example/p",
            },
        )
        for row_id in ("r-act", "r-unk", "r-nil"):
            self.assertEqual(json.loads(self._fetch_row(row_id)["data"])["testStatus"], "active")
        for row_id in ("r-err", "r-unv"):
            self.assertEqual(json.loads(self._fetch_row(row_id)["data"])["testStatus"], "untested")

    def test_fake_key_as_name_and_apikey_never_leaked(self) -> None:
        secret_ok = "jina_fake_secret_name_key_ok_0001"
        secret_402 = "jina_fake_secret_name_key_402_002"
        secret_bad = "jina_fake_secret_name_key_bad_003"
        all_secrets = (secret_ok, secret_402, secret_bad)

        self._init_db(
            connections=[
                ("r-ok", "jina-reader", "apikey", 1, make_conn_data(secret_ok, proxy_pool_id="pool-unk"), "t1"),
                ("r-402", "jina-reader", "apikey", 1, make_conn_data(secret_402, proxy_pool_id="pool-unk"), "t1"),
                ("r-bad", "jina-reader", "apikey", 1, make_conn_data(secret_bad, proxy_pool_id="pool-unk"), "t1"),
            ],
            pools=[("pool-unk", 1, "unknown", make_pool_data("https://cf-secret.example/p", pool_type="cloudflare"))],
            name_from_apikey=True,
        )

        def fake_transport(req: urllib.request.Request, _t: float) -> tuple[int, bytes]:
            auth = req.get_header("Authorization") or ""
            if secret_ok in auth:
                return 200, ok_reader_body(tokens=669)
            if secret_402 in auth:
                return 402, json.dumps(
                    {
                        "code": 402,
                        "message": f"InsufficientBalanceError: Account balance not enough ({secret_402})",
                    }
                ).encode("utf-8")
            return 500, f"Upstream error mentioning {secret_bad}".encode("utf-8")

        # Normal run
        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 0, msg=err)
        for secret in all_secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)

        # Invalid args error path
        code, out, err = self._run_cli("--workers", "99", transport=fake_transport)
        self.assertEqual(code, 2)
        for secret in all_secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)

        # Corrupt DB error path
        self.db_path.write_text("corrupt-not-sqlite", encoding="utf-8")
        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 1)
        for secret in all_secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)

        # Missing DB error path
        self.db_path.unlink()
        code, out, err = self._run_cli(transport=fake_transport)
        self.assertEqual(code, 1)
        for secret in all_secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)


if __name__ == "__main__":
    unittest.main()
