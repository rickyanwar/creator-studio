"""Candidate photos of one verified person for the local layout, best first."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import logging
from pathlib import Path
from typing import Any, Collection, Sequence

from celery.exceptions import SoftTimeLimitExceeded

from app.database import release_read_tx
from app.services.local_layout import vehicle_check
from app.services.local_layout.roles import RoleDecision
from app.services.local_layout.types import SourcePhoto
from app.services.local_layout.vehicle_check import VehicleCandidate

logger = logging.getLogger(__name__)
_text_mentions_person = vehicle_check.text_mentions_person
_same_person = vehicle_check._same_person

MAIN_PHOTO_LIMIT = 5
SECOND_PHOTO_LIMIT = 3
MAIN_EXTRA_CHECKS = 4
SECOND_EXTRA_CHECKS = 2
CHECK_WORKERS = 4


@dataclass(frozen=True)
class PosterPeople:
    """The people a news poster really shows, each with photos verified for that person."""
    main: str
    second: str | None
    main_photos: tuple[SourcePhoto, ...] = ()
    second_photos: tuple[SourcePhoto, ...] = ()


def _pick_path(obj: Any, attr: str = "path") -> str | None:
    val = getattr(obj, attr, None)
    return val if isinstance(val, str) and val.strip() else None


def _read_bytes_safe(path: str | None) -> bytes | None:
    if not isinstance(path, str) or not path.strip():
        return None
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


# ── News Pro poster ───────────────────────────────────────────────────────────


def _is_verified_poster_check(chk: Any) -> bool:
    cand, q = getattr(chk, "candidate", None), getattr(chk, "quality", 0)
    return (
        cand is not None and bool(_pick_path(cand, "path_or_url")) and getattr(chk, "person", None) == "yes"
        and getattr(chk, "obstructed", True) is False and getattr(chk, "watermark", True) is False
        and isinstance(q, int) and q >= 3
    )


def _is_spare_hero_check(chk: Any) -> bool:
    """A check from the context/rejected lists that still proves a usable photo of the hero at this event."""
    return (
        _is_verified_poster_check(chk) and getattr(chk, "event_match", "no") != "no"
        and getattr(chk.candidate, "role", None) == "hero"
    )


def _poster_checks_to_photos(checks: Sequence[Any], subject: str, *, exclude_paths: set[str] | None = None) -> list[SourcePhoto]:
    seen, out = set(exclude_paths or ()), []
    for chk in checks:
        if _is_verified_poster_check(chk) and (path := chk.candidate.path_or_url) not in seen:
            seen.add(path)
            out.append(SourcePhoto(path=path, subject=subject, gallery_image_id=getattr(chk.candidate, "gallery_image_id", None)))
    return out


def _brief_hero_name(brief: Any) -> str:
    return next((s.name for s in brief.subjects if getattr(s, "role", None) == "hero" and getattr(s, "name", None)), "")


def _extra_hero_checks(db: Any, brief: Any, story: str, *, skip_paths: set[str], max_checks: int) -> list[Any]:
    """Check gallery photos of the brief hero that the photo selection did not look at yet."""
    from app.services.pro_poster import photos

    if max_checks <= 0:
        return []
    try:
        fresh, seen = [], set(skip_paths)
        for cand in photos.gather_candidates(db, brief):
            path = _pick_path(cand, "path_or_url")
            if cand.role == "hero" and cand.source == "gallery" and path and path not in seen:
                seen.add(path)
                fresh.append(cand)
        if not (batch := fresh[:max_checks]):
            return []
        release_read_tx(db)
        # Candidates and brief are plain dataclasses: no ORM access inside the threads.
        with ThreadPoolExecutor(max_workers=CHECK_WORKERS) as pool:
            checks = list(pool.map(lambda cand: photos.check_photo(cand, brief, story=story), batch))
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout: extra photo checks failed: %s", exc)
        return []
    return [chk for chk in checks if chk.usable_as_hero]


def poster_main_photos(
    db: Any, brief: Any, selection: Any, person: str, story: str, *,
    limit: int = MAIN_PHOTO_LIMIT, max_extra_checks: int = MAIN_EXTRA_CHECKS, exclude_paths: set[str] | None = None,
) -> list[SourcePhoto]:
    """Return up to `limit` photos of `person`, who must be the hero `brief` and `selection` were checked for."""
    if not _same_person(_brief_hero_name(brief), person):
        return []
    chosen = [getattr(selection, "hero", None), getattr(selection, "portrait", None)]
    others = [*(getattr(selection, "context", ()) or ()), *(getattr(selection, "rejected", ()) or ())]
    excluded = set(exclude_paths or ())
    found = _poster_checks_to_photos([*chosen, *(c for c in others if _is_spare_hero_check(c))], person, exclude_paths=excluded)
    if len(found) < limit:
        checked = {
            path for chk in (*chosen, getattr(selection, "face_ref", None), *others)
            if (path := _pick_path(getattr(chk, "candidate", None), "path_or_url"))
        }
        extra = _extra_hero_checks(db, brief, story, skip_paths=checked | excluded, max_checks=max_extra_checks)
        found = [*found, *_poster_checks_to_photos(extra, person, exclude_paths=excluded | {p.path for p in found})]
    return found[:limit]


def _build_secondary_brief(brief: Any, person_name: str, promote_fn: Any) -> Any:
    from app.services.pro_poster.types import Subject

    sec_subj = next((s for s in brief.subjects if getattr(s, "role", None) == "secondary"), None)
    if sec_subj is not None and _same_person(sec_subj.name, person_name):
        return promote_fn(brief)
    matched = next((s for s in brief.subjects if _same_person(getattr(s, "name", ""), person_name)), None)
    others = [replace(s, role="mentioned") if getattr(s, "role", None) == "hero" else s for s in brief.subjects if not _same_person(getattr(s, "name", ""), person_name)]
    return replace(brief, subjects=(Subject(name=person_name, role="hero", team=getattr(matched, "team", None)), *others))


def _other_person_photos(
    db: Any, brief: Any, person: str, story: str, promote_fn: Any, *,
    limit: int, max_extra_checks: int, exclude_paths: set[str] | None = None,
) -> list[SourcePhoto]:
    """Select and verify photos of somebody who is not the brief hero, with a brief about that person."""
    from app.services.pro_poster import photos

    if (own_brief := _build_secondary_brief(brief, person, promote_fn)) is None:
        return []
    release_read_tx(db)
    own_selection = photos.select_photos(db, own_brief, story=story)
    return poster_main_photos(
        db, own_brief, own_selection, person, story,
        limit=limit, max_extra_checks=max_extra_checks, exclude_paths=exclude_paths,
    )


def _second_person(
    db: Any, brief: Any, selection: Any, second: str | None, story: str, promote_fn: Any, *,
    unusable: Sequence[str | None], exclude_paths: set[str],
) -> tuple[str | None, tuple[SourcePhoto, ...]]:
    if not second or any(_same_person(second, name) for name in unusable):
        return None, ()
    limits = {"limit": SECOND_PHOTO_LIMIT, "max_extra_checks": SECOND_EXTRA_CHECKS, "exclude_paths": exclude_paths}
    if _same_person(second, _brief_hero_name(brief)):
        found = poster_main_photos(db, brief, selection, second, story, **limits)
    else:
        found = _other_person_photos(db, brief, second, story, promote_fn, **limits)
    return (second, tuple(found)) if found else (None, ())


def select_poster_people(
    db: Any, brief: Any, selection: Any, decision: RoleDecision, story: str, promote_fn: Any, *,
    promoted_from: str | None = None, job_id: Any = None,
) -> PosterPeople | None:
    """Decide who the poster shows and gather their photos; None when the main person has no verified photo.

    `promoted_from` is the first subject of the story, whom the app already replaced because no photo exists.
    """
    hero = _brief_hero_name(brief)
    if decision.vehicle_only:
        return PosterPeople(main=decision.main or hero, second=None)
    is_hero_main = (
        not decision.main or _same_person(decision.main, hero) or _same_person(decision.main, promoted_from)
    )
    if is_hero_main:
        main, main_photos = hero, poster_main_photos(db, brief, selection, hero, story)
    else:
        main = decision.main
        main_photos = _other_person_photos(
            db, brief, main, story, promote_fn, limit=MAIN_PHOTO_LIMIT, max_extra_checks=MAIN_EXTRA_CHECKS,
        )
    if not main_photos:
        logger.info("local_layout skipped for pro_poster job=%s: no verified photo of main person %r (story hero %r)", job_id, main, hero)
        return None
    second, second_photos = _second_person(
        db, brief, selection, decision.second, story, promote_fn,
        unusable=(main, promoted_from), exclude_paths={p.path for p in main_photos},
    )
    return PosterPeople(main=main, second=second, main_photos=tuple(main_photos), second_photos=second_photos)


def _pro_poster_vehicle_photos(
    db: Any, selection: Any, main_name: str, others: Sequence[str], exclude_paths: set[str], *, vehicle_kind: str = "car", sport: str = "",
) -> list[SourcePhoto]:
    # photos.check_photo checks event_match only (not owner); speaker_design.pick_bike_photos has no vision check.
    cands = [
        VehicleCandidate(SourcePhoto(path=path, subject=main_name, gallery_image_id=getattr(cand, "gallery_image_id", None)),
                         caption=cap.strip() if isinstance(cap, str) else "")
        for chk in getattr(selection, "context", ()) or ()
        if (cand := getattr(chk, "candidate", None)) is not None and isinstance(path := getattr(cand, "path_or_url", None), str) and path.strip()
        and (_text_mentions_person(cap := getattr(cand, "caption", None), main_name, others) or _text_mentions_person(getattr(chk, "shows", None), main_name, others))
    ]
    return vehicle_check.gather_and_verify_vehicles(db, cands, owner=main_name, vehicle_kind=vehicle_kind, sport=sport, exclude_paths=exclude_paths, others=others)


# ── Gallery portraits (IG recreate, Facebook recreate, speaker design) ────────


def _rows_to_source_photos(
    rows: Sequence[Any], subject: str, gallery_by_path: dict[str, Any] | None = None, *, exclude_paths: set[str] | None = None,
) -> list[SourcePhoto]:
    seen, out = set(exclude_paths or ()), []
    for row in rows:
        if not (path := _pick_path(row, "local_path")) or path in seen:
            continue
        seen.add(path)
        gid = row.id if isinstance(getattr(row, "id", None), int) and not isinstance(row.id, bool) else None
        if gallery_by_path is not None:
            gallery_by_path[path] = row
        out.append(SourcePhoto(path=path, subject=subject, gallery_image_id=gid))
    return out


def _verify_speaker_rows(db: Any, name: str, candidates: Sequence[Any]) -> list[Any]:
    """Keep the rows whose photo is confirmed to show `name`; unreadable files are skipped."""
    from app.services import speaker_design

    preloaded = [(cand, raw) for cand in candidates if (raw := _read_bytes_safe(_pick_path(cand, "local_path")))]
    if not preloaded:
        return []
    release_read_tx(db)
    # Threads only get raw bytes, never an ORM row.
    with ThreadPoolExecutor(max_workers=CHECK_WORKERS) as pool:
        answers = list(pool.map(lambda raw: speaker_design.verify_speaker_photo(raw, name), [raw for _, raw in preloaded]))
    return [cand for (cand, _), answer in zip(preloaded, answers) if answer == "yes"]


def _pick_speaker_rows(db: Any, name: str, *, mood: str, limit: int) -> list[Any]:
    from app.services import speaker_design

    try:
        return list(speaker_design.pick_speaker_photos(db, name, mood=mood, limit=limit) or ())
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout: pick_speaker_photos failed for %r: %s", name, exc)
        return []


def _is_used_row(row: Any, used_keys: Collection[str]) -> bool:
    """`used_keys` are visual_sourcing.decision_photo_keys: local path, source URL or gallery id."""
    return any(str(key) in used_keys for key in (getattr(row, "local_path", None), getattr(row, "source_image_url", None), getattr(row, "id", None)) if key)


def _pick_and_verify_speaker(
    db: Any, name: str, *, mood: str, limit: int, exclude_paths: set[str] | None = None, used_keys: Collection[str] = (),
) -> list[Any]:
    excluded = set(exclude_paths or ())
    # Ask for more rows when some may be taken already, so used photos do not eat up the limit.
    picked = _pick_speaker_rows(db, name, mood=mood, limit=limit + len(used_keys))
    fresh = [row for row in picked if not _is_used_row(row, used_keys)][:limit]
    return _verify_speaker_rows(db, name, [row for row in fresh if _pick_path(row, "local_path") not in excluded])


def _speaker_rows(
    db: Any, speaker: str, name: str, mood: str, verified: Sequence[Any], candidates: Sequence[Any], *, limit: int,
) -> list[Any]:
    """Up to `limit` verified rows of `name`; `verified`/`candidates` are what the caller has for `speaker`."""
    if not _same_person(name, speaker):
        return _pick_and_verify_speaker(db, name, mood=mood, limit=limit)
    if len(verified) >= limit:
        return list(verified)[:limit]
    seen = {_pick_path(row, "local_path") for row in verified}
    unverified = []
    for row in (*candidates, *_pick_speaker_rows(db, speaker, mood=mood, limit=limit)):
        if (path := _pick_path(row, "local_path")) and path not in seen:
            seen.add(path)
            unverified.append(row)
    return [*verified, *_verify_speaker_rows(db, speaker, unverified)][:limit]


def add_verified_portraits(
    db: Any, name: str, found: Sequence[SourcePhoto], *, limit: int, exclude_paths: set[str],
    used_keys: Collection[str] = (), total: int = MAIN_PHOTO_LIMIT,
) -> list[SourcePhoto]:
    """Append gallery portraits that pass the identity check for `name` to the photos already found.

    `used_keys` are photos another fanpage already used for the same story; they are never picked.
    """
    known = exclude_paths | {p.path for p in found}
    rows = _pick_and_verify_speaker(db, name, mood="any", limit=limit, exclude_paths=known, used_keys=used_keys)
    return [*found, *_rows_to_source_photos(rows, name, exclude_paths=known)][:total]
