"""Vision verification, text matching, and candidate ordering for motorsport vehicle photos."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any, Callable, Sequence

from celery.exceptions import SoftTimeLimitExceeded

from app.database import release_read_tx
from app.models.gallery import GalleryImage
from app.services import design_images, vision_cache
from app.services.f1_drivers import get_driver
from app.services.ig_content_classifier import is_f1_niche
from app.services.local_layout import roles
from app.services.local_layout.types import SourcePhoto

logger = logging.getLogger(__name__)

_PROMPT_PATH = Path(__file__).resolve().parents[2] / "assets" / "prompts" / "vehicle_check.txt"
_RULES_VERSION = 2  # raise when the prompt or the accept rule changes, so old cached answers are not reused
MIN_VISIBLE_PERCENT = 80  # mechanics crouching around a hidden bike once passed as "the car of the driver"
_CACHE_KIND = "local_layout_vehicle"
_MAX_CAPTION_CHARS = 300
_MAX_VEHICLE_CANDIDATES = 5
_MAX_ACCEPTED_VEHICLES = 2
_VISION_MAX_DIM = 1280

_CAPTION_TAG_RE = re.compile(r"<\s*/?\s*caption\s*>", re.IGNORECASE)
_PLACEHOLDER_RE = re.compile(r"\{vehicle\}|\{owner\}|\{sport\}|\{facts\}|\{caption\}")


@dataclass(frozen=True)
class VehicleCandidate:
    photo: SourcePhoto
    caption: str = ""
    people: tuple[str, ...] = ()
    captured_at: Any = None
    downloaded_at: Any = None
    already_verified: bool = False


def _same_person(a: str | None, b: str | None) -> bool:
    sa, sb = (a or "").strip(), (b or "").strip()
    return roles._same_person(sa, sb) if sa and sb else False


def text_mentions_person(text: str | None, person: str | None, others: Sequence[str] = ()) -> bool:
    """Return True if text names `person` and does NOT also name another person in `others`."""
    if not isinstance(text, str) or not text.strip() or not isinstance(person, str) or not person.strip():
        return False
    norm_text, norm_person = roles._normalize(text), roles._normalize(person)
    person_words = norm_person.split()
    person_surname = person_words[-1] if person_words else ""
    for other in others:
        if not other or _same_person(other, person):
            continue
        norm_other = roles._normalize(other)
        if not norm_other:
            continue
        if re.search(rf"\b{re.escape(norm_other)}\b", norm_text):
            return False
        other_words = norm_other.split()
        if len(other_words) >= 2 and len(other_words[-1]) >= 4 and other_words[-1] != person_surname:
            if re.search(rf"\b{re.escape(other_words[-1])}\b", norm_text):
                return False
    if norm_person and re.search(rf"\b{re.escape(norm_person)}\b", norm_text):
        return True
    return len(person_surname) >= 3 and bool(re.search(rf"\b{re.escape(person_surname)}\b", norm_text))


def _clean_caption_tags(value: str) -> str:
    cleaned = value or ""
    while _CAPTION_TAG_RE.search(cleaned):
        cleaned = _CAPTION_TAG_RE.sub("", cleaned)
    return cleaned


def _build_prompt(owner: str, vehicle_kind: str, sport: str, caption: str, facts: str) -> str:
    parts = {
        "{vehicle}": _clean_caption_tags(vehicle_kind).strip() or "vehicle",
        "{owner}": _clean_caption_tags(owner).strip(),
        "{sport}": _clean_caption_tags(sport).strip() or "motorsport",
        "{facts}": _clean_caption_tags(facts).strip(),
        "{caption}": _clean_caption_tags(caption).strip()[:_MAX_CAPTION_CHARS],
    }
    template = _PROMPT_PATH.read_text(encoding="utf-8")
    return _PLACEHOLDER_RE.sub(lambda match: parts[match.group(0)], template)


def _cache_key(owner: str, vehicle_kind: str, sport: str) -> str:
    payload = {
        "rules": _RULES_VERSION,
        "owner": (owner or "").strip().lower(),
        "vehicle_kind": (vehicle_kind or "").strip().lower(),
        "sport": (sport or "").strip().lower(),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _parse_verdict(raw: str) -> tuple[str, bool]:
    data = roles._parse_json_object(raw)
    belongs_raw = data.get("belongs_to_owner")
    if not isinstance(belongs_raw, str):
        raise ValueError(f"invalid belongs_to_owner: {belongs_raw!r}")
    belongs = belongs_raw.strip().lower()
    if belongs not in ("yes", "no", "unsure"):
        raise ValueError(f"unexpected belongs_to_owner: {belongs_raw!r}")
    usable = data.get("usable")
    if not isinstance(usable, bool):
        raise ValueError(f"invalid usable flag: {usable!r}")
    main_subject, visible = data.get("main_subject"), data.get("visible_percent")
    if not isinstance(main_subject, str) or not isinstance(visible, (int, float)) or isinstance(visible, bool):
        raise ValueError(f"invalid main subject or visible percent: {main_subject!r}, {visible!r}")
    shows_vehicle = main_subject.strip().lower() == "vehicle" and visible >= MIN_VISIBLE_PERCENT
    return belongs, usable and shows_vehicle


def verify_vehicle_photo(
    image: bytes, owner: str, vehicle_kind: str, sport: str, caption: str = "", facts: str = "",
) -> bool:
    """Verify via vision that `image` is a usable race vehicle photo of `owner` alone (fail closed)."""
    if not image or not isinstance(owner, str) or not owner.strip():
        logger.warning("verify_vehicle_photo skipped: missing image or owner=%r", owner)
        return False

    digest, key = vision_cache.image_digest(image), _cache_key(owner, vehicle_kind, sport)
    try:
        cached = vision_cache.get_cached(_CACHE_KIND, digest, key)
        if (
            isinstance(cached, dict)
            and cached.get("belongs_to_owner") in ("yes", "no", "unsure")
            and isinstance(cached.get("usable"), bool)
        ):
            return cached["belongs_to_owner"] == "yes" and cached["usable"] is True
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("verify_vehicle_photo cache lookup failed for owner=%r: %s", owner, exc)

    try:
        content = [
            {"type": "text", "text": _build_prompt(owner, vehicle_kind, sport, caption, facts)},
            {"type": "image_url", "image_url": {"url": design_images._vision_datauri(image, max_dim=_VISION_MAX_DIM)}},
        ]
        raw = design_images._vision_chat(content, max_tokens=900, temperature=0, context=_CACHE_KIND)
        belongs, usable = _parse_verdict(raw)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("verify_vehicle_photo failed for owner=%r: %s", owner, exc)
        return False

    try:
        vision_cache.put_cached(_CACHE_KIND, digest, key, {"belongs_to_owner": belongs, "usable": usable})
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("verify_vehicle_photo cache write failed for owner=%r: %s", owner, exc)

    accepted = belongs == "yes" and usable is True
    if not accepted:
        logger.info("verify_vehicle_photo rejected owner=%r (belongs=%s, usable=%s)", owner, belongs, usable)
    return accepted


def owner_vehicle_facts(db: Any, owner: str, sport: str) -> str:
    """Return known driver number/team facts from F1Driver for F1 stories, else empty string."""
    if db is None or not callable(getattr(db, "query", None)) or not isinstance(owner, str) or not owner.strip():
        return ""
    norm_sport = (sport or "").strip().lower()
    if not (is_f1_niche([norm_sport]) or norm_sport in ("f1", "formula 1", "formula1")):
        return ""
    try:
        driver = get_driver(db, owner)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("owner_vehicle_facts lookup failed for %r: %s", owner, exc)
        return ""
    if driver is None:
        return ""
    number, team = getattr(driver, "number", None), getattr(driver, "team_name", None)
    surname, full_name = getattr(driver, "surname", None), getattr(driver, "full_name", None)
    season = getattr(driver, "season", None)
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(team, str) or not isinstance(surname, str):
        return ""
    ref_name = full_name if isinstance(full_name, str) and full_name.strip() else surname
    if not roles._same_person(owner, ref_name):
        return ""
    season_part = f" ({season})" if isinstance(season, int) and not isinstance(season, bool) else ""
    return f"Formula 1{season_part}: {ref_name}, car #{number}, team {team}".strip()


def _extract_people_names(attrs: Any) -> tuple[str, ...]:
    if not isinstance(attrs, dict) or not isinstance(attrs.get("people"), (list, tuple)):
        return ()
    names = []
    for entry in attrs["people"]:
        name = entry.get("name") if isinstance(entry, dict) else (entry if isinstance(entry, str) else None)
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return tuple(names)


def candidate_from_row(row: Any, subject: str, *, fallback_caption: str = "") -> VehicleCandidate | None:
    """Build a VehicleCandidate from a GalleryImage ORM row or namespace."""
    path = getattr(row, "local_path", None)
    if not isinstance(path, str) or not path.strip():
        return None
    gid = getattr(row, "id", None)
    gid = gid if isinstance(gid, int) and not isinstance(gid, bool) else None
    attrs = getattr(row, "attributes", None)
    attr_cap = attrs.get("caption") if isinstance(attrs, dict) else None
    caption = attr_cap.strip() if isinstance(attr_cap, str) and attr_cap.strip() else fallback_caption.strip()
    return VehicleCandidate(
        photo=SourcePhoto(path=path, subject=subject, gallery_image_id=gid),
        caption=caption,
        people=_extract_people_names(attrs),
        captured_at=getattr(row, "captured_at", None),
        downloaded_at=getattr(row, "downloaded_at", None),
    )


def pick_bike_candidates(
    db: Any, owner: str, seen: set[str], *, limit: int = _MAX_VEHICLE_CANDIDATES, row_by_path: dict[str, Any] | None = None,
) -> list[VehicleCandidate]:
    """Query speaker_design.pick_bike_photos safely and convert unseen rows to VehicleCandidates."""
    if not isinstance(owner, str) or not owner.strip():
        return []
    from app.services import speaker_design

    try:
        try:
            rows = speaker_design.pick_bike_photos(db, owner, limit=limit)
        except TypeError:
            rows = speaker_design.pick_bike_photos(db, owner)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout: pick_bike_photos failed for %r: %s", owner, exc)
        return []
    cands: list[VehicleCandidate] = []
    for row in rows or ():
        vc = candidate_from_row(row, owner)
        if vc is None or vc.photo.path in seen:
            continue
        seen.add(vc.photo.path)
        if row_by_path is not None:
            row_by_path[vc.photo.path] = row
        cands.append(vc)
    return cands


def _fetch_gallery_rows_by_id(db: Any, gids: set[int]) -> dict[int, Any]:
    if db is None or not gids or not callable(getattr(db, "query", None)):
        return {}
    try:
        rows = db.query(GalleryImage).filter(GalleryImage.id.in_(sorted(gids))).all()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug("vehicle candidate gallery lookup failed: %s", exc)
        return {}
    return {
        row.id: row for row in (rows or ())
        if isinstance(getattr(row, "id", None), int) and not isinstance(row.id, bool)
    }


def hydrate_candidates(db: Any, candidates: Sequence[VehicleCandidate]) -> list[VehicleCandidate]:
    """Attach GalleryImage caption/people/dates while still inside the DB session."""
    missing = {
        c.photo.gallery_image_id for c in candidates
        if isinstance(c.photo.gallery_image_id, int) and not c.people and c.captured_at is None and c.downloaded_at is None
    }
    by_id = _fetch_gallery_rows_by_id(db, missing)
    out: list[VehicleCandidate] = []
    for cand in candidates:
        row = by_id.get(cand.photo.gallery_image_id) if cand.photo.gallery_image_id is not None else None
        if row is None:
            out.append(cand)
            continue
        attrs = getattr(row, "attributes", None)
        attr_cap = attrs.get("caption") if isinstance(attrs, dict) else None
        caption = attr_cap.strip() if isinstance(attr_cap, str) and attr_cap.strip() else cand.caption
        out.append(VehicleCandidate(
            photo=cand.photo, caption=caption, people=_extract_people_names(attrs) or cand.people,
            captured_at=getattr(row, "captured_at", None) or cand.captured_at,
            downloaded_at=getattr(row, "downloaded_at", None) or cand.downloaded_at,
            already_verified=cand.already_verified,
        ))
    return out


def _as_naive_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    return datetime.min


def _owner_priority(
    cand: VehicleCandidate, owner: str, others: Sequence[str],
    text_mentions_fn: Callable[[str | None, str | None, Sequence[str]], bool] | None,
) -> int:
    has_owner = any(_same_person(name, owner) for name in cand.people)
    has_other = any(other and not _same_person(other, owner) and _same_person(name, other) for name in cand.people for other in others)
    if has_owner and not has_other:
        return 2
    matcher = text_mentions_fn or text_mentions_person
    if cand.caption and matcher(cand.caption, owner, others):
        return 2
    return 1 if has_owner else 0


def order_candidates(
    candidates: Sequence[VehicleCandidate], owner: str, others: Sequence[str] = (), *,
    text_mentions_fn: Callable[[str | None, str | None, Sequence[str]], bool] | None = None,
) -> list[VehicleCandidate]:
    """Order candidates: captions or attributes['people'] naming the owner first, then newest."""
    return sorted(
        candidates,
        key=lambda c: (_owner_priority(c, owner, others, text_mentions_fn), _as_naive_utc(c.captured_at or c.downloaded_at)),
        reverse=True,
    )


def select_verified_vehicles(
    db: Any, candidates: Sequence[VehicleCandidate], *, owner: str, vehicle_kind: str, sport: str,
    others: Sequence[str] = (), text_mentions_fn: Callable[[str | None, str | None, Sequence[str]], bool] | None = None,
) -> list[SourcePhoto]:
    """Hydrate, order, and vision-verify up to 5 vehicle candidates, stopping after 2 accepted."""
    if not candidates or not isinstance(owner, str) or not owner.strip():
        return []
    hydrated = hydrate_candidates(db, candidates)
    ordered = order_candidates(hydrated, owner, others, text_mentions_fn=text_mentions_fn)
    facts = owner_vehicle_facts(db, owner, sport)
    release_read_tx(db)

    accepted: list[SourcePhoto] = []
    checked = 0
    for cand in ordered:
        if len(accepted) >= _MAX_ACCEPTED_VEHICLES or checked >= _MAX_VEHICLE_CANDIDATES:
            break
        if cand.already_verified:
            # Skip only when an owner-specific vehicle check already passed in this job.
            accepted.append(cand.photo)
            continue
        try:
            image_bytes = Path(cand.photo.path).read_bytes()
        except OSError:
            continue
        if not image_bytes:
            continue
        checked += 1
        if verify_vehicle_photo(image_bytes, owner, vehicle_kind, sport, cand.caption, facts):
            accepted.append(cand.photo)
    return accepted


def gather_and_verify_vehicles(
    db: Any, extra: Sequence[VehicleCandidate], *, owner: str, vehicle_kind: str, sport: str,
    exclude_paths: set[str], others: Sequence[str] = (), gallery_by_path: dict[str, Any] | None = None,
) -> list[SourcePhoto]:
    """Combine caller candidates with gallery bike/car rows, then verify via verify_vehicle_photo."""
    seen = set(exclude_paths)
    cands = [c for c in extra if c.photo.path not in seen and not seen.add(c.photo.path)]
    row_by_path: dict[str, Any] = {}
    cands.extend(pick_bike_candidates(db, owner, seen, row_by_path=row_by_path))
    verified = select_verified_vehicles(
        db, cands, owner=owner, vehicle_kind=vehicle_kind, sport=sport,
        others=others, text_mentions_fn=text_mentions_person,
    )
    if gallery_by_path is not None:
        for photo in verified:
            if photo.path in row_by_path:
                gallery_by_path[photo.path] = row_by_path[photo.path]
    return verified
