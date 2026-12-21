#!/usr/bin/env python3
"""Prune exhausted Jina Reader API keys from 9Router and alert on low pool.

Designed to run from a Hermes no-agent cron every 5 minutes:
- Normal healthy state produces empty stdout (silent).
- Low active pool (<= threshold) prints a single English alert to stdout.
- Errors print a safe fixed reason to stderr and exit non-zero.
"""

from __future__ import annotations

import argparse
import datetime
import errno
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from typing import Any

DEFAULT_DATABASE = "/root/.9router/db/data.sqlite"
DEFAULT_STATE = "/root/.hermes/cron/jina-pool-watchdog-state.json"
DEFAULT_LOCK = "/run/lock/9router-update.lock"
DEFAULT_TRANSACTION_MARKER = "/root/.local/share/9router-autoupdate/transaction.json"
DEFAULT_THRESHOLD = 5
REMINDER_INTERVAL_SECONDS = 6 * 3600

PROVIDER = "jina-reader"
AUTH_TYPE = "apikey"
EXHAUSTED_ERROR_CODE = 402
EXHAUSTED_PHRASE_1 = "InsufficientBalanceError"
EXHAUSTED_PHRASE_2 = "Account balance not enough"

ERR_INVALID_ARGS = "Jina pool watchdog error: invalid CLI arguments."
ERR_LOCK_FAILED = "Jina pool watchdog error: failed to acquire lock."
ERR_DB_MISSING = "Jina pool watchdog error: database file not found."
ERR_DB_INVALID = "Jina pool watchdog error: database is unreadable or invalid."
ERR_STATE_WRITE = "Jina pool watchdog error: failed to persist watchdog state."


class WatchdogError(Exception):
    """Error with a fixed, secret-free message safe for Hermes failure delivery."""


def utc_now_iso(now_ts: float | None = None) -> str:
    """Return UTC timestamp in ISO-8601 Z format."""
    ts = time.time() if now_ts is None else now_ts
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def is_confirmed_balance_error(auth_type: Any, raw_data: Any) -> tuple[bool, bool]:
    """Return (is_confirmed_exhausted, is_malformed_json) for a jina-reader row.

    Only int errorCode 402 with both InsufficientBalanceError and
    'Account balance not enough' in lastError for authType='apikey' qualifies.
    """
    if not isinstance(raw_data, str):
        return False, True
    try:
        parsed = json.loads(raw_data)
    except json.JSONDecodeError:
        return False, True
    if not isinstance(parsed, dict):
        return False, True

    if auth_type != AUTH_TYPE:
        return False, False

    error_code = parsed.get("errorCode")
    last_error = parsed.get("lastError")
    if type(error_code) is not int or error_code != EXHAUSTED_ERROR_CODE:
        return False, False
    if not isinstance(last_error, str):
        return False, False
    if EXHAUSTED_PHRASE_1 not in last_error or EXHAUSTED_PHRASE_2 not in last_error:
        return False, False
    return True, False


def acquire_nonblocking_lock(lock_path: str) -> int | None:
    """Acquire an exclusive non-blocking flock.

    Returns the open file descriptor on success, or None if the lock is currently held.
    Raises WatchdogError if the lock file cannot be opened for other reasons.
    """
    parent = os.path.dirname(lock_path)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            raise WatchdogError(ERR_LOCK_FAILED) from None

    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        raise WatchdogError(ERR_LOCK_FAILED) from None

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise WatchdogError(ERR_LOCK_FAILED) from None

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
        raise WatchdogError(ERR_DB_MISSING)
    mode = "ro" if read_only else "rw"
    uri = f"{path.resolve().as_uri()}?mode={mode}"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        raise WatchdogError(ERR_DB_INVALID) from None


