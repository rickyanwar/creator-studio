"""Service-layer orchestration and lifecycle helpers for local photo layouts."""
from __future__ import annotations

import logging
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from celery.exceptions import SoftTimeLimitExceeded

from app.config import get_settings
from app.database import release_read_tx
from app.models.settings import Settings
from app.services import photo_usage
from app.services.local_layout import formats
from app.services.local_layout.echo import is_upload_echo
from app.services.local_layout.finish import finish_image
from app.services.local_layout.formats import ImageFormat
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.runner import run_layout
from app.services.local_layout.types import (
    LayoutBusy,
    LayoutKind,
    LayoutRejected,
    LayoutRequest,
    LayoutResult,
    LocalEdit,
    LocalLayoutError,
    SourcePhoto,
    VehicleKind,
    is_source_circle,
)

logger = logging.getLogger(__name__)

NOTE_MAX_LEN = 200
ANALYSIS_KEY = "local_layout"
DEFAULT_BUDGET_S = 360.0
IG_REDESIGN_BUDGET_S = 240.0
MIN_ATTEMPT_REMAINING_S = 60.0
MAX_WAIT_S = 300.0
MAX_TIMEOUT_S = 180.0
SHORT_BODY_SHARE = 0.85  # a photo that ends above this share of the card needs an invented body

_MOTORSPORT_RE = re.compile(
    r"\b("
    r"motorsports?|formula\s*(?:1|one|2|3|e)|f[123]|f1\s*academy|"
    r"motogp|moto\s*gp|moto[23]|motorcycles?|motorbikes?|motocross|"
    r"worldsbk|wsbk|worldssp|worldwcr|superbikes?|sbk|"
    r"gt\d?|gtwc|gt\s+world\s+challenge|dtm|"
    r"endurance|wec|imsa|le\s*mans|"
    r"nascar|indy\s*car|indy\s*500|"
    r"rally|wrc|dakar|grand\s+prix"
    r")\b",
    re.IGNORECASE,
)
_MOTORCYCLE_RE = re.compile(
    r"\b(motogp|moto\s*gp|moto[23]|worldsbk|wsbk|worldssp|worldwcr|superbikes?|sbk|motorcycles?|motorbikes?|motocross)\b",
    re.IGNORECASE,
)
_LOCAL_LAYOUT_DIR_RE = re.compile(r"^job_[A-Za-z0-9_-]+_[0-9a-f]{16}$")


def is_motorsport(sport: str | None) -> bool:
    """Return True when sport names a motorsport series or discipline."""
    if not isinstance(sport, str) or not sport.strip():
        return False
    return bool(_MOTORSPORT_RE.search(sport))


def commit_pending(db: Any) -> bool:
    """Commit pending ORM changes when present so release_read_tx can close transactions."""
    if db is None or not callable(getattr(db, "commit", None)):
        return False
    if getattr(db, "new", None) or getattr(db, "dirty", None) or getattr(db, "deleted", None):
        db.commit()
        return True
    return False


def _is_enabled(db: Any) -> bool:
    if db is None or not callable(getattr(db, "query", None)):
        return False
    try:
        row = db.query(Settings).first()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout: failed to query settings: %s", exc)
        return False
    val = getattr(row, "local_layout_enabled", False)
    return isinstance(val, (bool, int)) and bool(val)


def configured_format_key(db: Any, fanpage: Any) -> str:
    """Return the brand's active format key when global switch is on, ignoring sport."""
    if fanpage is None or not _is_enabled(db):
        return ""
    key = getattr(fanpage, "image_format_key", None)
    if not isinstance(key, str) or not formats.is_known_format(key):
        return ""
    return key


def local_layout_format(db: Any, fanpage: Any, sport: str | None) -> ImageFormat | None:
    """Return the active ImageFormat when enabled, configured on the brand, and motorsport."""
    key = configured_format_key(db, fanpage)
    if not key or not is_motorsport(sport):
        return None
    try:
        fmt = formats.get_format(key)
    except KeyError:
        return None
    if fmt.sports:
        fmt_sports = {s.strip().lower() for s in fmt.sports if s.strip()}
        norm_sport = (sport or "").strip().lower()
        if "motorsport" not in fmt_sports and norm_sport not in fmt_sports:
            return None
    return fmt


