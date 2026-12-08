"""Media library API for Mode 7 background music and green-screen overlays."""

from datetime import datetime
import json
import logging
import math
from pathlib import Path
import subprocess
import tempfile
from typing import Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile, status
from pydantic import BaseModel

from app.api.deps import CurrentUser, DB
from app.config import get_settings
from app.models.media_library import MediaLibraryItem
from app.schemas.yt_clip_enhance import (
    GLITCH_MODES,
    LANGUAGES,
    MUSIC_MODES,
    ORIGINAL_AUDIO,
    OVERLAY_POSITIONS,
    OVERLAY_TIMINGS,
)
from app.services.tts_voices import TTS_VOICES

router = APIRouter(prefix="/media-library", tags=["media-library"])
logger = logging.getLogger(__name__)

_CHUNK_SIZE = 64 * 1024

_KIND_RULES: dict[str, dict] = {
    "music": {
        "extensions": frozenset({".mp3", ".m4a", ".aac", ".wav", ".ogg"}),
        "max_bytes": 20 * 1024 * 1024,
        "min_duration_s": 10.0,
        "max_duration_s": 600.0,
        "required_stream": "audio",
    },
    "overlay": {
        "extensions": frozenset({".mp4", ".mov", ".webm"}),
        "max_bytes": 40 * 1024 * 1024,
        "min_duration_s": 0.5,
        "max_duration_s": 60.0,
        "required_stream": "video",
    },
}


class MediaLibraryItemOut(BaseModel):
    id: int
    kind: str
    name: str
    duration_s: float
    size_bytes: int
    url: str
    created_at: datetime

    model_config = {"from_attributes": True}


def _probe_media(path: Path) -> tuple[float, set[str]]:
    """Run ffprobe on a media file and return (duration_s, stream_codec_types)."""
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type",
                "-of", "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=422, detail=f"Media probe failed: {exc}") from exc

    if proc.returncode != 0:
        raise HTTPException(status_code=422, detail="Invalid or unreadable media file")

    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail="Failed to parse media metadata") from exc

    raw_duration = (payload.get("format") or {}).get("duration")
    try:
        duration_s = float(raw_duration)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Media duration could not be determined") from exc

    if not math.isfinite(duration_s) or duration_s <= 0:
        raise HTTPException(status_code=422, detail="Media duration must be positive")

    stream_types = {
        s.get("codec_type")
        for s in (payload.get("streams") or [])
        if isinstance(s, dict) and s.get("codec_type")
    }
    return duration_s, stream_types


def _stream_to_temp_file(upload: UploadFile, dest_dir: Path, ext: str, max_bytes: int) -> tuple[Path, int]:
    """Stream an uploaded file in chunks to dest_dir, rejecting payloads over max_bytes with 413."""
    size_bytes = 0
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=dest_dir, prefix=".upload_", suffix=ext, delete=False
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            while True:
                chunk = upload.file.read(_CHUNK_SIZE)
                if not chunk:
                    break
                size_bytes += len(chunk)
                if size_bytes > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds maximum size of {max_bytes // (1024 * 1024)} MB",
                    )
                tmp_file.write(chunk)
        return tmp_path, size_bytes
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


@router.get("", response_model=list[MediaLibraryItemOut])
def list_media_library(
    db: DB,
    _: CurrentUser,
    kind: Optional[Literal["music", "overlay"]] = None,
):
    query = db.query(MediaLibraryItem)
    if kind is not None:
        query = query.filter(MediaLibraryItem.kind == kind)
    return query.order_by(MediaLibraryItem.created_at.desc(), MediaLibraryItem.id.desc()).all()


@router.get("/enhance-options")
def get_enhance_options(_: CurrentUser):
    return {
        "languages": list(LANGUAGES),
        "voices": [
            {"name": k, "gender": v["gender"], "label": v["label"]}
            for k, v in TTS_VOICES.items()
        ],
        "original_audio": list(ORIGINAL_AUDIO),
        "music_modes": list(MUSIC_MODES),
        "glitch_modes": list(GLITCH_MODES),
        "overlay_positions": list(OVERLAY_POSITIONS),
        "overlay_timings": list(OVERLAY_TIMINGS),
    }


