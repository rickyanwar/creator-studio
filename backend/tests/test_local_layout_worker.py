"""Tests for local_layout.worker CLI contract (exit codes, JSON I/O, thread/OOM setup)."""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from app.services.local_layout import worker
from app.services.local_layout.types import LayoutRejected, LayoutRequest, LayoutResult, LocalLayoutError, SourcePhoto

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _run_worker(job_path: Path, result_path: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(BACKEND_DIR)}
    return subprocess.run(
        [sys.executable, "-m", "app.services.local_layout.worker", str(job_path), str(result_path)],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
    )


def test_worker_main_success_and_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    req = LayoutRequest(
        kind="single_person",
        main=(SourcePhoto(path="/tmp/a.png", subject="rider", gallery_image_id=7),),
        second=(),
        vehicle_kind=None,
        format_key="real_photo_v1",
        out_dir=str(tmp_path / "out"),
    )
    job_path = tmp_path / "job.json"
    result_path = tmp_path / "result.json"
    job_path.write_text(json.dumps(asdict(req)), encoding="utf-8")

    expected = LayoutResult(
        kind="single_person",
        layout_path=str(tmp_path / "out/layout.png"),
        closeups_path=str(tmp_path / "out/closeups.png"),
        main=req.main[0],
        second=None,
        side=None,
        info={"scale": 1.2},
        skipped=("no_face",),
    )

    import app.services.local_layout.formats as formats

    monkeypatch.setattr(formats, "get_format", lambda key: {"key": key})
    monkeypatch.setattr(worker, "build_layout", lambda r, f: expected)

    code = worker.main([str(job_path), str(result_path)])
    assert code == 0
    assert os.environ["OMP_NUM_THREADS"] == "2"
    written = json.loads(result_path.read_text(encoding="utf-8"))
    assert written == json.loads(json.dumps(asdict(expected)))

    def _reject(r, f):
        raise LayoutRejected("face_touches_other_person")

    monkeypatch.setattr(worker, "build_layout", _reject)
    code_rej = worker.main([str(job_path), str(result_path)])
    assert code_rej == 3
    assert json.loads(result_path.read_text(encoding="utf-8")) == {"rejected": "face_touches_other_person"}


def test_worker_main_unexpected_error_and_bad_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert worker.main([]) == 1
    req = LayoutRequest("single_person", (SourcePhoto("/tmp/a.png"),), (), None, "real_photo_v1", str(tmp_path))
    job_path = tmp_path / "job.json"
    result_path = tmp_path / "result.json"
    job_path.write_text(json.dumps(asdict(req)), encoding="utf-8")

    import app.services.local_layout.formats as formats

    monkeypatch.setattr(formats, "get_format", lambda key: {"key": key})
    monkeypatch.setattr(worker, "build_layout", lambda r, f: (_ for _ in ()).throw(LocalLayoutError("boom")))
    with pytest.raises(LocalLayoutError, match="boom"):
        worker.main([str(job_path), str(result_path)])


def test_worker_subprocess_rejection_and_crash_exit_codes(tmp_path: Path) -> None:
    # Missing file -> LayoutRejected("unreadable_photo") -> exit 3
    req_missing = LayoutRequest(
        kind="single_person",
        main=(SourcePhoto(path=str(tmp_path / "does_not_exist.png")),),
        second=(),
        vehicle_kind=None,
        format_key="real_photo_v1",
        out_dir=str(tmp_path / "out"),
    )
    job_missing = tmp_path / "job_missing.json"
    res_missing = tmp_path / "res_missing.json"
    job_missing.write_text(json.dumps(asdict(req_missing)), encoding="utf-8")

    proc_rej = _run_worker(job_missing, res_missing)
    assert proc_rej.returncode == 3, proc_rej.stderr
    assert json.loads(res_missing.read_text(encoding="utf-8")) == {"rejected": "unreadable_photo"}

    # Unknown format -> KeyError crash -> exit != 0 and != 3
    req_bad_fmt = LayoutRequest(
        kind="single_person",
        main=(SourcePhoto(path=str(tmp_path / "x.png")),),
        second=(),
        vehicle_kind=None,
        format_key="no_such_format",
        out_dir=str(tmp_path / "out2"),
    )
    job_bad = tmp_path / "job_bad.json"
    res_bad = tmp_path / "res_bad.json"
    job_bad.write_text(json.dumps(asdict(req_bad_fmt)), encoding="utf-8")

    proc_crash = _run_worker(job_bad, res_bad)
    assert proc_crash.returncode not in (0, 3)
    assert not res_bad.exists()


def test_worker_sets_and_clears_alarm_and_handles_missing_alarm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    req = LayoutRequest("single_person", (SourcePhoto("/tmp/a.png"),), (), None, "real_photo_v1", str(tmp_path))
    job_path = tmp_path / "job.json"
    result_path = tmp_path / "result.json"
    job_path.write_text(json.dumps(asdict(req)), encoding="utf-8")

    expected = LayoutResult(
        kind="single_person", layout_path=str(tmp_path / "l.png"), closeups_path=str(tmp_path / "c.png"),
        main=req.main[0], second=None, side=None,
    )
    import app.services.local_layout.formats as formats

    alarm_calls: list[int] = []
    monkeypatch.setattr(signal, "alarm", lambda sec: alarm_calls.append(sec) or 0, raising=False)
    monkeypatch.setattr(formats, "get_format", lambda key: {"key": key})
    monkeypatch.setattr(worker, "build_layout", lambda r, f: expected)

    assert worker.main([str(job_path), str(result_path)]) == 0
    assert alarm_calls == [240, 0]

    # When signal.alarm is unavailable (e.g. non-POSIX), worker still succeeds
    monkeypatch.delattr(signal, "alarm", raising=False)
    assert worker.main([str(job_path), str(result_path)]) == 0
