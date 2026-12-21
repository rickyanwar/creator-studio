#!/usr/bin/env python3
"""Verify active Jina Reader API keys through their assigned 9Router relays.

Reads a short read-only snapshot of active `jina-reader` `apikey` rows lacking
`testStatus == "active"` (skipping already-active and confirmed-402 rows),
probes each key through its assigned healthy HTTPS relay using
`https://www.iana.org/help/example-domains` with a 5000-token budget, and writes
back verified or confirmed-402 status in a short locked SQLite transaction.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import datetime
import errno
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_DATABASE = "/root/.9router/db/data.sqlite"
DEFAULT_LOCK = "/run/lock/9router-update.lock"
DEFAULT_TRANSACTION_MARKER = "/root/.local/share/9router-autoupdate/transaction.json"
DEFAULT_WORKERS = 3
MAX_WORKERS = 3
DEFAULT_TIMEOUT_SECONDS = 25.0
MIN_TIMEOUT_SECONDS = 25.0
MAX_TIMEOUT_SECONDS = 30.0

PROVIDER = "jina-reader"
AUTH_TYPE = "apikey"
RELAY_TARGET_URL = "https://r.jina.ai"
RELAY_TARGET_PATH = "/"
TEST_PAGE_URL = "https://www.iana.org/help/example-domains"
EXPECTED_CONTENT_MARKER = "Example Domains"
TOKEN_BUDGET = 5000
JINA_TIMEOUT_HEADER = "15"
STALE_UNSUPPORTED_ERROR = "Provider test not supported"

EXHAUSTED_ERROR_CODE = 402
EXHAUSTED_PHRASE_1 = "InsufficientBalanceError"
EXHAUSTED_PHRASE_2 = "Account balance not enough"
CONFIRMED_EXHAUSTED_REASON = (
    "InsufficientBalanceError: Account balance not enough (HTTP 402)"
)

ERR_INVALID_ARGS = "Jina probe error: invalid CLI arguments."
ERR_LOCK_FAILED = "Jina probe error: failed to acquire lock."
ERR_DB_MISSING = "Jina probe error: database file not found."
ERR_DB_INVALID = "Jina probe error: database is unreadable or invalid."


class ProbeError(Exception):
    """Error with a fixed, secret-free message safe for CLI stderr."""


@dataclass(frozen=True)
class CandidateRow:
    row_id: str
    api_key: str
    relay_url: str
    raw_data: str
    updated_at: str | None


@dataclass(frozen=True)
class ProbeOutcome:
    row_id: str
    status: str  # "verified" | "exhausted" | "unverified"
    tokens: int | None
    raw_data: str
    updated_at: str | None


TransportFn = Callable[[urllib.request.Request, float], tuple[int, bytes]]


def utc_now_iso(now_ts: float | None = None) -> str:
    """Return UTC timestamp in ISO-8601 Z format."""
    if now_ts is None:
        dt = datetime.datetime.now(datetime.timezone.utc)
    else:
        dt = datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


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


def is_confirmed_exhausted_record(parsed: dict[str, Any]) -> bool:
    """Return True if a parsed providerConnections.data dict is already confirmed 402."""
    error_code = parsed.get("errorCode")
    last_error = parsed.get("lastError")
    if type(error_code) is not int or error_code != EXHAUSTED_ERROR_CODE:
        return False
    if not isinstance(last_error, str):
        return False
    return EXHAUSTED_PHRASE_1 in last_error and EXHAUSTED_PHRASE_2 in last_error


def acquire_nonblocking_lock(lock_path: str) -> int | None:
    """Acquire an exclusive non-blocking flock, returning fd or None if busy."""
    parent = os.path.dirname(lock_path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            raise ProbeError(ERR_LOCK_FAILED) from None

    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise ProbeError(ERR_LOCK_FAILED) from None

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise ProbeError(ERR_LOCK_FAILED) from None

    return fd


def release_lock(fd: int | None) -> None:
    """Release and close a held lock file descriptor."""
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def open_sqlite_no_create(db_path: str, read_only: bool) -> sqlite3.Connection:
    """Open an existing SQLite database without creating it."""
    path = Path(db_path)
    if not path.is_file():
        raise ProbeError(ERR_DB_MISSING)
    mode = "ro" if read_only else "rw"
    uri = f"{path.resolve().as_uri()}?mode={mode}"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        raise ProbeError(ERR_DB_INVALID) from None


def _load_healthy_relays(conn: sqlite3.Connection) -> dict[str, str]:
    """Return mapping of healthy active proxyPool id -> usable HTTPS proxyUrl."""
    rows = conn.execute(
        """
        SELECT id, isActive, testStatus, data
        FROM proxyPools
        WHERE isActive = 1
          AND (testStatus IN ('active', 'unknown') OR testStatus IS NULL)
        """
    ).fetchall()

    relays: dict[str, str] = {}
    for row in rows:
        pool_id = row["id"]
        if not isinstance(pool_id, str) or not pool_id:
            continue
        if row["isActive"] != 1 or row["testStatus"] not in ("active", "unknown", None):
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
        https_url = is_usable_https_url(parsed.get("proxyUrl"))
        if https_url is None:
            continue
        relays[pool_id] = https_url
    return relays


def read_probe_snapshot(db_path: str) -> tuple[list[CandidateRow], int, int]:
    """Read-only snapshot of active jina-reader apikey rows and healthy relays.

    Returns (candidates, skipped_count, unverified_precheck_count).
    """
    conn = open_sqlite_no_create(db_path, read_only=True)
    try:
        relays = _load_healthy_relays(conn)
        rows = conn.execute(
            """
            SELECT id, data, updatedAt
            FROM providerConnections
            WHERE provider = ? AND authType = ? AND isActive = 1
            ORDER BY COALESCE(priority, 2147483647) ASC, id ASC
            """,
            (PROVIDER, AUTH_TYPE),
        ).fetchall()
    except sqlite3.Error:
        raise ProbeError(ERR_DB_INVALID) from None
    finally:
        conn.close()

    candidates: list[CandidateRow] = []
    skipped_count = 0
    unverified_precheck_count = 0

    for row in rows:
        row_id = row["id"]
        raw_data = row["data"]
        updated_at = row["updatedAt"]
        if not isinstance(row_id, str) or not row_id or not isinstance(raw_data, str):
            unverified_precheck_count += 1
            continue

        try:
            parsed = json.loads(raw_data)
        except json.JSONDecodeError:
            unverified_precheck_count += 1
            continue
        if not isinstance(parsed, dict):
            unverified_precheck_count += 1
            continue

        if parsed.get("testStatus") == "active" or is_confirmed_exhausted_record(parsed):
            skipped_count += 1
            continue

        api_key = parsed.get("apiKey")
        if not isinstance(api_key, str) or not api_key.strip():
            unverified_precheck_count += 1
            continue

        psd = parsed.get("providerSpecificData")
        pool_id = psd.get("proxyPoolId") if isinstance(psd, dict) else None
        if not isinstance(pool_id, str) or pool_id not in relays:
            unverified_precheck_count += 1
            continue

        candidates.append(
            CandidateRow(
                row_id=row_id,
                api_key=api_key,
                relay_url=relays[pool_id],
                raw_data=raw_data,
                updated_at=updated_at if isinstance(updated_at, str) or updated_at is None else str(updated_at),
            )
        )

    return candidates, skipped_count, unverified_precheck_count


def build_probe_request(relay_url: str, api_key: str) -> urllib.request.Request:
    """Build the Jina Reader verification POST request for the assigned relay."""
    body = json.dumps({"url": TEST_PAGE_URL}, separators=(",", ":")).encode("utf-8")
    headers = {
        "x-relay-target": RELAY_TARGET_URL,
        "x-relay-path": RELAY_TARGET_PATH,
        "content-type": "application/json",
        "accept": "application/json",
        "User-Agent": "node",
        "Authorization": f"Bearer {api_key}",
        "X-Respond-With": "markdown",
        "X-Token-Budget": str(TOKEN_BUDGET),
        "X-Timeout": JINA_TIMEOUT_HEADER,
    }
    return urllib.request.Request(relay_url, data=body, headers=headers, method="POST")


def default_urllib_transport(request: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
    """Execute request via urllib.request.urlopen and return (status_code, body_bytes)."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            return status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except OSError:
            body = b""
        return int(exc.code), body