def _validate_upload(kind: str, name: str, filename: str | None) -> tuple[dict, str, str]:
    """Validate kind, display name, and file extension against _KIND_RULES."""
    rules = _KIND_RULES.get(kind)
    if rules is None:
        raise HTTPException(status_code=422, detail="kind must be 'music' or 'overlay'")

    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=422, detail="name must not be empty")

    ext = Path(filename or "").suffix.lower()
    if ext not in rules["extensions"]:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported file extension for {kind}: {ext or '(none)'}",
        )
    return rules, clean_name, ext


def _validate_probed_media(tmp_path: Path, kind: str, rules: dict, size_bytes: int) -> float:
    """Probe the temporary upload and enforce stream presence and duration limits."""
    if size_bytes == 0:
        raise HTTPException(status_code=422, detail="Uploaded file is empty")

    duration_s, stream_types = _probe_media(tmp_path)
    required_stream = rules["required_stream"]
    if required_stream not in stream_types:
        raise HTTPException(
            status_code=422,
            detail=f"{kind.capitalize()} file must contain a {required_stream} stream",
        )

    min_dur = rules["min_duration_s"]
    max_dur = rules["max_duration_s"]
    if duration_s < min_dur or duration_s > max_dur:
        raise HTTPException(
            status_code=422,
            detail=f"{kind.capitalize()} duration must be between {min_dur}s and {max_dur}s",
        )
    return duration_s


def _store_upload(file: UploadFile, kind: str, rules: dict, ext: str, settings) -> tuple[Path, float, int, str]:
    """Stream, probe, and move an uploaded file into the media library with 0644 permissions."""
    dest_dir = Path(settings.storage_base_path) / "library" / kind
    dest_dir.mkdir(parents=True, exist_ok=True)

    tmp_path, size_bytes = _stream_to_temp_file(file, dest_dir, ext, rules["max_bytes"])
    final_path: Optional[Path] = None
    try:
        duration_s = _validate_probed_media(tmp_path, kind, rules, size_bytes)
        filename = f"{uuid4().hex}{ext}"
        final_path = dest_dir / filename
        tmp_path.replace(final_path)
        tmp_path = None
        final_path.chmod(0o644)
        return final_path, duration_s, size_bytes, filename
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        if final_path is not None:
            final_path.unlink(missing_ok=True)
        raise


@router.post("", response_model=MediaLibraryItemOut, status_code=status.HTTP_201_CREATED)
def upload_media_item(
    db: DB,
    _: CurrentUser,
    kind: str = Form(...),
    name: str = Form(..., max_length=120),
    file: UploadFile = File(...),
):
    rules, clean_name, ext = _validate_upload(kind, name, file.filename)
    settings = get_settings()
    final_path, duration_s, size_bytes, filename = _store_upload(file, kind, rules, ext, settings)
    try:
        url = settings.storage_base_url.rstrip("/") + f"/library/{kind}/{filename}"
        item = MediaLibraryItem(
            kind=kind,
            name=clean_name,
            file_path=str(final_path),
            url=url,
            duration_s=duration_s,
            size_bytes=size_bytes,
        )
        db.add(item)
        db.commit()
        db.refresh(item)
        return item
    except Exception:
        final_path.unlink(missing_ok=True)
        raise


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_media_item(item_id: int, db: DB, _: CurrentUser):
    item = db.query(MediaLibraryItem).filter_by(id=item_id).first()
    if not item:
        raise HTTPException(status_code=404, detail="Media item not found")

    lib_root = (Path(get_settings().storage_base_path) / "library").resolve()
    p = Path(item.file_path)
    can_unlink = not p.is_symlink() and p.resolve().is_relative_to(lib_root)
    db.delete(item)
    db.commit()
    if can_unlink:
        p.unlink(missing_ok=True)
    else:
        logger.warning("Refusing to unlink media file outside library: id=%s path=%s", item_id, p)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
