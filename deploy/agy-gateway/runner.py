"""Subprocess wrapper around the Antigravity CLI (agy)."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from translate import AgyJob

try:
    import quota
except ImportError:  # pragma: no cover - TASK-A creates quota.py
    quota = None  # type: ignore[assignment]

log = logging.getLogger("agygw.runner")


@dataclass(frozen=True)
class AgyResult:
    ok: bool
    text: str
    outcome: str
    input_tokens: int
    output_tokens: int
    duration_s: float
    error_text: str


_REDACT_RE = re.compile(r"Bearer\s+\S+|sk-[A-Za-z0-9_-]{6,}")


def redact(text: str | None) -> str:
    """Redact API keys and bearer tokens from error or log text."""
    if not text:
        return ""
    return _REDACT_RE.sub("<redacted>", text)


def _build_env(home: str | Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGY_")}
    env["HOME"] = str(home)
    return env


def _coerce_text(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def _tail_error(stdout: str, stderr: str, *, fallback: str = "") -> str:
    parts = [redact(p).strip() for p in (stdout, stderr) if p and p.strip()]
    combined = "\n".join(parts) if parts else redact(fallback)
    return combined[-500:]


def _safe_int(val: Any) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _strip_json_fences(text: str) -> str:
    s = text.strip()
    if not (s.startswith("```") and s.endswith("```")):
        return s
    first_nl = s.find("\n")
    if first_nl != -1:
        return s[first_nl + 1 : -3].strip()
    inner = s[3:-3].strip()
    inner = re.sub(r"^json\b\s*", "", inner, flags=re.IGNORECASE)
    return inner.strip()


def _classify_failure(exit_code: int | None, stdout: str, stderr: str) -> str:
    qmod = quota
    if qmod is None:
        import quota as qmod  # type: ignore[no-redef]
    return str(qmod.classify_failure(exit_code, stdout, stderr))


def run_agy(job: AgyJob, workdir: Path, cfg: Any, home: str | Path) -> AgyResult:
    """Execute one non-interactive `agy -p` turn inside workdir using account home."""
    timeout_s = int(cfg.timeout_s)
    cmd = [
        str(cfg.agy_bin),
        "-p",
        job.prompt,
        "--model",
        str(cfg.model),
        "--output-format",
        "json",
        "--print-timeout",
        f"{timeout_s}s",
        "--disable-slash-commands",
    ]
    t0 = time.monotonic()

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(workdir),
            env=_build_env(home),
            capture_output=True,
            text=True,
            timeout=timeout_s + 15,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - t0, 3)
        out_s = _coerce_text(exc.stdout)
        err_s = _coerce_text(exc.stderr)
        return AgyResult(
            ok=False,
            text="",
            outcome="timeout",
            input_tokens=0,
            output_tokens=0,
            duration_s=elapsed,
            error_text=_tail_error(out_s, err_s, fallback="timeout"),
        )
    except OSError as exc:
        elapsed = round(time.monotonic() - t0, 3)
        err_msg = str(exc)
        return AgyResult(
            ok=False,
            text="",
            outcome=_classify_failure(None, "", err_msg),
            input_tokens=0,
            output_tokens=0,
            duration_s=elapsed,
            error_text=redact(err_msg)[-500:],
        )

    elapsed = round(time.monotonic() - t0, 3)
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""

    data: dict[str, Any] | None = None
    if stdout.strip():
        try:
            parsed = json.loads(stdout.strip())
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = None

    usage = data.get("usage") if isinstance(data, dict) and isinstance(data.get("usage"), dict) else {}
    input_tokens = _safe_int(usage.get("input_tokens"))
    output_tokens = _safe_int(usage.get("output_tokens"))
    raw_duration = data.get("duration_seconds") if isinstance(data, dict) else None
    try:
        duration_s = float(raw_duration) if raw_duration is not None else elapsed
    except (TypeError, ValueError):
        duration_s = elapsed

    status = data.get("status") if isinstance(data, dict) else None
    raw_response = data.get("response") if isinstance(data, dict) else None
    text = raw_response.strip() if isinstance(raw_response, str) else ""
    if text and job.wants_json:
        text = _strip_json_fences(text)

    if proc.returncode == 0 and status == "SUCCESS" and text:
        return AgyResult(
            ok=True,
            text=text,
            outcome="ok",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            duration_s=duration_s,
            error_text="",
        )

    outcome = _classify_failure(proc.returncode, stdout, stderr)
    return AgyResult(
        ok=False,
        text="",
        outcome=outcome,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        duration_s=duration_s,
        error_text=_tail_error(stdout, stderr, fallback=f"exit={proc.returncode}"),
    )


def fetch_usage(cfg: Any, home: str | Path) -> str:
    """Run `agy usage` with the account's HOME; return stdout or '' on failure."""
    cmd = [str(cfg.agy_bin), "usage"]
    try:
        proc = subprocess.run(
            cmd,
            env=_build_env(home),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.warning("fetch_usage failed: %s", redact(str(exc)))
        return ""

    if proc.returncode != 0:
        log.warning("fetch_usage exited %s: %s", proc.returncode, redact((proc.stderr or "").strip())[:200])
        return ""
    return proc.stdout or ""


def clean_conversations(cfg: Any, home: str | Path) -> None:
    """Run `agy conversations clean --older-than 1h --yes` with account HOME; never raise."""
    cmd = [str(cfg.agy_bin), "conversations", "clean", "--older-than", "1h", "--yes"]
    try:
        proc = subprocess.run(
            cmd,
            env=_build_env(home),
            capture_output=True,
            text=True,
            timeout=120,
        )
    except Exception as exc:
        log.warning("clean_conversations failed: %s", redact(str(exc)))
        return

    if proc.returncode != 0:
        log.warning(
            "clean_conversations exited %s: %s",
            proc.returncode,
            redact((proc.stderr or proc.stdout or "").strip())[:200],
        )
