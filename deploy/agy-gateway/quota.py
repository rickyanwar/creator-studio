"""Quota snapshot parsing and failure classification for agy-gateway."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone

_PCT_RE = re.compile(r"^[-+]?\d+(?:\.\d+)?%$")

_BANNED_STATUS_RE = re.compile(
    r"\b(?:http|status|code|error)\D{0,12}403\b|\b403\s+forbidden\b",
    re.IGNORECASE,
)
_QUOTA_STATUS_RE = re.compile(
    r"\b(?:http|status|code|error)\D{0,12}429\b|\b429\s+too\s+many\s+requests\b",
    re.IGNORECASE,
)

_BANNED_MARKERS = (
    "suspended",
    "account disabled",
    "has been disabled",
    "terms of service",
    "violat",
    "account has been",
    "not eligible",
)

_EXPLICIT_QUOTA_MARKERS = (
    "exhausted your quota",
    "quota exhausted",
    "insufficient_quota",
    "insufficient quota",
    "quota depleted",
    "out of quota",
)
_EXPLICIT_QUOTA_RE = re.compile(
    r"\b(?:"
    r"(?:account|daily|weekly|five[- ]hour|5[- ]hour)\s+quota\s+(?:reached|exceeded|exhausted|depleted)"
    r"|quota\s+(?:has\s+been\s+)?(?:exhausted|depleted)"
    r"|quota\s+(?:exceeded|reached)\s+for\s+(?:today|the\s+day|this\s+week)"
    r"|exhausted\s+(?:your\s+)?(?:(?:account|daily|weekly|five[- ]hour|5[- ]hour)\s+)?quota"
    r")\b",
    re.IGNORECASE,
)
_TRANSIENT_RATE_LIMIT_RE = re.compile(
    r"\b(?:"
    r"quota[_\s]+metric"
    r"|(?:requests?|tokens?|req|tok)\s*(?:per|/)\s*(?:sec(?:ond)?|min(?:ute)?)"
    r"|per[- ](?:sec(?:ond)?|min(?:ute)?)"
    r"|rpm|tpm|rps|tps"
    r")\b",
    re.IGNORECASE,
)
_RATE_LIMIT_MARKERS = (
    "resource_exhausted",
    "quota",
    "rate limit",
    "too many requests",
)


@dataclass(frozen=True)
class QuotaSnapshot:
    """Point-in-time snapshot of agy quota limits."""

    five_hour_remaining_pct: float | None
    five_hour_reset_epoch: float | None
    weekly_remaining_pct: float | None
    weekly_reset_epoch: float | None
    fetched_at: float


def _parse_pct(token: str) -> float | None:
    s = token.strip()
    if not _PCT_RE.match(s):
        return None
    try:
        val = float(s[:-1])
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return val


def _parse_iso_epoch(token: str) -> float | None:
    s = token.strip()
    if "T" not in s and "t" not in s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _extract_pct_and_reset(line: str) -> tuple[float | None, float | None]:
    tab_parts = [p.strip() for p in line.split("\t") if p.strip()]
    tokens = tab_parts if len(tab_parts) > 1 else line.split()

    pct: float | None = None
    reset_epoch: float | None = None
    for tok in tokens:
        if pct is None:
            parsed_pct = _parse_pct(tok)
            if parsed_pct is not None:
                pct = parsed_pct
                continue
        if reset_epoch is None:
            parsed_ts = _parse_iso_epoch(tok)
            if parsed_ts is not None:
                reset_epoch = parsed_ts

    # Fallback: if tab-separated column has embedded spaces around % or timestamp
    if pct is None or reset_epoch is None:
        for tok in line.split():
            if pct is None:
                parsed_pct = _parse_pct(tok)
                if parsed_pct is not None:
                    pct = parsed_pct
                    continue
            if reset_epoch is None:
                parsed_ts = _parse_iso_epoch(tok)
                if parsed_ts is not None:
                    reset_epoch = parsed_ts

    return pct, reset_epoch


def parse_usage(text: str, *, now: float) -> QuotaSnapshot | None:
    """Parse `agy usage` output into a QuotaSnapshot, or None if no limits found.

    Never raises on malformed or empty input. When multiple model groups are
    present, keeps the lowest remaining percentage (and its reset timestamp)
    for each limit kind.
    """
    if not isinstance(text, str) or not text.strip():
        return None

    five_hour_pct: float | None = None
    five_hour_reset: float | None = None
    weekly_pct: float | None = None
    weekly_reset: float | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        is_weekly = "weekly" in lower
        is_five_hour = "five hour" in lower
        if not is_weekly and not is_five_hour:
            continue

        pct, reset_epoch = _extract_pct_and_reset(line)
        if pct is None:
            continue

        if is_weekly:
            if weekly_pct is None or pct < weekly_pct:
                weekly_pct = pct
                weekly_reset = reset_epoch
        if is_five_hour:
            if five_hour_pct is None or pct < five_hour_pct:
                five_hour_pct = pct
                five_hour_reset = reset_epoch

    if five_hour_pct is None and weekly_pct is None:
        return None

    return QuotaSnapshot(
        five_hour_remaining_pct=five_hour_pct,
        five_hour_reset_epoch=five_hour_reset,
        weekly_remaining_pct=weekly_pct,
        weekly_reset_epoch=weekly_reset,
        fetched_at=float(now),
    )


_FAILURE_TEXT_FIELDS = ("error", "message", "detail", "status", "reason", "type")
_FAILURE_CODE_FIELDS = (
    "code",
    "status",
    "status_code",
    "statusCode",
    "http_status",
    "httpStatus",
)
_NESTED_ERROR_CONTAINERS = ("error", "detail")
_MAX_FAILURE_JSON_DEPTH = 3


def _parse_json_object(stdout: str) -> dict | None:
    stripped = (stdout or "").strip()
    if not stripped.startswith("{"):
        return None
    try:
        data = json.loads(stripped)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _collect_failure_fields(
    obj: dict,
    parts: list[str],
    *,
    include_response: bool,
    depth: int = 0,
) -> None:
    for key in _FAILURE_TEXT_FIELDS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    if include_response:
        resp_val = obj.get("response")
        if isinstance(resp_val, str) and resp_val.strip():
            parts.append(resp_val)
    for key in _FAILURE_CODE_FIELDS:
        val = obj.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val == 429:
            parts.append("code: 429")
        elif isinstance(val, str):
            norm = val.strip()
            if norm == "429":
                parts.append("code: 429")
            elif key == "code" and norm.lower() == "insufficient_quota":
                parts.append("insufficient_quota")
    if depth >= _MAX_FAILURE_JSON_DEPTH:
        return
    for nested_key in _NESTED_ERROR_CONTAINERS:
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            _collect_failure_fields(
                nested,
                parts,
                include_response=False,
                depth=depth + 1,
            )


def _extract_failure_stdout(stdout: str, data: dict | None) -> str:
    if data is None:
        return stdout or ""
    parts: list[str] = []
    include_response = data.get("status") != "SUCCESS"
    _collect_failure_fields(data, parts, include_response=include_response)
    return "\n".join(parts)


def classify_failure(exit_code: int | None, stdout: str, stderr: str) -> str:
    """Classify a failed `agy` invocation as 'banned', 'quota', 'rate_limit', or 'error'.

    Caller contract: this function must ONLY be called on failures (i.e. when
    `exit_code != 0` or the JSON `status` is not `"SUCCESS"`). Normal model output
    may contain words such as "disabled", so calling this on a successful run
    is guarded against when `exit_code == 0` and JSON `status == "SUCCESS"`.
    """
    raw_stdout = stdout or ""
    data = _parse_json_object(raw_stdout)
    if exit_code == 0 and data is not None and data.get("status") == "SUCCESS":
        return "error"

    stdout_text = _extract_failure_stdout(raw_stdout, data)
    combined = f"{stdout_text}\n{stderr or ''}".lower()
    if _BANNED_STATUS_RE.search(combined) or any(
        marker in combined for marker in _BANNED_MARKERS
    ):
        return "banned"
    if _TRANSIENT_RATE_LIMIT_RE.search(combined):
        return "rate_limit"
    if _EXPLICIT_QUOTA_RE.search(combined) or any(
        marker in combined for marker in _EXPLICIT_QUOTA_MARKERS
    ):
        return "quota"
    if _QUOTA_STATUS_RE.search(combined) or any(
        marker in combined for marker in _RATE_LIMIT_MARKERS
    ):
        return "rate_limit"
    return "error"