def process_database(db_path: str, dry_run: bool) -> tuple[int, int, int, int]:
    """Inspect and (unless dry_run) prune exhausted jina-reader credentials.

    Returns (active_count, total_count, removed_count, malformed_count).
    """
    conn = open_sqlite_no_create(db_path, read_only=dry_run)
    in_tx = False
    try:
        if not dry_run:
            conn.execute("BEGIN IMMEDIATE")
            in_tx = True

        rows = conn.execute(
            """
            SELECT id, authType, isActive, data
            FROM providerConnections
            WHERE provider = ?
            """,
            (PROVIDER,),
        ).fetchall()

        exhausted_ids: list[str] = []
        malformed_count = 0
        dry_active_to_remove = 0
        dry_total_count = 0
        dry_active_count = 0

        for row in rows:
            dry_total_count += 1
            is_active = row["isActive"] == 1
            if is_active:
                dry_active_count += 1

            is_exhausted, is_malformed = is_confirmed_balance_error(row["authType"], row["data"])
            if is_malformed:
                malformed_count += 1
                continue
            if is_exhausted:
                row_id = row["id"]
                if isinstance(row_id, str) and row_id:
                    exhausted_ids.append(row_id)
                    if is_active:
                        dry_active_to_remove += 1

        if dry_run:
            remaining_total = dry_total_count - len(exhausted_ids)
            remaining_active = dry_active_count - dry_active_to_remove
            return remaining_active, remaining_total, len(exhausted_ids), malformed_count

        removed_count = 0
        for row_id in exhausted_ids:
            cur = conn.execute(
                """
                DELETE FROM providerConnections
                WHERE id = ? AND provider = ? AND authType = ?
                """,
                (row_id, PROVIDER, AUTH_TYPE),
            )
            removed_count += cur.rowcount

        counts_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_count,
                COALESCE(SUM(CASE WHEN isActive = 1 THEN 1 ELSE 0 END), 0) AS active_count
            FROM providerConnections
            WHERE provider = ?
            """,
            (PROVIDER,),
        ).fetchone()

        total_count = int(counts_row["total_count"]) if counts_row is not None else 0
        active_count = int(counts_row["active_count"]) if counts_row is not None else 0

        conn.execute("COMMIT")
        in_tx = False
        return active_count, total_count, removed_count, malformed_count
    except WatchdogError:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    except sqlite3.Error:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise WatchdogError(ERR_DB_INVALID) from None
    finally:
        conn.close()


def _default_state() -> dict[str, Any]:
    return {
        "armed": False,
        "last_alert_active_count": None,
        "last_alert_ts": None,
        "last_active_count": None,
        "last_total_count": None,
        "last_removed_count": 0,
        "last_checked_at": None,
    }


def load_state(state_path: str) -> dict[str, Any]:
    """Load watchdog state safely; corrupt or missing state rebuilds cleanly."""
    path = Path(state_path)
    if not path.exists():
        return _default_state()
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return _default_state()

    if not isinstance(parsed, dict):
        return _default_state()

    state = _default_state()
    state["armed"] = bool(parsed.get("armed", False))

    last_alert_count = parsed.get("last_alert_active_count")
    if type(last_alert_count) is int and last_alert_count >= 0:
        state["last_alert_active_count"] = last_alert_count

    last_alert_ts = parsed.get("last_alert_ts")
    if isinstance(last_alert_ts, (int, float)) and not isinstance(last_alert_ts, bool):
        state["last_alert_ts"] = float(last_alert_ts)

    last_active = parsed.get("last_active_count")
    if type(last_active) is int and last_active >= 0:
        state["last_active_count"] = last_active

    last_total = parsed.get("last_total_count")
    if type(last_total) is int and last_total >= 0:
        state["last_total_count"] = last_total

    last_removed = parsed.get("last_removed_count")
    if type(last_removed) is int and last_removed >= 0:
        state["last_removed_count"] = last_removed

    last_checked_at = parsed.get("last_checked_at")
    if isinstance(last_checked_at, str):
        state["last_checked_at"] = last_checked_at

    return state


def save_state_atomic(state_path: str, state: dict[str, Any]) -> None:
    """Atomically write aggregate-only state with 0600 permissions."""
    path = Path(state_path)
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise WatchdogError(ERR_STATE_WRITE) from None

    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            prefix=".jina-pool-watchdog-",
            suffix=".tmp",
            dir=str(parent),
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(path))
        os.chmod(str(path), 0o600)
    except OSError:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise WatchdogError(ERR_STATE_WRITE) from None


def evaluate_alert(
    state: dict[str, Any],
    active_count: int,
    total_count: int,
    removed_count: int,
    threshold: int,
    now_ts: float,
) -> tuple[bool, dict[str, Any]]:
    """Compute whether to alert and return (should_alert, next_state)."""
    next_state = dict(state)
    next_state["last_active_count"] = active_count
    next_state["last_total_count"] = total_count
    next_state["last_removed_count"] = removed_count
    next_state["last_checked_at"] = utc_now_iso(now_ts)

    armed = bool(state.get("armed", False))
    if active_count > 0 or removed_count > 0:
        armed = True
    next_state["armed"] = armed

    if active_count > threshold:
        next_state["last_alert_active_count"] = None
        next_state["last_alert_ts"] = None
        return False, next_state

    # Staged inactive keys (total > 0, all inactive, never armed) stay silent.
    if total_count > 0 and active_count == 0 and not armed:
        return False, next_state

    # Either total_count == 0, or armed pool fell to <= threshold (including 0).
    last_count = state.get("last_alert_active_count")
    last_ts = state.get("last_alert_ts")

    should_alert = False
    if last_count is None or last_ts is None:
        should_alert = True
    elif active_count < last_count:
        should_alert = True
    elif (now_ts - float(last_ts)) >= REMINDER_INTERVAL_SECONDS:
        should_alert = True
    elif active_count > last_count:
        # Still <= threshold, so stay quiet until reminder, but track higher count
        # so any subsequent drop will re-alert.
        next_state["last_alert_active_count"] = active_count

    if should_alert:
        next_state["last_alert_active_count"] = active_count
        next_state["last_alert_ts"] = now_ts

    return should_alert, next_state


def format_alert_message(active_count: int, removed_count: int) -> str:
    """Format safe English alert message with aggregate counts only."""
    noun = "key remains" if active_count == 1 else "keys remain"
    return (
        f"[Jina Reader] Only {active_count} active API {noun} "
        f"(removed {removed_count} exhausted). "
        "Exhausted keys are removed automatically. "
        "Please add funded Jina Reader keys to 9Router."
    )


def format_dry_run_summary(
    active_count: int,
    total_count: int,
    removed_count: int,
    malformed_count: int,
) -> str:
    """Format safe aggregate-only dry-run summary."""
    return (
        f"[Jina Reader] Dry run: active={active_count}, total={total_count}, "
        f"would_remove={removed_count}, malformed={malformed_count}."
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Prune exhausted Jina Reader keys in 9Router and alert when active pool is low."
    )
    parser.add_argument("--database", default=DEFAULT_DATABASE, help="Path to 9Router SQLite database.")
    parser.add_argument("--state", default=DEFAULT_STATE, help="Path to watchdog JSON state file.")
    parser.add_argument("--lock", default=DEFAULT_LOCK, help="Path to updater/watchdog lock file.")
    parser.add_argument(
        "--transaction-marker",
        default=DEFAULT_TRANSACTION_MARKER,
        help="Path to active 9Router autoupdate transaction marker.",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=DEFAULT_THRESHOLD,
        help="Alert when remaining active Jina Reader keys are at most this count.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read-only check; do not delete rows or write state, print aggregate summary only.",
    )
    return parser.parse_args(argv)


def run_watchdog(argv: list[str] | None = None, now_ts: float | None = None) -> int:
    """Run one watchdog cycle. Returns process exit code."""
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if args.threshold < 0:
        print(ERR_INVALID_ARGS, file=sys.stderr)
        return 2

    if os.path.exists(args.transaction_marker):
        return 0

    lock_fd: int | None = None
    try:
        lock_fd = acquire_nonblocking_lock(args.lock)
        if lock_fd is None:
            return 0

        if os.path.exists(args.transaction_marker):
            return 0

        active_count, total_count, removed_count, malformed_count = process_database(
            args.database, dry_run=args.dry_run
        )

        if args.dry_run:
            print(format_dry_run_summary(active_count, total_count, removed_count, malformed_count))
            return 0

        current_ts = time.time() if now_ts is None else now_ts
        state = load_state(args.state)
        should_alert, next_state = evaluate_alert(
            state=state,
            active_count=active_count,
            total_count=total_count,
            removed_count=removed_count,
            threshold=args.threshold,
            now_ts=current_ts,
        )

        if should_alert:
            print(format_alert_message(active_count, removed_count))

        save_state_atomic(args.state, next_state)
        return 0
    except WatchdogError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        release_lock(lock_fd)


def main() -> int:
    return run_watchdog()


if __name__ == "__main__":
    raise SystemExit(main())