def _extract_usage_tokens(payload: dict[str, Any]) -> Any:
    """Extract usage.tokens from Jina Reader JSON envelope."""
    candidates: list[Any] = []
    data_obj = payload.get("data")
    if isinstance(data_obj, dict):
        candidates.append(data_obj.get("usage"))
    candidates.append(payload.get("usage"))
    meta_obj = payload.get("meta")
    if isinstance(meta_obj, dict):
        candidates.append(meta_obj.get("usage"))

    for usage in candidates:
        if isinstance(usage, dict) and "tokens" in usage:
            return usage["tokens"]
    return None


def classify_probe_response(status_code: int, raw_body: bytes) -> tuple[str, int | None]:
    """Classify HTTP status + body into ('verified'|'exhausted'|'unverified', tokens)."""
    try:
        text = raw_body.decode("utf-8", errors="replace")
    except Exception:
        return "unverified", None

    parsed: dict[str, Any] | None = None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            parsed = obj
    except json.JSONDecodeError:
        parsed = None

    envelope_code = parsed.get("code") if parsed is not None else None
    is_402 = status_code == EXHAUSTED_ERROR_CODE or (
        type(envelope_code) is int and envelope_code == EXHAUSTED_ERROR_CODE
    )
    if is_402:
        if EXHAUSTED_PHRASE_1 in text and EXHAUSTED_PHRASE_2 in text:
            return "exhausted", None
        return "unverified", None

    if not (200 <= status_code < 300) or parsed is None:
        return "unverified", None

    data_obj = parsed.get("data")
    if not isinstance(data_obj, dict):
        return "unverified", None
    content = data_obj.get("content")
    if not isinstance(content, str) or EXPECTED_CONTENT_MARKER not in content:
        return "unverified", None

    tokens = _extract_usage_tokens(parsed)
    if type(tokens) is not int or tokens < 0 or tokens > TOKEN_BUDGET:
        return "unverified", None

    return "verified", tokens


