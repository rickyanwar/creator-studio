"""Subprocess runner for local layout jobs gated by RAM availability.

Important: callers holding a SQLAlchemy session must release their read transaction
before calling ``run_layout`` (``release_read_tx(db)``), because waiting for a RAM
slot and running the layout subprocess can take seconds to minutes.
"""
from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

from app.services.local_layout import ram_gate
from app.services.local_layout.types import (
    LayoutKind,
    LayoutRejected,
    LayoutRequest,
    LayoutResult,
    LocalLayoutError,
    SourcePhoto,
)

VEHICLE_NEED_MB = 1000
DEFAULT_NEED_MB = 300
LOG_TAIL_CHARS = 2000
RSS_POLL_INTERVAL_S = 1.0

BACKEND_ROOT = Path(__file__).resolve().parents[3]
PROC_ROOT = Path("/proc")

_VALID_KINDS: tuple[LayoutKind, ...] = ("inset", "vehicle", "single_person", "single_vehicle")
_VEHICLE_KINDS: tuple[LayoutKind, ...] = ("vehicle", "single_vehicle")
_REJECTED_EXIT_CODE = 3
_OOM_EXIT_CODES = (-9, 137)


def need_mb_for(kind: LayoutKind) -> int:
    """Return estimated peak RAM requirement in MB for a layout kind."""
    if kind not in _VALID_KINDS:
        raise LocalLayoutError(f"unknown layout kind: {kind!r}")
    return VEHICLE_NEED_MB if kind in _VEHICLE_KINDS else DEFAULT_NEED_MB


def _build_command(job_path: Path, result_path: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "app.services.local_layout.worker",
        str(job_path),
        str(result_path),
    ]


def _proc_rss_mb(pid: int) -> int | None:
    status_path = PROC_ROOT / str(pid) / "status"
    try:
        text = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    return None


def _read_log_tail(log_path: Path, max_chars: int = LOG_TAIL_CHARS) -> str:
    try:
        size = log_path.stat().st_size
    except OSError:
        return ""
    if size <= 0:
        return ""
    read_bytes = min(size, max_chars * 4)
    try:
        with open(log_path, "rb") as f:
            f.seek(size - read_bytes)
            chunk = f.read(read_bytes)
    except OSError:
        return ""
    return chunk.decode("utf-8", errors="replace")[-max_chars:].strip()


