"""Offline models of the layout step, stored with the app's other downloaded models."""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import http.client
import logging
import os
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from app.services.local_layout.types import LocalLayoutError

logger = logging.getLogger(__name__)

DOWNLOAD_TIMEOUT_S = 120
LOCK_TIMEOUT_S = 170.0
STALE_TEMP_AGE_S = 3600.0
_LOCK_POLL_S = 0.2
_CHUNK = 1 << 20

_VERIFIED_PATHS: set[tuple[str, str]] = set()
_VERIFIED_LOCK = threading.Lock()


@dataclass(frozen=True)
class ModelFile:
    filename: str
    md5: str
    url: str


MODELS = {
    "yunet": ModelFile(
        "face_detection_yunet_2023mar.onnx", "4ae92eeb150c82ce15ac80738b3b8167",
        "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
    ),
    "isnet": ModelFile(
        "isnet-general-use.onnx", "fc16ebd8b0c10d971d3513d564d01e29",
        "https://github.com/danielgatis/rembg/releases/download/v0.0.0/isnet-general-use.onnx",
    ),
    "modnet": ModelFile(
        "modnet.onnx", "d0ded73e80bc0d38a64e2286486e4ea3",
        "https://huggingface.co/Xenova/modnet/resolve/main/onnx/model.onnx",
    ),
}


def models_dir() -> Path:
    override = os.getenv("LOCAL_LAYOUT_MODELS_DIR")
    if override:
        return Path(override)
    from app.config import get_settings

    return Path(get_settings().storage_base_path) / "sr_models"


def _is_verified(target: Path, md5: str) -> bool:
    key = (str(target), md5)
    with _VERIFIED_LOCK:
        if key not in _VERIFIED_PATHS:
            return False
    if target.is_file() and target.stat().st_size > 0:
        return True
    with _VERIFIED_LOCK:
        _VERIFIED_PATHS.discard(key)
    return False


def _mark_verified(target: Path, md5: str) -> None:
    with _VERIFIED_LOCK:
        _VERIFIED_PATHS.add((str(target), md5))


def _file_md5(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 - integrity check of a fixed file, not security
    try:
        with open(path, "rb") as handle:
            while chunk := handle.read(_CHUNK):
                digest.update(chunk)
    except OSError as exc:
        logger.warning("Cannot read existing layout model %s: %s", path.name, exc)
        return ""
    return digest.hexdigest()


@contextlib.contextmanager
def _model_lock(lock_path: Path, timeout_s: float) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    locked = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise LocalLayoutError(f"cannot lock {lock_path.name}: {exc}") from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LocalLayoutError(f"timed out waiting for model lock {lock_path.name}") from exc
                time.sleep(min(_LOCK_POLL_S, remaining))
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _cleanup_stale_temps(target: Path, filename: str, max_age_s: float = STALE_TEMP_AGE_S) -> None:
    cutoff = time.time() - max_age_s
    for candidate in target.parent.glob(f".{filename}.*"):
        try:
            if candidate.is_file() and candidate.stat().st_mtime < cutoff:
                candidate.unlink(missing_ok=True)
        except OSError:
            pass


def _download(model: ModelFile, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.md5()  # noqa: S324 - integrity check of a fixed file, not security
    handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{model.filename}.")
    try:
        req = urllib.request.Request(model.url, headers={"User-Agent": "ig-fb-reposter"})
        with os.fdopen(handle, "wb") as out, urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_S) as src:
            while chunk := src.read(_CHUNK):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != model.md5:
            raise LocalLayoutError(f"checksum mismatch for {model.filename}")
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, target)
    except LocalLayoutError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise LocalLayoutError(f"cannot download {model.filename}: {exc}") from exc
    finally:
        Path(temp_name).unlink(missing_ok=True)


def model_path(name: str) -> str:
    if name not in MODELS:
        raise LocalLayoutError(f"unknown layout model: {name}")
    model = MODELS[name]
    target = models_dir() / model.filename
    if _is_verified(target, model.md5):
        return str(target)

    with _model_lock(Path(f"{target}.lock"), LOCK_TIMEOUT_S):
        if _is_verified(target, model.md5):
            return str(target)
        _cleanup_stale_temps(target, model.filename)
        if target.is_file() and target.stat().st_size > 0:
            if _file_md5(target) == model.md5:
                _mark_verified(target, model.md5)
                return str(target)
            logger.warning("Checksum mismatch on existing layout model %s; re-downloading", model.filename)
        logger.info("Downloading layout model %s", model.filename)
        _download(model, target)
        _mark_verified(target, model.md5)
        return str(target)