def active_format_key(db: Any, fanpage: Any, sport: str | None) -> str:
    """Return the active format key for reuse keys, or empty string when inactive."""
    fmt = local_layout_format(db, fanpage, sport)
    return fmt.key if fmt is not None else ""


def resolve_vehicle_kind(decision: RoleDecision, sport: str) -> VehicleKind:
    if decision.vehicle_kind in ("motorcycle", "car"):
        return decision.vehicle_kind  # type: ignore[return-value]
    if isinstance(sport, str) and _MOTORCYCLE_RE.search(sport):
        return "motorcycle"
    return "car"


_resolve_vehicle_kind = resolve_vehicle_kind


def _clean_photos(photos: Sequence[SourcePhoto] | None) -> tuple[SourcePhoto, ...]:
    if not photos:
        return ()
    return tuple(p for p in photos if isinstance(p, SourcePhoto) and isinstance(p.path, str) and bool(p.path.strip()))


def _new_out_dir(job_id: Any) -> Path:
    raw_id = str(job_id) if job_id is not None else "preview"
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", raw_id) or "job"
    base = Path(get_settings().storage_base_path) / "designs" / "local_layout"
    return base / f"job_{safe_id}_{secrets.token_hex(8)}"


def _build_local_edit(fmt: ImageFormat, result: LayoutResult, vehicle_kind: VehicleKind | None) -> LocalEdit:
    refs = (
        (result.layout_path, result.main.path, result.second.path, result.closeups_path)
        if result.second is not None
        else (result.layout_path, result.main.path, result.closeups_path)
    )
    prompt_vk = vehicle_kind if result.kind in ("vehicle", "single_vehicle") else None
    photo_bottom = result.info.get("photo_bottom")
    is_body_short = (
        result.kind in ("single_person", "inset") and isinstance(photo_bottom, (int, float))
        and photo_bottom < SHORT_BODY_SHARE * fmt.canvas[1]
    )
    is_same_person = result.second is not None and bool(result.main.subject) and result.second.subject == result.main.subject
    source_circle = result.kind == "inset" and result.second is not None and is_source_circle(result.second.path)
    prompt = formats.build_prompt(
        fmt,
        result.kind,
        prompt_vk,
        is_body_short=is_body_short,
        is_same_person=is_same_person,
        is_source_circle=source_circle,
    )
    return LocalEdit(
        format_key=fmt.key,
        kind=result.kind,
        refs=refs,
        prompt=prompt,
        size=fmt.request_size,
        main=result.main,
        second=result.second,
    )


def _load_vehicles(
    vehicle_photos: Sequence[SourcePhoto],
    vehicle_loader: Callable[[], Sequence[SourcePhoto]] | None,
    deadline: float,
) -> tuple[SourcePhoto, ...]:
    direct = _clean_photos(vehicle_photos)
    if direct:
        return direct
    if vehicle_loader is None or (deadline - time.monotonic()) < MIN_ATTEMPT_REMAINING_S:
        return ()
    return _clean_photos(vehicle_loader())


def _order_second_photos(db: Any, photos: tuple[SourcePhoto, ...]) -> tuple[SourcePhoto, ...]:
    """Keep any source circle first, ahead of gallery rotation (owner 2026-12-21, job 28367)."""
    circles = tuple(p for p in photos if is_source_circle(p.path))
    if not circles:
        return photo_usage.fresh_photos_first(db, photos)
    gallery = tuple(p for p in photos if not is_source_circle(p.path))
    return circles + (photo_usage.fresh_photos_first(db, gallery) if gallery else ())


