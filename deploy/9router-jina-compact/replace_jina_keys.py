#!/usr/bin/env python3
"""Stage replacement Jina Reader API keys in 9Router's SQLite database.

Default mode reads keys from stdin, backs up existing jina-reader rows to a
0600 JSON file (refusing to overwrite), replaces them atomically with staged
inactive rows (isActive=0) preserving only safe proxy settings in priority
rotation, and verifies counts before committing.

Activation mode (--activate) is a separate post-deploy step that activates
the staged jina-reader rows only if the row count matches --expected-count.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import uuid
from typing import Any

PROVIDER = "jina-reader"
AUTH_TYPE = "apikey"
SAFE_PROXY_BASE_KEYS = (
    "connectionProxyEnabled",
    "connectionProxyUrl",
    "connectionNoProxy",
)
SAFE_PROXY_KEYS = SAFE_PROXY_BASE_KEYS + ("proxyPoolId",)
ALLOWED_RELAY_TYPES = frozenset({"vercel", "cloudflare"})
CLOUDFLARE_USABLE_STATUSES = frozenset({"active", "unknown", None})
KEY_PATTERN = re.compile(r"^jina_[A-Za-z0-9._-]{11,507}$")


class SafeCliError(Exception):
    """Error whose message is guaranteed not to contain secret key material."""


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 millisecond Z format."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def validate_key(raw_key: str) -> str:
    """Validate a single Jina API key without echoing it in errors."""
    if not isinstance(raw_key, str):
        raise SafeCliError("Invalid key type: expected string.")
    if raw_key != raw_key.strip():
        raise SafeCliError("Invalid key format: leading or trailing whitespace is not allowed.")
    if not raw_key:
        raise SafeCliError("Invalid key format: empty key.")
    if not KEY_PATTERN.fullmatch(raw_key):
        raise SafeCliError("Invalid key format: must start with 'jina_' and contain only valid token characters.")
    return raw_key


def read_keys_from_stdin(input_format: str) -> tuple[list[str], int]:
    """Read and deduplicate keys from stdin while preserving order.

    Returns (unique_keys, duplicate_count).
    """
    raw_text = sys.stdin.read()
    if not raw_text or not raw_text.strip():
        raise SafeCliError("Empty stdin: no keys provided.")

    if input_format == "json":
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise SafeCliError(f"Malformed JSON input at line {exc.lineno}, column {exc.colno}.") from None
        if not isinstance(parsed, list) or not parsed:
            raise SafeCliError("JSON input must be a non-empty array of key strings.")
        raw_items = parsed
    elif input_format == "lines":
        raw_items = raw_text.splitlines()
        if not raw_items:
            raise SafeCliError("Empty stdin: no key lines provided.")
    else:
        raise SafeCliError("Unsupported input format.")

    unique_keys: list[str] = []
    seen: set[str] = set()
    duplicates = 0

    for idx, item in enumerate(raw_items, start=1):
        try:
            key = validate_key(item)
        except SafeCliError as exc:
            raise SafeCliError(f"Line/item {idx}: {exc}") from None
        if key in seen:
            duplicates += 1
        else:
            seen.add(key)
            unique_keys.append(key)

    return unique_keys, duplicates


def extract_base_proxy_config(old_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract safe base proxy defaults from prior jina-reader provider config."""
    for row in old_rows:
        raw_data = row.get("data")
        if not isinstance(raw_data, str):
            continue
        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        psd = parsed.get("providerSpecificData")
        if not isinstance(psd, dict):
            continue

        base_psd = {k: psd[k] for k in SAFE_PROXY_BASE_KEYS if k in psd}
        if base_psd or "proxyPoolId" in psd:
            base_psd.setdefault("connectionProxyEnabled", False)
            return base_psd

    return {"connectionProxyEnabled": False}


def is_usable_https_url(raw_url: Any) -> str | None:
    """Return normalized HTTPS URL string if usable, else None."""
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    try:
        parsed = urllib.parse.urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if not parsed.netloc or not parsed.hostname:
        return None
    return cleaned


