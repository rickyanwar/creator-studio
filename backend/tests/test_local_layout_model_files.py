"""Tests for cross-process locking, stale temp cleanup, and MD5 verification in model_files."""
from __future__ import annotations

import hashlib
import http.server
import multiprocessing
from pathlib import Path
import threading
import time

import pytest

from app.services.local_layout import model_files
from app.services.local_layout.types import LocalLayoutError


def _hold_flock_process(lock_path_str: str, target_path_str: str, payload: bytes | None, hold_s: float, ready_ev) -> None:
    import fcntl
    import os

    lock_path = Path(lock_path_str)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ready_ev.set()
        time.sleep(hold_s)
        if payload is not None:
            Path(target_path_str).write_bytes(payload)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class _CountingServer:
    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = routes
        self.requests: list[str] = []
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.requests.append(self.path)
                data = outer.routes.get(self.path, b"")
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: object) -> None:
                pass

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> "_CountingServer":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._srv.shutdown()
        self._srv.server_close()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"


@pytest.fixture(autouse=True)
def _clear_verified():
    model_files._VERIFIED_PATHS.clear()
    yield
    model_files._VERIFIED_PATHS.clear()


def test_unknown_model_raises():
    with pytest.raises(LocalLayoutError, match="unknown layout model"):
        model_files.model_path("nonexistent_model")


def test_cross_process_flock_rechecks_file_and_skips_duplicate_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"valid-model-bytes-v1"
    good_md5 = hashlib.md5(payload).hexdigest()
    models_dir = tmp_path / "sr_models"
    target = models_dir / "shared.onnx"
    lock_path = models_dir / "shared.onnx.lock"
    monkeypatch.setenv("LOCAL_LAYOUT_MODELS_DIR", str(models_dir))

    with _CountingServer({"/shared.onnx": payload}) as srv:
        monkeypatch.setitem(
            model_files.MODELS,
            "test_shared",
            model_files.ModelFile("shared.onnx", good_md5, f"{srv.base_url}/shared.onnx"),
        )
        ctx = multiprocessing.get_context("spawn")
        ready = ctx.Event()
        proc = ctx.Process(
            target=_hold_flock_process,
            args=(str(lock_path), str(target), payload, 0.35, ready),
        )
        proc.start()
        try:
            assert ready.wait(timeout=5.0)
            t0 = time.monotonic()
            out = model_files.model_path("test_shared")
            elapsed = time.monotonic() - t0
        finally:
            proc.join(timeout=5.0)

    assert out == str(target)
    assert elapsed >= 0.25
    assert srv.requests == []


def test_flock_timeout_raises_local_layout_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"bytes"
    good_md5 = hashlib.md5(payload).hexdigest()
    models_dir = tmp_path / "sr_models"
    target = models_dir / "locked.onnx"
    lock_path = models_dir / "locked.onnx.lock"
    monkeypatch.setenv("LOCAL_LAYOUT_MODELS_DIR", str(models_dir))
    monkeypatch.setattr(model_files, "LOCK_TIMEOUT_S", 0.15)
    monkeypatch.setitem(
        model_files.MODELS,
        "test_locked",
        model_files.ModelFile("locked.onnx", good_md5, "http://127.0.0.1:9/locked.onnx"),
    )

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    proc = ctx.Process(
        target=_hold_flock_process,
        args=(str(lock_path), str(target), None, 0.8, ready),
    )
    proc.start()
    try:
        assert ready.wait(timeout=5.0)
        with pytest.raises(LocalLayoutError, match="timed out waiting for model lock"):
            model_files.model_path("test_locked")
    finally:
        proc.join(timeout=5.0)


def test_cleans_only_own_stale_temps_inside_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    payload = b"clean-model"
    good_md5 = hashlib.md5(payload).hexdigest()
    models_dir = tmp_path / "sr_models"
    models_dir.mkdir(parents=True)
    target = models_dir / "mine.onnx"
    target.write_bytes(payload)

    stale_own = models_dir / ".mine.onnx.oldtmp"
    fresh_own = models_dir / ".mine.onnx.freshtmp"
    stale_other = models_dir / ".other.onnx.oldtmp"
    for p in (stale_own, fresh_own, stale_other):
        p.write_bytes(b"tmp")

    old_ts = time.time() - 3700
    os.utime(stale_own, (old_ts, old_ts))
    os.utime(stale_other, (old_ts, old_ts))

    monkeypatch.setenv("LOCAL_LAYOUT_MODELS_DIR", str(models_dir))
    monkeypatch.setitem(
        model_files.MODELS,
        "test_temps",
        model_files.ModelFile("mine.onnx", good_md5, "http://127.0.0.1:9/mine.onnx"),
    )

    out = model_files.model_path("test_temps")
    assert out == str(target)
    assert not stale_own.exists()
    assert fresh_own.exists()
    assert stale_other.exists()


def test_verifies_existing_md5_once_per_process_and_redownloads_on_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_payload = b"good-onnx-content"
    good_md5 = hashlib.md5(good_payload).hexdigest()
    models_dir = tmp_path / "sr_models"
    models_dir.mkdir(parents=True)
    target = models_dir / "verify.onnx"
    target.write_bytes(b"corrupted-content")
    monkeypatch.setenv("LOCAL_LAYOUT_MODELS_DIR", str(models_dir))

    with _CountingServer({"/verify.onnx": good_payload}) as srv:
        monkeypatch.setitem(
            model_files.MODELS,
            "test_verify",
            model_files.ModelFile("verify.onnx", good_md5, f"{srv.base_url}/verify.onnx"),
        )
        hash_calls = 0
        orig_md5 = model_files._file_md5

        def _spy_md5(path: Path) -> str:
            nonlocal hash_calls
            hash_calls += 1
            return orig_md5(path)

        monkeypatch.setattr(model_files, "_file_md5", _spy_md5)

        # First call hashes existing file, sees wrong MD5, re-downloads good payload.
        assert model_files.model_path("test_verify") == str(target)
        assert target.read_bytes() == good_payload
        assert srv.requests == ["/verify.onnx"]
        assert hash_calls == 1

        # Second call in same process uses in-memory verified set without re-hashing.
        assert model_files.model_path("test_verify") == str(target)
        assert hash_calls == 1
        assert srv.requests == ["/verify.onnx"]

        # New process / cleared cache hashes an already-valid existing file once, no download.
        model_files._VERIFIED_PATHS.clear()
        assert model_files.model_path("test_verify") == str(target)
        assert model_files.model_path("test_verify") == str(target)
        assert hash_calls == 2
        assert srv.requests == ["/verify.onnx"]
