#!/usr/bin/env python3
"""Unit tests for jina_pool_watchdog.py using fake SQLite DBs and fake keys."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import jina_pool_watchdog as watchdog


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
"""


def make_data_json(
    api_key: str,
    *,
    error_code: object = None,
    last_error: object = None,
    test_status: str = "active",
) -> str:
    payload: dict[str, object] = {
        "apiKey": api_key,
        "testStatus": test_status,
    }
    if error_code is not None:
        payload["errorCode"] = error_code
    if last_error is not None:
        payload["lastError"] = last_error
    return json.dumps(payload)


class JinaPoolWatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "data.sqlite"
        self.state_path = self.tmp_dir / "state" / "watchdog-state.json"
        self.lock_path = self.tmp_dir / "9router-update.lock"
        self.marker_path = self.tmp_dir / "transaction.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _create_db(
        self,
        rows: list[tuple[str, str, str, int, str]],
        *,
        name_from_apikey: bool = False,
    ) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(SCHEMA_SQL)
            for idx, (row_id, provider, auth_type, is_active, data_json) in enumerate(rows, start=1):
                row_name = f"conn-{idx}"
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
                        "2026-12-20T00:00:00.000Z",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def _fetch_ids(self) -> set[str]:
        conn = sqlite3.connect(str(self.db_path))
        try:
            rows = conn.execute("SELECT id FROM providerConnections").fetchall()
            return {r[0] for r in rows}
        finally:
            conn.close()

    def _run(self, *extra_args: str, now_ts: float = 1_700_000_000.0) -> tuple[int, str, str]:
        argv = [
            "--database",
            str(self.db_path),
            "--state",
            str(self.state_path),
            "--lock",
            str(self.lock_path),
            "--transaction-marker",
            str(self.marker_path),
            *extra_args,
        ]
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            code = watchdog.run_watchdog(argv, now_ts=now_ts)
        return code, stdout_buf.getvalue(), stderr_buf.getvalue()

    def test_delete_exhausted_only_and_count_accurately(self) -> None:
        fake_keys = [
            "jina_fake_exhausted_0001",
            "jina_fake_exhausted_0002",
            "jina_fake_other_provider_0003",
            "jina_fake_unknown_402_0004",
            "jina_fake_str_402_0005",
            "jina_fake_429_transient_0006",
            "jina_fake_401_0007",
            "jina_fake_disabled_healthy_0008",
            "jina_fake_untested_0009",
            "jina_fake_healthy_0010",
            "jina_fake_healthy_0011",
            "jina_fake_healthy_0012",
            "jina_fake_oauth_402_0013",
        ]
        rows = [
            # Confirmed exhausted (active=0 and active=1) -> MUST DELETE
            (
                "id-ex-1",
                "jina-reader",
                "apikey",
                0,
                make_data_json(
                    fake_keys[0],
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                    test_status="unavailable",
                ),
            ),
            (
                "id-ex-2",
                "jina-reader",
                "apikey",
                1,
                make_data_json(
                    fake_keys[1],
                    error_code=402,
                    last_error="Upstream InsufficientBalanceError - Account balance not enough to proceed",
                    test_status="unavailable",
                ),
            ),
            # Other provider with same 402 phrase -> MUST KEEP
            (
                "id-other-prov",
                "firecrawl",
                "apikey",
                0,
                make_data_json(
                    fake_keys[2],
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                    test_status="unavailable",
                ),
            ),
            # Ambiguous 402 without confirmed balance phrase -> MUST KEEP
            (
                "id-ambig-402",
                "jina-reader",
                "apikey",
                1,
                make_data_json(
                    fake_keys[3],
                    error_code=402,
                    last_error="Payment Required",
                    test_status="unavailable",
                ),
            ),
            # String errorCode "402" (not int 402) -> MUST KEEP
            (
                "id-str-402",
                "jina-reader",
                "apikey",
                1,
                make_data_json(
                    fake_keys[4],
                    error_code="402",
                    last_error="InsufficientBalanceError: Account balance not enough",
                    test_status="unavailable",
                ),
            ),
            # Transient 429 -> MUST KEEP and count as active
            (
                "id-429",
                "jina-reader",
                "apikey",
                1,
                make_data_json(
                    fake_keys[5],
                    error_code=429,
                    last_error="RateLimitError: too many requests",
                    test_status="error",
                ),
            ),
            # 401 -> MUST KEEP and count as active
            (
                "id-401",
                "jina-reader",
                "apikey",
                1,
                make_data_json(
                    fake_keys[6],
                    error_code=401,
                    last_error="Unauthorized",
                    test_status="error",
                ),
            ),
            # Disabled unexhausted -> MUST KEEP, not counted as active
            (
                "id-disabled-ok",
                "jina-reader",
                "apikey",
                0,
                make_data_json(fake_keys[7], test_status="active"),
            ),
            # Untested active -> MUST KEEP and count as active
            (
                "id-untested",
                "jina-reader",
                "apikey",
                1,
                json.dumps({"apiKey": fake_keys[8]}),
            ),
            # Malformed JSON active -> MUST KEEP and count as active
            (
                "id-malformed",
                "jina-reader",
                "apikey",
                1,
                "{not valid json",
            ),
            # Healthy active -> MUST KEEP
            ("id-ok-1", "jina-reader", "apikey", 1, make_data_json(fake_keys[9])),
            ("id-ok-2", "jina-reader", "apikey", 1, make_data_json(fake_keys[10])),
            # Non-apikey authType even with 402 -> MUST KEEP
            (
                "id-oauth",
                "jina-reader",
                "oauth",
                0,
                make_data_json(
                    fake_keys[12],
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                ),
            ),
        ]
        self._create_db(rows)

        code, out, err = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        # Remaining active jina-reader: id-ambig-402, id-str-402, id-429, id-401, id-untested, id-malformed, id-ok-1, id-ok-2 = 8 (>5)
        self.assertEqual(out, "")

        remaining = self._fetch_ids()
        self.assertNotIn("id-ex-1", remaining)
        self.assertNotIn("id-ex-2", remaining)
        self.assertEqual(
            remaining,
            {
                "id-other-prov",
                "id-ambig-402",
                "id-str-402",
                "id-429",
                "id-401",
                "id-disabled-ok",
                "id-untested",
                "id-malformed",
                "id-ok-1",
                "id-ok-2",
                "id-oauth",
            },
        )

        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(state["armed"])
        self.assertEqual(state["last_active_count"], 8)
        self.assertEqual(state["last_removed_count"], 2)
        mode = stat.S_IMODE(self.state_path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        # Ensure no fake keys or raw IDs leaked into state
        state_text = self.state_path.read_text(encoding="utf-8")
        for key in fake_keys:
            self.assertNotIn(key, state_text)
        self.assertNotIn("id-ex-1", state_text)

    def test_threshold_decrement_repeat_reminder_and_recovery(self) -> None:
        # Start with 6 active keys -> silent, armed=True
        rows = [
            (f"id-{i}", "jina-reader", "apikey", 1, make_data_json(f"jina_fake_key_{i:04d}"))
            for i in range(1, 7)
        ]
        self._create_db(rows)

        t0 = 1_700_000_000.0
        code, out, err = self._run(now_ts=t0)
        self.assertEqual((code, out, err), (0, "", ""))

        # Mark 1 key exhausted -> 5 active remaining -> alerts!
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "UPDATE providerConnections SET isActive = 0, data = ? WHERE id = 'id-6'",
            (
                make_data_json(
                    "jina_fake_key_0006",
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                ),
            ),
        )
        conn.commit()
        conn.close()

        code, out, err = self._run(now_ts=t0 + 300)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("Only 5 active API keys remain", out)
        self.assertIn("removed 1 exhausted", out)
        self.assertNotIn("jina_fake_key", out)
        self.assertNotIn("id-6", out)

        # Repeat at same count (5) after 5 min -> silent
        code, out, err = self._run(now_ts=t0 + 600)
        self.assertEqual((code, out, err), (0, "", ""))

        # Decrement to 4 -> re-alerts immediately
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "UPDATE providerConnections SET isActive = 0, data = ? WHERE id = 'id-5'",
            (
                make_data_json(
                    "jina_fake_key_0005",
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                ),
            ),
        )
        conn.commit()
        conn.close()

        code, out, err = self._run(now_ts=t0 + 900)
        self.assertEqual(code, 0)
        self.assertIn("Only 4 active API keys remain", out)
        self.assertIn("removed 1 exhausted", out)

        # Repeat at 4 before 6h -> silent
        code, out, err = self._run(now_ts=t0 + 900 + 3600)
        self.assertEqual((code, out, err), (0, "", ""))

        # After 6h (21600s) at 4 -> reminder alerts!
        code, out, err = self._run(now_ts=t0 + 900 + 6 * 3600)
        self.assertEqual(code, 0)
        self.assertIn("Only 4 active API keys remain", out)
        self.assertIn("removed 0 exhausted", out)

        # Recover to >5 (add 2 active keys -> 6 active) -> silent and resets
        conn = sqlite3.connect(str(self.db_path))
        for j in (10, 11):
            conn.execute(
                """
                INSERT INTO providerConnections
                (id, provider, authType, name, email, priority, isActive, data, createdAt, updatedAt)
                VALUES (?, 'jina-reader', 'apikey', ?, NULL, ?, 1, ?, '2026-12-20T00:00:00Z', '2026-12-20T00:00:00Z')
                """,
                (f"id-{j}", f"conn-{j}", j, make_data_json(f"jina_fake_key_{j:04d}")),
            )
        conn.commit()
        conn.close()

        code, out, err = self._run(now_ts=t0 + 900 + 6 * 3600 + 300)
        self.assertEqual((code, out, err), (0, "", ""))

        # Drop back to 5 -> alerts again because recovery reset suppression
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("DELETE FROM providerConnections WHERE id = 'id-11'")
        conn.commit()
        conn.close()

        code, out, err = self._run(now_ts=t0 + 900 + 6 * 3600 + 600)
        self.assertEqual(code, 0)
        self.assertIn("Only 5 active API keys remain", out)

    def test_staged_inactive_silent_and_zero_pool_alerts(self) -> None:
        # Staged inactive: 3 rows isActive=0, never armed -> silent, armed=False
        rows = [
            (f"id-staged-{i}", "jina-reader", "apikey", 0, make_data_json(f"jina_fake_staged_{i:04d}"))
            for i in range(1, 4)
        ]
        self._create_db(rows)

        code, out, err = self._run(now_ts=1_700_000_000.0)
        self.assertEqual((code, out, err), (0, "", ""))
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertFalse(state["armed"])

        # Now activate 1 key, then exhaust it -> armed becomes True and depletion to 0 alerts
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE providerConnections SET isActive = 1 WHERE id = 'id-staged-1'")
        conn.commit()
        conn.close()

        code, out, err = self._run(now_ts=1_700_000_300.0)
        self.assertEqual(code, 0)
        self.assertIn("Only 1 active API key remains", out)

        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "UPDATE providerConnections SET isActive = 0, data = ? WHERE id = 'id-staged-1'",
            (
                make_data_json(
                    "jina_fake_staged_0001",
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                ),
            ),
        )
        conn.commit()
        conn.close()

        code, out, err = self._run(now_ts=1_700_000_600.0)
        self.assertEqual(code, 0)
        self.assertIn("Only 0 active API keys remain", out)
        self.assertIn("removed 1 exhausted", out)

    def test_empty_database_zero_keys_alerts_immediately(self) -> None:
        self._create_db([])
        code, out, err = self._run(now_ts=1_700_000_000.0)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("Only 0 active API keys remain", out)

    def test_dry_run_makes_no_db_or_state_changes(self) -> None:
        rows = [
            (
                "id-ex",
                "jina-reader",
                "apikey",
                1,
                make_data_json(
                    "jina_fake_dry_0001",
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                ),
            ),
            ("id-ok", "jina-reader", "apikey", 1, make_data_json("jina_fake_dry_0002")),
        ]
        self._create_db(rows)

        code, out, err = self._run("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("Dry run:", out)
        self.assertIn("active=1", out)
        self.assertIn("would_remove=1", out)
        self.assertNotIn("jina_fake_dry", out)
        self.assertNotIn("id-ex", out)
        self.assertEqual(self._fetch_ids(), {"id-ex", "id-ok"})
        self.assertFalse(self.state_path.exists())

    def test_lock_held_and_transaction_marker_skip_quietly(self) -> None:
        rows = [
            (
                "id-ex",
                "jina-reader",
                "apikey",
                0,
                make_data_json(
                    "jina_fake_lock_0001",
                    error_code=402,
                    last_error="InsufficientBalanceError: Account balance not enough",
                ),
            ),
        ]
        self._create_db(rows)

        # Case 1: transaction marker exists
        self.marker_path.write_text('{"active": true}\n', encoding="utf-8")
        code, out, err = self._run()
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(self._fetch_ids(), {"id-ex"})
        self.marker_path.unlink()

        # Case 2: exclusive flock held by another process/descriptor
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, out, err = self._run()
            self.assertEqual((code, out, err), (0, "", ""))
            self.assertEqual(self._fetch_ids(), {"id-ex"})
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_invalid_db_safe_failure_and_no_state_advance(self) -> None:
        # Missing DB
        code, out, err = self._run()
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual(err.strip(), watchdog.ERR_DB_MISSING)
        self.assertFalse(self.state_path.exists())

        # Corrupt / non-SQLite DB
        self.db_path.write_text("not a sqlite file", encoding="utf-8")
        code, out, err = self._run()
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual(err.strip(), watchdog.ERR_DB_INVALID)
        self.assertFalse(self.state_path.exists())

    def test_corrupt_state_rebuilds_without_silently_skipping_alerts(self) -> None:
        rows = [
            ("id-1", "jina-reader", "apikey", 1, make_data_json("jina_fake_corrupt_0001")),
        ]
        self._create_db(rows)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text("{corrupt json", encoding="utf-8")

        code, out, err = self._run(now_ts=1_700_000_000.0)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("Only 1 active API key remains", out)
        rebuilt = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(rebuilt["armed"])
        self.assertEqual(rebuilt["last_active_count"], 1)

    def test_fake_key_as_name_and_apikey_never_leaked_including_errors(self) -> None:
        secret_active = "jina_watchdog_secret_name_key_0001"
        secret_exhausted = "jina_watchdog_secret_name_key_0002"
        secrets = (secret_active, secret_exhausted)

        self._create_db(
            [
                ("id-ok", "jina-reader", "apikey", 1, make_data_json(secret_active)),
                (
                    "id-ex",
                    "jina-reader",
                    "apikey",
                    1,
                    make_data_json(
                        secret_exhausted,
                        error_code=402,
                        last_error="InsufficientBalanceError: Account balance not enough",
                    ),
                ),
            ],
            name_from_apikey=True,
        )

        # Dry-run
        code, out, err = self._run("--dry-run")
        self.assertEqual(code, 0)
        for secret in secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)

        # Normal run with pruning + low-pool alert
        code, out, err = self._run(now_ts=1_700_000_000.0)
        self.assertEqual(code, 0)
        self.assertIn("Only 1 active API key remains", out)
        state_text = self.state_path.read_text(encoding="utf-8")
        for secret in secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)
            self.assertNotIn(secret, state_text)

        # Invalid threshold error path
        code, out, err = self._run("--threshold", "-1")
        self.assertNotEqual(code, 0)
        for secret in secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)

        # Unwritable state file error path
        blocking_file = self.tmp_dir / "not-a-dir"
        blocking_file.write_text("x", encoding="utf-8")
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
            code = watchdog.run_watchdog(
                [
                    "--database",
                    str(self.db_path),
                    "--state",
                    str(blocking_file / "state.json"),
                    "--lock",
                    str(self.lock_path),
                    "--transaction-marker",
                    str(self.marker_path),
                ],
                now_ts=1_700_000_300.0,
            )
        self.assertNotEqual(code, 0)
        for secret in secrets:
            self.assertNotIn(secret, stdout_buf.getvalue())
            self.assertNotIn(secret, stderr_buf.getvalue())

        # Corrupt DB error path
        self.db_path.write_text("corrupt", encoding="utf-8")
        code, out, err = self._run()
        self.assertNotEqual(code, 0)
        for secret in secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)

        # Missing DB error path
        self.db_path.unlink()
        code, out, err = self._run()
        self.assertNotEqual(code, 0)
        for secret in secrets:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, err)


if __name__ == "__main__":
    unittest.main()
