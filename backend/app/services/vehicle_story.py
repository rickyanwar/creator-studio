"""Card picture for a Facebook news post about a car, where no person can be the subject.

The source picture tells which team the story is about. The card then shows a verified gallery
photo of a car of that team, so a launch date or an upgrade story does not end without an image.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func

from app.database import release_read_tx
from app.models.f1_drivers import F1Driver
from app.services import visual_engine
from app.services.ig_content_classifier import is_f1_niche
from app.services.local_layout import roles, service, vehicle_check
from app.services.local_layout.echo import is_upload_echo
from app.services.local_layout.types import SourcePhoto
from app.services.speaker_design import SpeakerDesignResult

logger = logging.getLogger(__name__)

_TEAM_NOISE = frozenset({"f1", "team", "racing", "scuderia", "formula", "one"})
MIN_PHOTOS = 2


def _team_words(name: str) -> frozenset[str]:
    return frozenset(roles._normalize(name).split()) - _TEAM_NOISE


def _same_team(known: str, seen: str) -> bool:
    words = _team_words(known)
    return bool(words) and words <= _team_words(seen)


def is_vehicle_story(seen: roles.SeenImage) -> bool:
    """The car is the subject and nobody's face is part of the picture."""
    has_face = any(p.role != "background" and p.face_visible for p in seen.people)
    return seen.confidence >= roles.CONF_MIN and seen.vehicle_present and seen.vehicle_role == "main" and not has_face


def story_drivers(db: Any, seen: roles.SeenImage, text: str) -> list[F1Driver]:
    """Drivers of the team the picture or the text names; the driver of the pictured car comes first."""
    season = db.query(func.max(F1Driver.season)).scalar()
    drivers = db.query(F1Driver).filter(F1Driver.season == season).order_by(F1Driver.id).all() if season else []
    teams = {d.team_name for d in drivers if d.team_name}
    in_text = {t for t in teams if _same_team(t, text)}
    on_car = {t for t in teams if seen.team and _same_team(t, seen.team)}
    numbered = [d for d in drivers if seen.race_number.isdigit() and d.number == int(seen.race_number)]
    by_number = {d.team_name for d in numbered}
    named = in_text or on_car or by_number
    if len(named) != 1 or (by_number and on_car and not by_number & on_car):
        return []  # no team, several teams, or number and livery disagree: never guess
    team = next(iter(named))
    first = [d for d in numbered if d.team_name == team]
    return [*first, *(d for d in drivers if d.team_name == team and d not in first)]


def _car_photos(db: Any, drivers: list[tuple[str, int]], sport: str) -> list[SourcePhoto]:
    found: list[SourcePhoto] = []
    for name in dict.fromkeys(name for name, _ in drivers):
        found.extend(vehicle_check.gather_and_verify_vehicles(
            db, (), owner=name, vehicle_kind="car", sport=sport, exclude_paths={p.path for p in found},
        ))
        if len(found) >= MIN_PHOTOS:
            break
    return found


def _engine_label(res: Any) -> tuple[str | None, str]:
    if res.engine == "gptcli":
        return "chatgpt", ""
    if res.engine == "9router" and res.meta.get("fallback_from") == "gptcli":
        return "codex_fallback", f"ChatGPT {res.meta.get('reason')} → Codex"
    return ("codex" if res.engine == "9router" else None), ""


def compose_vehicle_design(
    db: Any, fanpage: Any, job: Any, *, source_image_path: str | None, source_text: str, sport: str,
) -> SpeakerDesignResult | None:
    """Picture of a verified car of the story's team, or None when the story is not about a car."""
    edit = None
    try:
        fmt = service.local_layout_format(db, fanpage, sport)
        if fmt is None or not is_f1_niche([sport]) or not source_image_path or not Path(source_image_path).is_file():
            return None
        source = Path(source_image_path).read_bytes()
        service.commit_pending(db)
        release_read_tx(db)
        seen = roles.read_source_image(source, roles.TextRoles(main=None, text=source_text), sport)
        if not is_vehicle_story(seen):
            return None
        drivers = [(d.full_name or d.surname, d.number) for d in story_drivers(db, seen, source_text)]
        if not drivers:
            logger.info("vehicle story skipped for job=%s: no clear team", getattr(job, "id", None))
            return None
        photos = _car_photos(db, drivers, sport)
        if not photos:
            logger.info("vehicle story skipped for job=%s: no verified car photo of %s", getattr(job, "id", None), [n for n, _ in drivers])
            return None
        decision = roles.RoleDecision(True, photos[0].subject, None, True, "car", "car story")
        edit = service.make_local_edit(
            db, fmt, decision, main_photos=(), second_photos=(), vehicle_photos=photos,
            job_id=getattr(job, "id", None), sport=sport,
        )
        if edit is None:
            return None
        request = visual_engine.GenerationRequest(
            layout="action", refs=edit.refs, prompt=edit.prompt, size=edit.size, quality="high",
        )
        res = visual_engine.generate_ex(db, request, fanpage_id=getattr(fanpage, "id", None))
        if is_upload_echo(res.image, request.refs):
            logger.warning("vehicle story rejected: engine returned an uploaded image")
            return None
        image = service.finalize(res.image, edit, fmt)
        meta = service.metadata(decision, edit)
        service.record_job_analysis(job, meta)
        engine, engine_note = _engine_label(res)
        return SpeakerDesignResult(
            image_bytes=image, engine=engine, local_layout=meta,
            engine_note=service.append_note(engine_note, service.note(decision, edit)) or "",
        )
    except (SoftTimeLimitExceeded, visual_engine.VisualEngineDeferred):
        raise
    except Exception as exc:
        logger.warning("vehicle story failed for job=%s: %s", getattr(job, "id", None), exc)
        return None
    finally:
        service.cleanup(edit)