def _try_attempt(
    db: Any,
    fmt: ImageFormat,
    kind: LayoutKind,
    req_main: tuple[SourcePhoto, ...],
    req_second: tuple[SourcePhoto, ...],
    req_vk: VehicleKind | None,
    out_dir: Path,
    deadline: float,
) -> tuple[LocalEdit | None, bool, str | None]:
    remaining = deadline - time.monotonic()
    if remaining < MIN_ATTEMPT_REMAINING_S:
        return None, False, f"{kind} skipped: budget exhausted ({remaining:.1f}s left)"
    wait_s = min(remaining - MIN_ATTEMPT_REMAINING_S, MAX_WAIT_S)
    timeout_s = min(remaining, MAX_TIMEOUT_S)
    req = LayoutRequest(
        kind=kind, main=photo_usage.fresh_photos_first(db, req_main), second=_order_second_photos(db, req_second),
        vehicle_kind=req_vk,
        format_key=fmt.key, out_dir=str(out_dir),
    )
    release_read_tx(db)
    try:
        result = run_layout(req, wait_s=wait_s, timeout_s=timeout_s)
        return _build_local_edit(fmt, result, req_vk), False, None
    except SoftTimeLimitExceeded:
        raise
    except LayoutRejected as exc:
        return None, True, f"{kind} rejected: {exc.reason}"
    except (LayoutBusy, LocalLayoutError) as exc:
        return None, False, f"{kind} failed: {exc}"
    except Exception as exc:
        return None, False, f"{kind} unexpected error: {exc}"


def _run_with_fallbacks(
    db: Any, fmt: ImageFormat, decision: RoleDecision, *, main_cands: tuple[SourcePhoto, ...],
    second_cands: tuple[SourcePhoto, ...], vehicle_photos: Sequence[SourcePhoto],
    vehicle_loader: Callable[[], Sequence[SourcePhoto]] | None, vehicle_kind: VehicleKind,
    out_dir: Path, deadline: float, job_id: Any,
) -> LocalEdit | None:
    allowed, last_error = set(fmt.layouts), None

    def _attempt(kind: LayoutKind, m: tuple[SourcePhoto, ...], s: tuple[SourcePhoto, ...], vk: VehicleKind | None) -> tuple[LocalEdit | None, bool]:
        nonlocal last_error
        edit, can_fb, err = _try_attempt(db, fmt, kind, m, s, vk, out_dir, deadline)
        if err:
            last_error = err
        return edit, can_fb

    if decision.vehicle_only:
        veh_cands = _load_vehicles(vehicle_photos, vehicle_loader, deadline) if "single_vehicle" in allowed else ()
        if veh_cands and (edit := _attempt("single_vehicle", veh_cands, (), vehicle_kind)[0]) is not None:
            return edit
    elif main_cands:
        can_continue = True
        if decision.second and second_cands and "inset" in allowed:
            edit, can_continue = _attempt("inset", main_cands, second_cands, None)
            if edit is not None:
                return edit
        # person + vehicle is a MotoGP look only: an F1 driver never stands beside the car (owner 2026-12-17)
        if can_continue and "vehicle" in allowed and vehicle_kind == "motorcycle" and (veh_cands := _load_vehicles(vehicle_photos, vehicle_loader, deadline)):
            edit, can_continue = _attempt("vehicle", main_cands, veh_cands, vehicle_kind)
            if edit is not None:
                return edit
        if can_continue and "single_person" in allowed and (edit := _attempt("single_person", main_cands, (), None)[0]) is not None:
            return edit

    if last_error:
        logger.warning("local_layout skipped for job=%s format=%s (%s)", job_id, fmt.key, last_error)
    return None


def make_local_edit(
    db: Any, fmt: ImageFormat, decision: RoleDecision, *, main_photos: Sequence[SourcePhoto],
    second_photos: Sequence[SourcePhoto], vehicle_photos: Sequence[SourcePhoto] = (),
    job_id: Any, sport: str = "", budget_s: float = DEFAULT_BUDGET_S,
    vehicle_loader: Callable[[], Sequence[SourcePhoto]] | None = None,
) -> LocalEdit | None:
    """Build a LocalEdit by running the layout worker, with inset fallbacks and safe cleanup."""
    if not decision.confident:
        return None
    main_cands, second_cands = _clean_photos(main_photos), _clean_photos(second_photos)
    if not decision.vehicle_only and not main_cands:
        return None
    allowed = set(fmt.layouts)
    if (decision.vehicle_only and "single_vehicle" not in allowed) or (
        not decision.vehicle_only and not any(k in allowed for k in ("inset", "vehicle", "single_person"))
    ):
        return None
    deadline = time.monotonic() + float(budget_s)
    if (deadline - time.monotonic()) < MIN_ATTEMPT_REMAINING_S:
        logger.warning("local_layout skipped for job=%s format=%s (budget %.1fs < %.0fs)", job_id, fmt.key, budget_s, MIN_ATTEMPT_REMAINING_S)
        return None
    out_dir, edit = _new_out_dir(job_id), None
    try:
        edit = _run_with_fallbacks(
            db, fmt, decision, main_cands=main_cands, second_cands=second_cands,
            vehicle_photos=vehicle_photos, vehicle_loader=vehicle_loader,
            vehicle_kind=resolve_vehicle_kind(decision, sport), out_dir=out_dir, deadline=deadline, job_id=job_id,
        )
        if edit is not None:
            photo_usage.mark_used(db, (edit.main, edit.second))
        return edit
    finally:
        if edit is None:
            shutil.rmtree(out_dir, ignore_errors=True)