def select_healthy_relay_pools(conn: sqlite3.Connection) -> list[str]:
    """Select active usable HTTPS relay pool IDs (Cloudflare first, Vercel fallback)."""
    rows = conn.execute(
        """
        SELECT id, isActive, testStatus, data
        FROM proxyPools
        WHERE isActive = 1
        ORDER BY createdAt ASC, id ASC
        """
    ).fetchall()

    cloudflare_pools: list[str] = []
    vercel_pools: list[str] = []
    for row in rows:
        pool_id = row["id"]
        if not isinstance(pool_id, str) or not pool_id:
            continue
        if row["isActive"] != 1:
            continue
        raw_data = row["data"]
        if not isinstance(raw_data, str):
            continue
        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        pool_type = parsed.get("type")
        if pool_type not in ALLOWED_RELAY_TYPES:
            continue
        if is_usable_https_url(parsed.get("proxyUrl")) is None:
            continue

        test_status = row["testStatus"]
        if pool_type == "cloudflare":
            if test_status in CLOUDFLARE_USABLE_STATUSES:
                cloudflare_pools.append(pool_id)
        elif pool_type == "vercel":
            if test_status == "active":
                vercel_pools.append(pool_id)

    if cloudflare_pools:
        return cloudflare_pools
    if vercel_pools:
        return vercel_pools

    raise SafeCliError(
        "No healthy active relay pools (cloudflare with testStatus active/unknown/NULL "
        "or fallback vercel with testStatus active, usable https proxyUrl, isActive=1) found."
    )


