#!/usr/bin/env python3
"""Unit tests for replace_jina_keys.py using synthetic SQLite databases and fake keys."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent / "replace_jina_keys.py"

SCHEMA_SQL = """
CREATE TABLE providerConnections (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    authType TEXT NOT NULL,
    name TEXT,
    email TEXT,
    priority INTEGER,
    isActive INTEGER DEFAULT 1,
    data TEXT NOT NULL,
    createdAt TEXT NOT NULL,
    updatedAt TEXT NOT NULL
);

CREATE TABLE proxyPools (
    id TEXT PRIMARY KEY,
    isActive INTEGER DEFAULT 1,
    testStatus TEXT,
    data TEXT NOT NULL,
    createdAt TEXT NOT NULL,
    updatedAt TEXT NOT NULL
);
"""


def fake_key(idx: int) -> str:
    """Generate a synthetic non-secret test key."""
    return f"jina_synthetic_test_key_{idx:04d}"


def seed_database(db_path: Path) -> list[dict]:
    """Create synthetic 9Router SQLite DB with 32 jina-reader rows and unrelated providers."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL)

    pools = [
        {
            "connectionProxyEnabled": False,
            "connectionProxyUrl": f"http://proxy-{pool_idx}.invalid:8080",
            "connectionNoProxy": "localhost,127.0.0.1",
            "proxyPoolId": f"pool-{pool_idx}",
            "unsafeExtra": "should-not-be-copied",
        }
        for pool_idx in range(1, 6)
    ]

    old_jina_rows = []
    for i in range(1, 33):
        pool = pools[(i - 1) % len(pools)]
        data_obj = {
            "apiKey": f"jina_old_synthetic_key_{i:04d}",
            "testStatus": "failed" if i % 3 == 0 else "active",
            "providerSpecificData": pool,
            "modelLock_webfetch:jina-reader": True,
            "lastError": "402 Payment Required",
            "errorCode": 402,
            "lastErrorAt": "2026-12-20T00:00:00.000Z",
            "backoffLevel": 3,
            "rateLimitedUntil": "2026-12-21T00:00:00.000Z",
        }
        row = {
            "id": f"old-jina-{i:02d}",
            "provider": "jina-reader",
            "authType": "apikey",
            "name": f"Old Jina {i:02d}",
            "email": None,
            "priority": i,
            "isActive": 1,
            "data": json.dumps(data_obj),
            "createdAt": "2026-01-01T00:00:00.000Z",
            "updatedAt": "2026-12-20T00:00:00.000Z",
        }
        old_jina_rows.append(row)
        conn.execute(
            """
            INSERT INTO providerConnections (
                id, provider, authType, name, email, priority, isActive, data, createdAt, updatedAt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"],
                row["provider"],
                row["authType"],
                row["name"],
                row["email"],
                row["priority"],
                row["isActive"],
                row["data"],
                row["createdAt"],
                row["updatedAt"],
            ),
        )

    other_rows = [
        (
            "other-jina-ai-1",
            "jina-ai",
            "apikey",
            "Jina AI Primary",
            None,
            1,
            1,
            json.dumps({"apiKey": "jina_ai_untouched_0001", "testStatus": "active"}),
            "2026-01-01T00:00:00.000Z",
            "2026-12-20T00:00:00.000Z",
        ),
        (
            "other-codex-1",
            "codex",
            "oauth",
            "Codex Inactive",
            "ops@example.invalid",
            2,
            0,
            json.dumps({"accessToken": "synthetic-token"}),
            "2026-01-01T00:00:00.000Z",
            "2026-12-20T00:00:00.000Z",
        ),
    ]
    conn.executemany(
        """
        INSERT INTO providerConnections (
            id, provider, authType, name, email, priority, isActive, data, createdAt, updatedAt
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        other_rows,
    )

    proxy_pool_rows = []
    # 6 healthy active relay pools (5 previously used + pool-6 new), alternating vercel/cloudflare
    for pool_idx in range(1, 7):
        relay_type = "vercel" if pool_idx % 2 == 1 else "cloudflare"
        proxy_pool_rows.append(
            (
                f"pool-{pool_idx}",
                1,
                "active",
                json.dumps(
                    {
                        "type": relay_type,
                        "proxyUrl": f"https://relay-{pool_idx}.example.invalid/fetch",
                        "secret": f"relay_secret_{pool_idx}",
                    }
                ),
                f"2026-01-0{pool_idx}T00:00:00.000Z",
                "2026-12-20T00:00:00.000Z",
            )
        )
    # 3 enabled pools with testStatus='unknown' (must be excluded)
    for idx in range(1, 4):
        proxy_pool_rows.append(
            (
                f"pool-unknown-{idx}",
                1,
                "unknown",
                json.dumps({"type": "vercel", "url": f"https://unknown-{idx}.example.invalid/fetch"}),
                f"2026-02-0{idx}T00:00:00.000Z",
                "2026-12-20T00:00:00.000Z",
            )
        )
    # 1 disabled pool with testStatus='active' (must be excluded)
    proxy_pool_rows.append(
        (
            "pool-disabled-1",
            0,
            "active",
            json.dumps({"type": "cloudflare", "url": "https://disabled-1.example.invalid/fetch"}),
            "2026-02-10T00:00:00.000Z",
            "2026-12-20T00:00:00.000Z",
        )
    )
    # 1 enabled active pool with unsupported type (must be excluded)
    proxy_pool_rows.append(
        (
            "pool-http-1",
            1,
            "active",
            json.dumps({"type": "http", "proxyUrl": "http://http-1.example.invalid:8080"}),
            "2026-02-11T00:00:00.000Z",
            "2026-12-20T00:00:00.000Z",
        )
    )
    # 1 enabled active relay pool with empty proxyUrl (must be excluded)
    proxy_pool_rows.append(
        (
            "pool-empty-url-1",
            1,
            "active",
            json.dumps({"type": "vercel", "proxyUrl": "   "}),
            "2026-02-12T00:00:00.000Z",
            "2026-12-20T00:00:00.000Z",
        )
    )
    # 1 enabled active relay pool with legacy/wrong key "url" and no "proxyUrl" (must be excluded)
    proxy_pool_rows.append(
        (
            "pool-wrong-key-1",
            1,
            "active",
            json.dumps({"type": "cloudflare", "url": "https://wrong-key-1.example.invalid/fetch"}),
            "2026-02-13T00:00:00.000Z",
            "2026-12-20T00:00:00.000Z",
        )
    )
    conn.executemany(
        """
        INSERT INTO proxyPools (id, isActive, testStatus, data, createdAt, updatedAt)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        proxy_pool_rows,
    )
    conn.commit()
    conn.close()
    return old_jina_rows


class ReplaceJinaKeysTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.db_path = self.root / "9router.sqlite"
        self.backup_path = self.root / "backup.json"
        self.old_rows = seed_database(self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def run_cli(self, args: list[str], stdin_text: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args],
            input=stdin_text,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_replace_dedup_stage_inactive_and_backup_0600(self) -> None:
        keys = [fake_key(i) for i in range(1, 20)]
        # 20 lines with 1 duplicate (key 5 repeated) -> 19 unique
        lines_input = keys[:10] + [keys[4]] + keys[10:]
        self.assertEqual(len(lines_input), 20)

        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "19",
            ],
            stdin_text="\n".join(lines_input) + "\n",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["removed"], 32)
        self.assertEqual(summary["inserted"], 19)
        self.assertEqual(summary["duplicates"], 1)
        self.assertEqual(summary["active"], 0)
        self.assertEqual(summary["backup"], str(self.backup_path))
        self.assertEqual(summary["relayPoolsSelected"], 3)
        self.assertEqual(
            summary["relayAssignments"],
            {
                "pool-2": 7,
                "pool-4": 6,
                "pool-6": 6,
            },
        )

        # Never leak keys or relay/proxy URLs in stdout or stderr
        for k in keys:
            self.assertNotIn(k, proc.stdout)
            self.assertNotIn(k, proc.stderr)
        self.assertNotIn("example.invalid", proc.stdout)
        self.assertNotIn("example.invalid", proc.stderr)
        self.assertNotIn("http://", proc.stdout)
        self.assertNotIn("https://", proc.stdout)
        self.assertNotIn("relay_secret", proc.stdout)

        # Backup file permissions must be 0600 and contain exact 32 old rows
        mode = stat.S_IMODE(os.stat(self.backup_path).st_mode)
        self.assertEqual(mode, 0o600)
        backup_data = json.loads(self.backup_path.read_text(encoding="utf-8"))
        self.assertEqual(backup_data["count"], 32)
        self.assertEqual(backup_data["rows"], self.old_rows)

        # Verify DB state
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        jina_rows = conn.execute(
            "SELECT * FROM providerConnections WHERE provider = 'jina-reader' ORDER BY priority ASC"
        ).fetchall()
        self.assertEqual(len(jina_rows), 19)

        assigned_pools: list[str] = []
        for idx, row in enumerate(jina_rows, start=1):
            self.assertEqual(row["authType"], "apikey")
            self.assertEqual(row["name"], keys[idx - 1])
            self.assertIsNone(row["email"])
            self.assertEqual(row["priority"], idx)
            self.assertEqual(row["isActive"], 0)

            data_obj = json.loads(row["data"])
            self.assertEqual(data_obj["apiKey"], keys[idx - 1])
            self.assertEqual(data_obj["testStatus"], "untested")
            for forbidden_key in (
                "modelLock_webfetch:jina-reader",
                "lastError",
                "errorCode",
                "lastErrorAt",
                "backoffLevel",
                "rateLimitedUntil",
            ):
                self.assertNotIn(forbidden_key, data_obj)

            psd = data_obj["providerSpecificData"]
            expected_pool = f"pool-{(((idx - 1) % 3) + 1) * 2}"
            assigned_pools.append(psd["proxyPoolId"])
            self.assertEqual(psd["proxyPoolId"], expected_pool)
            self.assertEqual(psd["connectionProxyEnabled"], False)
            self.assertEqual(psd["connectionProxyUrl"], "http://proxy-1.invalid:8080")
            self.assertEqual(psd["connectionNoProxy"], "localhost,127.0.0.1")
            self.assertNotIn("unsafeExtra", psd)

        self.assertIn("pool-6", assigned_pools)

        # proxyPools table untouched
        pool_count = conn.execute("SELECT COUNT(*) FROM proxyPools").fetchone()[0]
        self.assertEqual(pool_count, 13)

        # Unrelated providers untouched
        other_rows = conn.execute(
            "SELECT id, provider, isActive, data FROM providerConnections WHERE provider != 'jina-reader' ORDER BY id"
        ).fetchall()
        self.assertEqual(len(other_rows), 2)
        self.assertEqual(other_rows[0]["provider"], "codex")
        self.assertEqual(other_rows[0]["isActive"], 0)
        self.assertEqual(other_rows[1]["provider"], "jina-ai")
        self.assertEqual(other_rows[1]["isActive"], 1)
        conn.close()

    def test_json_input_format_and_activation(self) -> None:
        keys = [fake_key(i) for i in range(1, 6)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "5",
                "--input-format",
                "json",
            ],
            stdin_text=json.dumps(keys + [keys[0]]),
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["inserted"], 5)
        self.assertEqual(summary["duplicates"], 1)

        # Activation with wrong expected count must fail without activating
        bad_act = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--expected-count",
                "6",
                "--activate",
            ]
        )
        self.assertNotEqual(bad_act.returncode, 0)

        conn = sqlite3.connect(str(self.db_path))
        active_before = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader' AND isActive = 1"
        ).fetchone()[0]
        self.assertEqual(active_before, 0)
        conn.close()

        # Activation with exact expected count succeeds
        good_act = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--expected-count",
                "5",
                "--activate",
            ]
        )
        self.assertEqual(good_act.returncode, 0, msg=good_act.stderr)
        act_summary = json.loads(good_act.stdout)
        self.assertEqual(act_summary["activated"], 5)

        conn = sqlite3.connect(str(self.db_path))
        active_after = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader' AND isActive = 1"
        ).fetchone()[0]
        codex_active = conn.execute(
            "SELECT isActive FROM providerConnections WHERE id = 'other-codex-1'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(active_after, 5)
        self.assertEqual(codex_active, 0)

    def test_count_mismatch_is_atomic(self) -> None:
        keys = [fake_key(i) for i in range(1, 5)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "5",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.backup_path.exists())

        conn = sqlite3.connect(str(self.db_path))
        count = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 32)

    def test_empty_or_missing_proxy_url_relays_rejected(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        # Clear proxyUrl on the 6 healthy pools (leaving only empty proxyUrl or wrong-key "url" pools active).
        conn.execute(
            """
            UPDATE proxyPools
            SET data = json_object('type', json_extract(data, '$.type'), 'proxyUrl', '')
            WHERE id LIKE 'pool-%' AND id NOT IN ('pool-wrong-key-1', 'pool-empty-url-1')
            """
        )
        conn.commit()
        conn.close()

        keys = [fake_key(i) for i in range(1, 20)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "19",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("No healthy active relay pools", proc.stderr)
        self.assertFalse(self.backup_path.exists())

        conn = sqlite3.connect(str(self.db_path))
        count = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 32)

    def test_backup_collision_is_atomic(self) -> None:
        self.backup_path.write_text("existing-backup", encoding="utf-8")
        keys = [fake_key(i) for i in range(1, 4)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "3",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.backup_path.read_text(encoding="utf-8"), "existing-backup")

        conn = sqlite3.connect(str(self.db_path))
        count = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 32)

    def test_empty_or_missing_proxy_url_relays_rejected(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        # Clear proxyUrl on the 6 healthy pools (leaving only empty proxyUrl or wrong-key "url" pools active).
        conn.execute(
            """
            UPDATE proxyPools
            SET data = json_object('type', json_extract(data, '$.type'), 'proxyUrl', '')
            WHERE id LIKE 'pool-%' AND id NOT IN ('pool-wrong-key-1', 'pool-empty-url-1')
            """
        )
        conn.commit()
        conn.close()

        keys = [fake_key(i) for i in range(1, 20)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "19",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("No healthy active relay pools", proc.stderr)
        self.assertFalse(self.backup_path.exists())

        conn = sqlite3.connect(str(self.db_path))
        count = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 32)

    def test_invalid_key_rejected_without_printing_key(self) -> None:
        bad_secret = "not_a_jina_prefix_SECRET_VALUE_999"
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "1",
            ],
            stdin_text=bad_secret + "\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(bad_secret, proc.stdout)
        self.assertNotIn(bad_secret, proc.stderr)
        self.assertFalse(self.backup_path.exists())

    def test_empty_stdin_rejected(self) -> None:
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "1",
            ],
            stdin_text="\n   \n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.backup_path.exists())

    def test_zero_healthy_relays_fails_atomically(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE proxyPools SET testStatus = 'error' WHERE testStatus = 'active'")
        conn.commit()
        conn.close()

        keys = [fake_key(i) for i in range(1, 20)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "19",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("No healthy active relay pools", proc.stderr)
        self.assertFalse(self.backup_path.exists())

        conn = sqlite3.connect(str(self.db_path))
        count = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 32)

    def test_cloudflare_preferred_with_active_unknown_null_and_http_rejected(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("DELETE FROM proxyPools")
        conn.executemany(
            """
            INSERT INTO proxyPools (id, isActive, testStatus, data, createdAt, updatedAt)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "cf-active",
                    1,
                    "active",
                    json.dumps({"type": "cloudflare", "proxyUrl": "https://cf-1.example.invalid/r"}),
                    "2026-01-01T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "cf-unknown",
                    1,
                    "unknown",
                    json.dumps({"type": "cloudflare", "proxyUrl": "https://cf-2.example.invalid/r"}),
                    "2026-01-02T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "cf-null",
                    1,
                    None,
                    json.dumps({"type": "cloudflare", "proxyUrl": "https://cf-3.example.invalid/r"}),
                    "2026-01-03T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "cf-error",
                    1,
                    "error",
                    json.dumps({"type": "cloudflare", "proxyUrl": "https://cf-err.example.invalid/r"}),
                    "2026-01-04T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "cf-http",
                    1,
                    "active",
                    json.dumps({"type": "cloudflare", "proxyUrl": "http://cf-http.example.invalid/r"}),
                    "2026-01-05T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "cf-off",
                    0,
                    "active",
                    json.dumps({"type": "cloudflare", "proxyUrl": "https://cf-off.example.invalid/r"}),
                    "2026-01-06T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "vc-active",
                    1,
                    "active",
                    json.dumps({"type": "vercel", "proxyUrl": "https://vc-1.example.invalid/r"}),
                    "2026-01-07T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
            ],
        )
        conn.commit()
        conn.close()

        keys = [fake_key(i) for i in range(1, 7)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "6",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["relayPoolsSelected"], 3)
        self.assertEqual(
            summary["relayAssignments"],
            {"cf-active": 2, "cf-unknown": 2, "cf-null": 2},
        )

        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT name, data FROM providerConnections WHERE provider = 'jina-reader' ORDER BY priority ASC"
        ).fetchall()
        conn.close()
        self.assertEqual(
            [json.loads(r["data"])["providerSpecificData"]["proxyPoolId"] for r in rows],
            ["cf-active", "cf-unknown", "cf-null", "cf-active", "cf-unknown", "cf-null"],
        )
        self.assertEqual([r["name"] for r in rows], keys)

    def test_vercel_fallback_only_when_no_usable_cloudflare_pool(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("DELETE FROM proxyPools")
        conn.executemany(
            """
            INSERT INTO proxyPools (id, isActive, testStatus, data, createdAt, updatedAt)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "cf-error",
                    1,
                    "error",
                    json.dumps({"type": "cloudflare", "proxyUrl": "https://cf-err.example.invalid/r"}),
                    "2026-01-01T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "cf-off",
                    0,
                    "active",
                    json.dumps({"type": "cloudflare", "proxyUrl": "https://cf-off.example.invalid/r"}),
                    "2026-01-02T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "vc-active-1",
                    1,
                    "active",
                    json.dumps({"type": "vercel", "proxyUrl": "https://vc-1.example.invalid/r"}),
                    "2026-01-03T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "vc-unknown",
                    1,
                    "unknown",
                    json.dumps({"type": "vercel", "proxyUrl": "https://vc-unk.example.invalid/r"}),
                    "2026-01-04T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "vc-null",
                    1,
                    None,
                    json.dumps({"type": "vercel", "proxyUrl": "https://vc-null.example.invalid/r"}),
                    "2026-01-05T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
                (
                    "vc-active-2",
                    1,
                    "active",
                    json.dumps({"type": "vercel", "proxyUrl": "https://vc-2.example.invalid/r"}),
                    "2026-01-06T00:00:00.000Z",
                    "2026-12-20T00:00:00.000Z",
                ),
            ],
        )
        conn.commit()
        conn.close()

        keys = [fake_key(i) for i in range(1, 5)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "4",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["relayPoolsSelected"], 2)
        self.assertEqual(summary["relayAssignments"], {"vc-active-1": 2, "vc-active-2": 2})

    def test_fake_key_as_name_and_apikey_never_leaked_including_errors(self) -> None:
        old_secret = "jina_old_secret_name_and_key_0001"
        new_secret_1 = "jina_new_secret_name_and_key_0001"
        new_secret_2 = "jina_new_secret_name_and_key_0002"
        all_secrets = (old_secret, new_secret_1, new_secret_2)

        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "UPDATE providerConnections SET name = ?, data = ? WHERE id = 'old-jina-01'",
            (old_secret, json.dumps({"apiKey": old_secret, "testStatus": "active"})),
        )
        conn.commit()
        conn.close()

        # Success replace
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "2",
            ],
            stdin_text=f"{new_secret_1}\n{new_secret_2}\n",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        for secret in all_secrets:
            self.assertNotIn(secret, proc.stdout)
            self.assertNotIn(secret, proc.stderr)

        # Success activate
        act_proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--expected-count",
                "2",
                "--activate",
            ]
        )
        self.assertEqual(act_proc.returncode, 0, msg=act_proc.stderr)
        for secret in all_secrets:
            self.assertNotIn(secret, act_proc.stdout)
            self.assertNotIn(secret, act_proc.stderr)

        # Error paths: backup collision, count mismatch, activation mismatch, corrupt DB, missing DB
        error_runs = [
            (
                ["--database", str(self.db_path), "--backup", str(self.backup_path), "--expected-count", "2"],
                f"{new_secret_1}\n{new_secret_2}\n",
            ),
            (
                ["--database", str(self.db_path), "--backup", str(self.root / "b2.json"), "--expected-count", "99"],
                f"{new_secret_1}\n{new_secret_2}\n",
            ),
            (
                ["--database", str(self.db_path), "--expected-count", "99", "--activate"],
                None,
            ),
        ]
        for args, stdin_text in error_runs:
            err_proc = self.run_cli(args, stdin_text=stdin_text)
            self.assertNotEqual(err_proc.returncode, 0)
            for secret in all_secrets:
                self.assertNotIn(secret, err_proc.stdout)
                self.assertNotIn(secret, err_proc.stderr)

        self.db_path.write_text("not-sqlite", encoding="utf-8")
        corrupt_proc = self.run_cli(
            ["--database", str(self.db_path), "--backup", str(self.root / "b3.json"), "--expected-count", "1"],
            stdin_text=f"{new_secret_1}\n",
        )
        self.assertNotEqual(corrupt_proc.returncode, 0)
        for secret in all_secrets:
            self.assertNotIn(secret, corrupt_proc.stdout)
            self.assertNotIn(secret, corrupt_proc.stderr)

        self.db_path.unlink()
        missing_proc = self.run_cli(
            ["--database", str(self.db_path), "--backup", str(self.root / "b4.json"), "--expected-count", "1"],
            stdin_text=f"{new_secret_1}\n",
        )
        self.assertNotEqual(missing_proc.returncode, 0)
        for secret in all_secrets:
            self.assertNotIn(secret, missing_proc.stdout)
            self.assertNotIn(secret, missing_proc.stderr)

    def test_empty_or_missing_proxy_url_relays_rejected(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        # Clear proxyUrl on the 6 healthy pools (leaving only empty proxyUrl or wrong-key "url" pools active).
        conn.execute(
            """
            UPDATE proxyPools
            SET data = json_object('type', json_extract(data, '$.type'), 'proxyUrl', '')
            WHERE id LIKE 'pool-%' AND id NOT IN ('pool-wrong-key-1', 'pool-empty-url-1')
            """
        )
        conn.commit()
        conn.close()

        keys = [fake_key(i) for i in range(1, 20)]
        proc = self.run_cli(
            [
                "--database",
                str(self.db_path),
                "--backup",
                str(self.backup_path),
                "--expected-count",
                "19",
            ],
            stdin_text="\n".join(keys) + "\n",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("No healthy active relay pools", proc.stderr)
        self.assertFalse(self.backup_path.exists())

        conn = sqlite3.connect(str(self.db_path))
        count = conn.execute(
            "SELECT COUNT(*) FROM providerConnections WHERE provider = 'jina-reader'"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 32)


if __name__ == "__main__":
    unittest.main()
