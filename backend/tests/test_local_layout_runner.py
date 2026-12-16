"""Tests for local layout subprocess runner (app.services.local_layout.runner)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import pytest

from app.services.local_layout import ram_gate, runner
from app.services.local_layout.types import LayoutRejected, LayoutRequest, LayoutResult, LocalLayoutError, SourcePhoto


def _make_req(tmp_path: Path, kind: str = "vehicle") -> LayoutRequest:
    out_dir = tmp_path / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    main = SourcePhoto(path=str(tmp_path / "main.jpg"), subject="Rider", gallery_image_id=7)
    second = (SourcePhoto(path=str(tmp_path / "bike.jpg"), subject="Rider"),) if kind in ("inset", "vehicle") else ()
    return LayoutRequest(
        kind=kind,  # type: ignore[arg-type]
        main=(main,),
        second=second,
        vehicle_kind="motorcycle" if kind in ("vehicle", "single_vehicle") else None,
        format_key="real_photo_v1",
        out_dir=str(out_dir),
    )


def _patch_fake_worker(monkeypatch, tmp_path: Path, script_body: str, *, need_spy: list[int] | None = None, rss_updates: list[int] | None = None):
    script = tmp_path / "fake_worker.py"
    script.write_text(script_body, encoding="utf-8")
    monkeypatch.setattr(runner, "_build_command", lambda j, r: [sys.executable, str(script), str(j), str(r)])

    class _FakeSlot:
        def __init__(self, need_mb: int):
            self.need_mb = need_mb

        def update(self, rss_mb):
            if rss_updates is not None:
                rss_updates.append(int(rss_mb))

    from contextlib import contextmanager

    @contextmanager
    def _fake_slot(need_mb: int, *, wait_s: float = 300.0):
        if need_spy is not None:
            need_spy.append(need_mb)
        yield _FakeSlot(need_mb)

    monkeypatch.setattr(ram_gate, "layout_slot", _fake_slot)


def test_runner_success_and_need_mb_and_rss_poll(monkeypatch, tmp_path):
    req = _make_req(tmp_path, kind="vehicle")
    proc_root = tmp_path / "proc"
    monkeypatch.setattr(runner, "PROC_ROOT", proc_root)
    monkeypatch.setattr(runner, "RSS_POLL_INTERVAL_S", 0.02)

    needs, rss_updates = [], []
    layout_file = tmp_path / "out" / "layout.png"
    closeups_file = tmp_path / "out" / "closeups.png"
    _patch_fake_worker(
        monkeypatch,
        tmp_path,
        f"""
import json, os, pathlib, sys, time
job_p, res_p = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
job = json.loads(job_p.read_text())
assert job["kind"] == "vehicle"
pdir = pathlib.Path({str(proc_root)!r}) / str(os.getpid())
pdir.mkdir(parents=True, exist_ok=True)
(pdir / "status").write_text("Name:\\tpython\\nVmRSS:\\t  409600 kB\\n")
time.sleep(0.08)
pathlib.Path({str(layout_file)!r}).write_bytes(b"png1")
pathlib.Path({str(closeups_file)!r}).write_bytes(b"png2")
res = {{
    "kind": "vehicle",
    "layout_path": {str(layout_file)!r},
    "closeups_path": {str(closeups_file)!r},
    "main": job["main"][0],
    "second": job["second"][0],
    "side": "left",
    "info": {{"cwd": os.getcwd()}},
    "skipped": ["bad.jpg"],
}}
res_p.write_text(json.dumps(res))
""",
        need_spy=needs,
        rss_updates=rss_updates,
    )

    result = runner.run_layout(req, wait_s=10, timeout_s=5)
    assert isinstance(result, LayoutResult)
    assert isinstance(result.main, SourcePhoto)
    assert isinstance(result.second, SourcePhoto)
    assert result.skipped == ("bad.jpg",)
    assert result.side == "left"
    assert Path(result.info["cwd"]).resolve() == runner.BACKEND_ROOT.resolve()
    assert needs == [1000]
    assert 400 in rss_updates


@pytest.mark.parametrize(("kind", "expected_need"), [("inset", 300), ("single_person", 300), ("single_vehicle", 1000)])
def test_runner_need_mb_per_kind(monkeypatch, tmp_path, kind, expected_need):
    req = _make_req(tmp_path, kind=kind)
    needs = []
    layout_file = tmp_path / "out" / "layout.png"
    closeups_file = tmp_path / "out" / "closeups.png"
    layout_file.write_bytes(b"1")
    closeups_file.write_bytes(b"2")
    _patch_fake_worker(
        monkeypatch,
        tmp_path,
        f"""
import json, pathlib, sys
job = json.loads(pathlib.Path(sys.argv[1]).read_text())
res = {{
    "kind": {kind!r},
    "layout_path": {str(layout_file)!r},
    "closeups_path": {str(closeups_file)!r},
    "main": job["main"][0],
    "second": job["second"][0] if job["second"] else None,
    "side": None,
}}
pathlib.Path(sys.argv[2]).write_text(json.dumps(res))
""",
        need_spy=needs,
    )
    res = runner.run_layout(req)
    assert res.kind == kind
    assert needs == [expected_need]


def test_runner_missing_output_file_raises(monkeypatch, tmp_path):
    req = _make_req(tmp_path, kind="single_person")
    _patch_fake_worker(
        monkeypatch,
        tmp_path,
        """