def probe_candidate(
    candidate: CandidateRow,
    transport: TransportFn,
    timeout: float,
) -> ProbeOutcome:
    """Probe a single candidate row via its assigned relay."""
    request = build_probe_request(candidate.relay_url, candidate.api_key)
    try:
        status_code, raw_body = transport(request, timeout)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return ProbeOutcome(
            row_id=candidate.row_id,
            status="unverified",
            tokens=None,
            raw_data=candidate.raw_data,
            updated_at=candidate.updated_at,
        )

    status, tokens = classify_probe_response(status_code, raw_body)
    return ProbeOutcome(
        row_id=candidate.row_id,
        status=status,
        tokens=tokens,
        raw_data=candidate.raw_data,
        updated_at=candidate.updated_at,
    )


def _build_updated_data_json(raw_data: str, outcome_status: str, now_iso: str) -> str | None:
    """Build updated data JSON string for verified or exhausted outcomes."""
    try:
        parsed = json.loads(raw_data)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None

    updated = dict(parsed)
    if outcome_status == "verified":
        updated["testStatus"] = "active"
        if updated.get("lastError") == STALE_UNSUPPORTED_ERROR:
            updated.pop("lastError", None)
            updated.pop("lastErrorAt", None)
            if updated.get("errorCode") is None:
                updated.pop("errorCode", None)
    elif outcome_status == "exhausted":
        updated["errorCode"] = EXHAUSTED_ERROR_CODE
        updated["testStatus"] = "unavailable"
        updated["lastError"] = CONFIRMED_EXHAUSTED_REASON
        updated["lastErrorAt"] = now_iso
    else:
        return None

    return json.dumps(updated, separators=(",", ":"))