def cleanup(edit: LocalEdit | None) -> None:
    """Remove the temporary layout folder created for this LocalEdit."""
    if edit is None or not edit.refs:
        return
    try:
        parent = Path(edit.refs[0]).parent
        if parent.parent.name == "local_layout" and _LOCAL_LAYOUT_DIR_RE.match(parent.name):
            shutil.rmtree(parent, ignore_errors=True)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout cleanup failed: %s", exc)


def finalize(image: bytes, edit: LocalEdit, fmt: ImageFormat) -> bytes:
    """Verify the raw engine output is not an uploaded ref, then apply finish parameters."""
    if is_upload_echo(image, edit.refs):
        raise LocalLayoutError("engine returned an uploaded image")
    return finish_image(image, fmt.finish)


def metadata(decision: RoleDecision, edit: LocalEdit) -> dict[str, Any]:
    """Return structured metadata stored under design_analysis_json['local_layout']."""
    main_name = edit.main.subject or decision.main
    second_name = None
    if edit.kind == "inset":
        second_name = (edit.second.subject if edit.second is not None else None) or decision.second
    return {
        "format": edit.format_key,
        "kind": edit.kind,
        "main": main_name,
        "second": second_name,
        "reason": decision.reason,
    }


def note_from_meta(meta: dict[str, Any]) -> str:
    """Format a short human-readable note from metadata."""
    fmt_key = str(meta.get("format") or "")
    kind = str(meta.get("kind") or "")
    main_name = str(meta.get("main") or "").strip()
    second_name = str(meta.get("second") or "").strip()
    if kind == "inset":
        detail = f"main {main_name or 'unknown'}, inset {second_name or 'unknown'}"
    elif main_name:
        detail = f"main {main_name}"
    else:
        detail = ""
    parts = [f"real photo format {fmt_key}".strip(), kind, detail]
    return " · ".join(p for p in parts if p)


def note(decision: RoleDecision, edit: LocalEdit) -> str:
    """Format a short engine note for this local layout edit."""
    return note_from_meta(metadata(decision, edit))


def append_note(existing: str | None, extra: str | None, max_len: int = NOTE_MAX_LEN) -> str | None:
    """Append extra note text to an existing engine note within max_len."""
    if not extra or not extra.strip():
        return existing[:max_len] if isinstance(existing, str) and existing else existing
    base = existing.strip() if isinstance(existing, str) else ""
    combined = f"{base} · {extra.strip()}" if base else extra.strip()
    return combined[:max_len]


def record_job_analysis(job: Any, meta: dict[str, Any] | None) -> None:
    """Record local_layout metadata on job.design_analysis_json without in-place mutation."""
    if job is None or not meta:
        return
    raw = getattr(job, "design_analysis_json", None)
    if raw is not None and not isinstance(raw, dict):
        return
    job.design_analysis_json = {**(raw or {}), ANALYSIS_KEY: meta}


def clear_job_analysis(job: Any) -> None:
    """Remove stale local_layout metadata from job.design_analysis_json when present."""
    if job is None:
        return
    raw = getattr(job, "design_analysis_json", None)
    if not isinstance(raw, dict) or ANALYSIS_KEY not in raw:
        return
    cleaned = dict(raw)
    cleaned.pop(ANALYSIS_KEY, None)
    job.design_analysis_json = cleaned
