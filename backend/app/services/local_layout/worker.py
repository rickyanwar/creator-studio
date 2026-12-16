"""Subprocess CLI entry point for memory-isolated local layout generation."""
from __future__ import annotations

import os

os.environ["OMP_NUM_THREADS"] = "2"

from dataclasses import asdict
import json
from pathlib import Path
import signal
import sys

import cv2

from app.services.local_layout.engine import build_layout
from app.services.local_layout.types import LayoutRejected, LayoutRequest, SourcePhoto

EXIT_OK = 0
EXIT_REJECTED = 3
EXIT_ERROR = 1
WORKER_ALARM_S = 240


def _arm_orphan_alarm(seconds: int = WORKER_ALARM_S) -> None:
    alarm_fn = getattr(signal, "alarm", None)
    if callable(alarm_fn):
        alarm_fn(seconds)


def _set_oom_score_adj(score: int = 800) -> None:
    if not sys.platform.startswith("linux"):
        return
    try:
        Path("/proc/self/oom_score_adj").write_text(str(score), encoding="utf-8")
    except OSError:
        pass


def _load_request(job_path: Path) -> LayoutRequest:
    raw = json.loads(job_path.read_text(encoding="utf-8"))
    return LayoutRequest(
        kind=raw["kind"],
        main=tuple(SourcePhoto(**item) for item in raw.get("main", ())),
        second=tuple(SourcePhoto(**item) for item in raw.get("second", ())),
        vehicle_kind=raw.get("vehicle_kind"),
        format_key=raw["format_key"],
        out_dir=raw["out_dir"],
    )


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """Run one layout job from job.json and write result.json; exit 0=ok, 3=rejected, 1=crash."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        sys.stderr.write("usage: python -m app.services.local_layout.worker <job.json> <result.json>\n")
        return EXIT_ERROR
    job_path, result_path = Path(args[0]), Path(args[1])

    _arm_orphan_alarm(WORKER_ALARM_S)
    try:
        _set_oom_score_adj(800)
        cv2.setNumThreads(2)

        from app.services.local_layout.formats import get_format

        req = _load_request(job_path)
        fmt = get_format(req.format_key)
        try:
            result = build_layout(req, fmt)
        except LayoutRejected as exc:
            _write_json(result_path, {"rejected": exc.reason})
            return EXIT_REJECTED
        _write_json(result_path, asdict(result))
        return EXIT_OK
    finally:
        _arm_orphan_alarm(0)


if __name__ == "__main__":
    raise SystemExit(main())