def _kill_process_group(proc: subprocess.Popen) -> None:
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        pass
    try:
        proc.wait(timeout=0.5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        pass


def _parse_source_photo(raw: Any) -> SourcePhoto:
    if not isinstance(raw, dict) or not isinstance(raw.get("path"), str):
        raise LocalLayoutError("layout result.json has invalid SourcePhoto")
    gid = raw.get("gallery_image_id")
    if gid is not None and (isinstance(gid, bool) or not isinstance(gid, int)):
        raise LocalLayoutError("layout result.json has invalid gallery_image_id")
    return SourcePhoto(
        path=raw["path"],
        subject=str(raw.get("subject", "")),
        gallery_image_id=gid,
    )


def _parse_result(result_path: Path) -> LayoutResult:
    try:
        raw = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LocalLayoutError(f"cannot read layout result.json: {exc}") from exc
    if not isinstance(raw, dict):
        raise LocalLayoutError("layout result.json must be a JSON object")
    kind = raw.get("kind")
    if kind not in _VALID_KINDS:
        raise LocalLayoutError(f"layout result.json has invalid kind: {kind!r}")
    layout_path = raw.get("layout_path")
    closeups_path = raw.get("closeups_path")
    if not isinstance(layout_path, str) or not isinstance(closeups_path, str):
        raise LocalLayoutError("layout result.json missing output paths")
    side = raw.get("side")
    if side not in (None, "left", "right"):
        raise LocalLayoutError(f"layout result.json has invalid side: {side!r}")
    info = raw.get("info")
    if info is None:
        info = {}
    elif not isinstance(info, dict):
        raise LocalLayoutError("layout result.json info must be a mapping")
    skipped_raw = raw.get("skipped") or ()
    if not isinstance(skipped_raw, (list, tuple)):
        raise LocalLayoutError("layout result.json skipped must be a sequence")

    result = LayoutResult(
        kind=kind,
        layout_path=layout_path,
        closeups_path=closeups_path,
        main=_parse_source_photo(raw.get("main")),
        second=_parse_source_photo(raw["second"]) if raw.get("second") is not None else None,
        side=side,
        info=dict(info),
        skipped=tuple(str(item) for item in skipped_raw),
    )
    for label, path_str in (("layout_path", result.layout_path), ("closeups_path", result.closeups_path)):
        if not path_str or not Path(path_str).is_file():
            raise LocalLayoutError(f"layout output file missing for {label}: {path_str!r}")
    return result


def _rejected_error(result_path: Path, log_path: Path) -> LayoutRejected:
    reason = ""
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("rejected"):
            reason = str(data["rejected"]).strip()
    except (OSError, ValueError):
        pass
    if not reason:
        reason = _read_log_tail(log_path) or "layout rejected"
    return LayoutRejected(reason)


def _crash_error(returncode: int, log_path: Path) -> LocalLayoutError:
    tail = _read_log_tail(log_path)
    if returncode in _OOM_EXIT_CODES:
        msg = f"local layout worker killed, probably out of memory (exit {returncode})"
    else:
        msg = f"local layout worker failed with exit {returncode}"
    return LocalLayoutError(f"{msg}: {tail}" if tail else msg)


def _wait_for_process(
    proc: subprocess.Popen,
    slot: ram_gate.Slot,
    log_path: Path,
    timeout_s: float,
) -> int:
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(proc)
                tail = _read_log_tail(log_path)
                msg = f"local layout worker timed out after {timeout_s}s"
                raise LocalLayoutError(f"{msg}: {tail}" if tail else msg)
            slice_s = min(RSS_POLL_INTERVAL_S, remaining)
            try:
                return proc.wait(timeout=slice_s)
            except subprocess.TimeoutExpired:
                rss_mb = _proc_rss_mb(proc.pid)
                if rss_mb is not None:
                    slot.update(rss_mb)
    finally:
        if proc.poll() is None:
            _kill_process_group(proc)


def run_layout(req: LayoutRequest, *, wait_s: float = 300, timeout_s: float = 180) -> LayoutResult:
    """Run local layout in a RAM-gated subprocess and return the parsed LayoutResult.

    Callers holding a database session must release their read transaction first
    (``release_read_tx``); this function never touches any database.
    """
    need_mb = need_mb_for(req.kind)
    out_dir = Path(req.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    job_path = out_dir / "job.json"
    result_path = out_dir / "result.json"
    log_path = out_dir / "worker.log"
    result_path.unlink(missing_ok=True)
    job_path.write_text(json.dumps(dataclasses.asdict(req), indent=2), encoding="utf-8")

    with ram_gate.layout_slot(need_mb, wait_s=wait_s) as slot:
        cmd = _build_command(job_path, result_path)
        env = os.environ.copy()
        proc: subprocess.Popen | None = None
        try:
            try:
                with open(log_path, "wb") as log_file:
                    proc = subprocess.Popen(
                        cmd,
                        cwd=str(BACKEND_ROOT),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=log_file,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
            except OSError as exc:
                raise LocalLayoutError(f"cannot start local layout worker: {exc}") from exc

            returncode = _wait_for_process(proc, slot, log_path, timeout_s)
        finally:
            if proc is not None and proc.poll() is None:
                _kill_process_group(proc)

    if returncode == _REJECTED_EXIT_CODE:
        raise _rejected_error(result_path, log_path)
    if returncode != 0:
        raise _crash_error(returncode, log_path)
    return _parse_result(result_path)