def apply_probe_updates(
    db_path: str,
    outcomes: list[ProbeOutcome],
    lock_path: str,
    transaction_marker: str,
    now_ts: float | None = None,
) -> tuple[int, int, bool]:
    """Persist verified/exhausted updates under updater lock with optimistic check.

    Returns (updated_count, race_skipped_count, write_skipped_updater_active).
    """
    writable = [o for o in outcomes if o.status in ("verified", "exhausted")]
    if not writable:
        return 0, 0, False

    if os.path.exists(transaction_marker):
        return 0, 0, True

    lock_fd = acquire_nonblocking_lock(lock_path)
    if lock_fd is None:
        return 0, 0, True

    try:
        if os.path.exists(transaction_marker):
            return 0, 0, True

        now_iso = utc_now_iso(now_ts)
        conn = open_sqlite_no_create(db_path, read_only=False)
        in_tx = False
        updated_count = 0
        race_skipped_count = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            in_tx = True

            for outcome in writable:
                new_data = _build_updated_data_json(outcome.raw_data, outcome.status, now_iso)
                if new_data is None:
                    race_skipped_count += 1
                    continue
                cur = conn.execute(
                    """
                    UPDATE providerConnections
                    SET data = ?, updatedAt = ?
                    WHERE provider = ?
                      AND authType = ?
                      AND isActive = 1
                      AND id = ?
                      AND data = ?
                      AND updatedAt IS ?
                    """,
                    (
                        new_data,
                        now_iso,
                        PROVIDER,
                        AUTH_TYPE,
                        outcome.row_id,
                        outcome.raw_data,
                        outcome.updated_at,
                    ),
                )
                if cur.rowcount == 1:
                    updated_count += 1
                else:
                    race_skipped_count += 1

            conn.execute("COMMIT")
            in_tx = False
            return updated_count, race_skipped_count, False
        except sqlite3.Error:
            if in_tx:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise ProbeError(ERR_DB_INVALID) from None
        finally:
            conn.close()
    finally:
        release_lock(lock_fd)


def probe_jina_keys(
    *,
    db_path: str,
    lock_path: str,
    transaction_marker: str,
    workers: int = DEFAULT_WORKERS,
    verify_only: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: TransportFn = default_urllib_transport,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Run snapshot -> concurrent relay probes -> locked DB updates."""
    candidates, skipped_count, precheck_unverified = read_probe_snapshot(db_path)

    outcomes: list[ProbeOutcome] = []
    if candidates:
        worker_count = min(workers, len(candidates))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [
                pool.submit(probe_candidate, candidate, transport, timeout)
                for candidate in candidates
            ]
            for future in as_completed(futures):
                outcomes.append(future.result())

    verified_count = sum(1 for o in outcomes if o.status == "verified")
    exhausted_count = sum(1 for o in outcomes if o.status == "exhausted")
    unverified_count = precheck_unverified + sum(1 for o in outcomes if o.status == "unverified")
    reported_tokens = [o.tokens for o in outcomes if o.status == "verified" and o.tokens is not None]

    updated_count = 0
    race_skipped_count = 0
    write_skipped_updater_active = False

    if not verify_only:
        updated_count, race_skipped_count, write_skipped_updater_active = apply_probe_updates(
            db_path=db_path,
            outcomes=outcomes,
            lock_path=lock_path,
            transaction_marker=transaction_marker,
            now_ts=now_ts,
        )

    return {
        "verified": verified_count,
        "exhausted": exhausted_count,
        "unverified": unverified_count,
        "skipped": skipped_count,
        "updated": updated_count,
        "race_skipped": race_skipped_count,
        "write_skipped_updater_active": write_skipped_updater_active,
        "verify_only": verify_only,
        "reported_tokens": reported_tokens,
        "total_reported_tokens": sum(reported_tokens),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Verify active Jina Reader API keys through assigned 9Router relays."
    )
    parser.add_argument("--database", default=DEFAULT_DATABASE, help="Path to 9Router SQLite database.")
    parser.add_argument("--lock", default=DEFAULT_LOCK, help="Path to updater lock file.")
    parser.add_argument(
        "--transaction-marker",
        default=DEFAULT_TRANSACTION_MARKER,
        help="Path to active 9Router autoupdate transaction marker.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help="Max concurrent probe workers (1..3, default 3).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Probe keys without writing status updates to SQLite.",
    )
    return parser.parse_args(argv)


def run_cli(
    argv: list[str] | None = None,
    *,
    transport: TransportFn = default_urllib_transport,
    now_ts: float | None = None,
) -> int:
    """Run CLI entrypoint and return process exit code."""
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.workers < 1 or args.workers > MAX_WORKERS:
        print(ERR_INVALID_ARGS, file=sys.stderr)
        return 2

    try:
        summary = probe_jina_keys(
            db_path=args.database,
            lock_path=args.lock,
            transaction_marker=args.transaction_marker,
            workers=args.workers,
            verify_only=args.verify_only,
            transport=transport,
            now_ts=now_ts,
        )
    except ProbeError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(json.dumps(summary, sort_keys=True))
    return 0


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