import json, pathlib, sys
job = json.loads(pathlib.Path(sys.argv[1]).read_text())
res = {
    "kind": "single_person",
    "layout_path": str(pathlib.Path(sys.argv[2]).parent / "missing.png"),
    "closeups_path": str(pathlib.Path(sys.argv[2]).parent / "missing2.png"),
    "main": job["main"][0],
    "second": None,
    "side": None,
}
pathlib.Path(sys.argv[2]).write_text(json.dumps(res))
""",
    )
    with pytest.raises(LocalLayoutError, match="missing"):
        runner.run_layout(req)


def test_runner_rejected_exit_3(monkeypatch, tmp_path):
    req = _make_req(tmp_path)
    _patch_fake_worker(
        monkeypatch,
        tmp_path,
        """
import json, pathlib, sys
pathlib.Path(sys.argv[2]).write_text(json.dumps({"rejected": "face obscured"}))
sys.exit(3)
""",
    )
    with pytest.raises(LayoutRejected, match="face obscured") as exc_info:
        runner.run_layout(req)
    assert exc_info.value.reason == "face obscured"


def test_runner_crash_includes_only_last_2000_chars(monkeypatch, tmp_path):
    req = _make_req(tmp_path)
    _patch_fake_worker(
        monkeypatch,
        tmp_path,
        """
import sys
print("HEAD_MARKER_" + ("A" * 2400))
print("TAIL_MARKER_" + ("B" * 200))
sys.exit(1)
""",
    )
    with pytest.raises(LocalLayoutError) as exc_info:
        runner.run_layout(req)
    msg = str(exc_info.value)
    assert "exit 1" in msg
    assert "TAIL_MARKER_" in msg
    assert "HEAD_MARKER_" not in msg


@pytest.mark.parametrize("exit_mode", ["sigkill", "exit137"])
def test_runner_oom_kill_message(monkeypatch, tmp_path, exit_mode):
    req = _make_req(tmp_path)
    action = "os.kill(os.getpid(), signal.SIGKILL)" if exit_mode == "sigkill" else "sys.exit(137)"
    _patch_fake_worker(
        monkeypatch,
        tmp_path,
        f"""
import os, signal, sys
print("allocating onnx buffers", flush=True)
{action}
""",
    )
    with pytest.raises(LocalLayoutError) as exc_info:
        runner.run_layout(req)
    msg = str(exc_info.value)
    assert "killed, probably out of memory" in msg
    assert "allocating onnx buffers" in msg


def test_runner_timeout_kills_child_and_process_group(monkeypatch, tmp_path):
    req = _make_req(tmp_path)
    monkeypatch.setattr(runner, "RSS_POLL_INTERVAL_S", 0.02)
    pids_file = tmp_path / "pids.json"
    _patch_fake_worker(
        monkeypatch,
        tmp_path,
        f"""
import json, os, pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
pathlib.Path({str(pids_file)!r}).write_text(json.dumps([os.getpid(), child.pid]))
print("worker still running", flush=True)
time.sleep(30)
""",
    )
    with pytest.raises(LocalLayoutError, match="timed out"):
        runner.run_layout(req, timeout_s=0.35)

    parent_pid, child_pid = json.loads(pids_file.read_text())
    time.sleep(0.05)
    for pid in (parent_pid, child_pid):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_runner_soft_time_limit_kills_child_and_releases_slot(monkeypatch, tmp_path):
    from celery.exceptions import SoftTimeLimitExceeded

    req = _make_req(tmp_path)
    monkeypatch.setattr(runner, "RSS_POLL_INTERVAL_S", 0.02)
    pids_file = tmp_path / "pids_soft.json"
    released: list[bool] = []

    script = tmp_path / "fake_worker_soft.py"
    script.write_text(
        f"""
import json, os, pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
pathlib.Path({str(pids_file)!r}).write_text(json.dumps([os.getpid(), child.pid]))
time.sleep(30)
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(runner, "_build_command", lambda j, r: [sys.executable, str(script), str(j), str(r)])

    from contextlib import contextmanager

    class _FakeSlot:
        def update(self, rss_mb):
            pass

    @contextmanager
    def _fake_slot(need_mb: int, *, wait_s: float = 300.0):
        try:
            yield _FakeSlot()
        finally:
            released.append(True)

    monkeypatch.setattr(ram_gate, "layout_slot", _fake_slot)

    orig_wait = runner._wait_for_process

    def _raise_soft(proc, slot, log_path, timeout_s):
        deadline = time.monotonic() + 2.0
        while not pids_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(runner, "_wait_for_process", _raise_soft)

    with pytest.raises(SoftTimeLimitExceeded):
        runner.run_layout(req, wait_s=10, timeout_s=5)

    assert released == [True]
    parent_pid, child_pid = json.loads(pids_file.read_text())
    time.sleep(0.05)
    for pid in (parent_pid, child_pid):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert orig_wait is not None


def test_runner_docstring_and_no_database_import():
    assert "release_read_tx" in (runner.run_layout.__doc__ or "")
    src = Path(runner.__file__).read_text(encoding="utf-8")
    assert "app.database" not in src