def write_restricted_backup(backup_path: str, old_rows: list[dict[str, Any]]) -> None:
    """Write backup JSON with O_EXCL and mode 0600, refusing to overwrite."""
    payload = json.dumps(
        {
            "provider": PROVIDER,
            "backedUpAt": utc_now_iso(),
            "count": len(old_rows),
            "rows": old_rows,
        },
        indent=2,
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(backup_path, flags, 0o600)
    except FileExistsError:
        raise SafeCliError(f"Backup file already exists: {backup_path}") from None
    except OSError as exc:
        raise SafeCliError(f"Cannot create backup file ({exc.strerror or 'OS error'}).") from None

    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.write("\n")
    except OSError as exc:
        raise SafeCliError(f"Failed writing backup file ({exc.strerror or 'OS error'}).") from None


def open_existing_db(db_path: str) -> sqlite3.Connection:
    """Open an existing SQLite database in read-write mode without creating a new file."""
    if not os.path.isfile(db_path):
        raise SafeCliError(f"Database file does not exist: {db_path}")
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=rw", uri=True, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        raise SafeCliError("Failed to open SQLite database.") from None


def replace_keys(
    db_path: str,
    backup_path: str,
    expected_count: int,
    input_format: str,
) -> dict[str, Any]:
    """Atomically back up, delete old jina-reader rows, and stage new inactive rows."""
    if expected_count <= 0:
        raise SafeCliError("--expected-count must be a positive integer.")

    unique_keys, duplicates = read_keys_from_stdin(input_format)
    if len(unique_keys) != expected_count:
        raise SafeCliError(
            f"Unique key count mismatch: got {len(unique_keys)}, expected {expected_count}."
        )

    conn = open_existing_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT id, provider, authType, name, email, priority, isActive, data, createdAt, updatedAt
            FROM providerConnections
            WHERE provider = ?
            ORDER BY COALESCE(priority, 2147483647) ASC, id ASC
            """,
            (PROVIDER,),
        ).fetchall()

        old_rows = [dict(row) for row in rows]
        removed_count = len(old_rows)
        healthy_pools = select_healthy_relay_pools(conn)
        base_proxy_config = extract_base_proxy_config(old_rows)

        write_restricted_backup(backup_path, old_rows)

        conn.execute("DELETE FROM providerConnections WHERE provider = ?", (PROVIDER,))

        now_iso = utc_now_iso()
        insert_rows = []
        assignment_counts: dict[str, int] = {pool_id: 0 for pool_id in healthy_pools}
        for idx, api_key in enumerate(unique_keys, start=1):
            pool_id = healthy_pools[(idx - 1) % len(healthy_pools)]
            assignment_counts[pool_id] += 1
            psd = dict(base_proxy_config)
            psd["proxyPoolId"] = pool_id
            data_obj = {
                "apiKey": api_key,
                "testStatus": "untested",
                "providerSpecificData": psd,
            }
            insert_rows.append(
                (
                    str(uuid.uuid4()),
                    PROVIDER,
                    AUTH_TYPE,
                    api_key,
                    None,
                    idx,
                    0,
                    json.dumps(data_obj, separators=(",", ":")),
                    now_iso,
                    now_iso,
                )
            )

        conn.executemany(
            """
            INSERT INTO providerConnections (
                id, provider, authType, name, email, priority, isActive, data, createdAt, updatedAt
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            insert_rows,
        )

        verify_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_count,
                COALESCE(SUM(CASE WHEN isActive != 0 THEN 1 ELSE 0 END), 0) AS active_count
            FROM providerConnections
            WHERE provider = ?
            """,
            (PROVIDER,),
        ).fetchone()

        total_after = int(verify_row["total_count"])
        active_after = int(verify_row["active_count"])
        if total_after != expected_count or active_after != 0:
            raise SafeCliError(
                f"Post-insert verification failed: total={total_after}, active={active_after}."
            )

        conn.execute("COMMIT")
        return {
            "provider": PROVIDER,
            "removed": removed_count,
            "inserted": len(insert_rows),
            "duplicates": duplicates,
            "active": active_after,
            "backup": backup_path,
            "relayPoolsSelected": len(healthy_pools),
            "relayAssignments": assignment_counts,
        }
    except SafeCliError:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except sqlite3.Error:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise SafeCliError("SQLite operation failed; transaction rolled back.") from None
    finally:
        conn.close()


def activate_keys(db_path: str, expected_count: int) -> dict[str, Any]:
    """Activate staged jina-reader rows after verifying exact expected count."""
    if expected_count <= 0:
        raise SafeCliError("--expected-count must be a positive integer.")

    conn = open_existing_db(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        count_row = conn.execute(
            "SELECT COUNT(*) AS total_count FROM providerConnections WHERE provider = ?",
            (PROVIDER,),
        ).fetchone()
        total_before = int(count_row["total_count"])
        if total_before != expected_count:
            raise SafeCliError(
                f"Row count mismatch before activation: found {total_before}, expected {expected_count}."
            )

        now_iso = utc_now_iso()
        conn.execute(
            "UPDATE providerConnections SET isActive = 1, updatedAt = ? WHERE provider = ?",
            (now_iso, PROVIDER),
        )

        verify_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_count,
                COALESCE(SUM(CASE WHEN isActive = 1 THEN 1 ELSE 0 END), 0) AS active_count
            FROM providerConnections
            WHERE provider = ?
            """,
            (PROVIDER,),
        ).fetchone()
        total_after = int(verify_row["total_count"])
        active_after = int(verify_row["active_count"])
        if total_after != expected_count or active_after != expected_count:
            raise SafeCliError(
                f"Post-activation verification failed: total={total_after}, active={active_after}."
            )

        conn.execute("COMMIT")
        return {
            "provider": PROVIDER,
            "activated": active_after,
        }
    except SafeCliError:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except sqlite3.Error:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise SafeCliError("SQLite activation failed; transaction rolled back.") from None
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely stage or activate Jina Reader connections in 9Router SQLite."
    )
    parser.add_argument("--database", required=True, help="Path to 9Router SQLite database.")
    parser.add_argument(
        "--backup",
        help="Path to write 0600 JSON backup of removed rows (required in replacement mode).",
    )
    parser.add_argument(
        "--expected-count",
        required=True,
        type=int,
        help="Expected unique jina-reader connection count.",
    )
    parser.add_argument(
        "--input-format",
        choices=("lines", "json"),
        default="lines",
        help="Stdin key format in replacement mode (default: lines).",
    )
    parser.add_argument(
        "--activate",
        action="store_true",
        help="Activate staged jina-reader rows after verifying --expected-count.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.activate:
            if args.backup:
                raise SafeCliError("--backup is not used with --activate.")
            result = activate_keys(args.database, args.expected_count)
        else:
            if not args.backup:
                raise SafeCliError("--backup is required in replacement mode.")
            result = replace_keys(
                db_path=args.database,
                backup_path=args.backup,
                expected_count=args.expected_count,
                input_format=args.input_format,
            )
    except SafeCliError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
