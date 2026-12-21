"""Caller-specific photo gathering and role-resolution adapters for local_layout."""
from __future__ import annotations

from dataclasses import replace
import logging
import re
from typing import Any, Collection, Sequence

from celery.exceptions import SoftTimeLimitExceeded

from app.database import release_read_tx
from app.services import design_images, photo_usage
from app.services.local_layout import roles, service, vehicle_check
from app.services.local_layout.formats import ImageFormat
from app.services.local_layout.photo_sources import (
    MAIN_PHOTO_LIMIT, SECOND_PHOTO_LIMIT, _pick_path, _pro_poster_vehicle_photos, _read_bytes_safe,
    _rows_to_source_photos, _same_person, _speaker_rows, _text_mentions_person, add_verified_portraits, select_poster_people,
)
from app.services.local_layout.roles import RoleDecision, TextRoles
from app.services.local_layout.types import SOURCE_CIRCLE_LABEL, LocalEdit, SourcePhoto
from app.services.local_layout.vehicle_check import VehicleCandidate

logger = logging.getLogger(__name__)
IG_MAIN_EXTRA_PHOTOS = 4
IG_SECOND_EXTRA_PHOTOS = 3
IG_MIN_SECOND_PHOTOS = 2


def _fp_niches(fp: Any) -> list[str]:
    return [
        s.strip()
        for attr in ("radar_niches", "mode2_gallery_niches")
        for s in (getattr(fp, attr, None) if isinstance(getattr(fp, attr, None), (list, tuple)) else ())
        if isinstance(s, str) and s.strip()
    ]


def fanpage_niches(db: Any, fanpage: Any) -> list[str]:
    """Return radar + gallery niches for a fanpage, inheriting from its brand when a lane has none."""
    if fanpage is None:
        return []
    own = _fp_niches(fanpage)
    if own:
        return own
    fp_id = getattr(fanpage, "id", None)
    if db is None or not isinstance(fp_id, int) or isinstance(fp_id, bool):
        return []
    if not callable(getattr(db, "query", None)) or not callable(getattr(db, "scalar", None)):
        return []
    try:
        from app.models.target_fanpages import TargetFanpage
        from app.services.fb_share.lanes import lane_brand_id

        brand_id = lane_brand_id(db, fp_id)
        if not isinstance(brand_id, int) or isinstance(brand_id, bool):
            return []
        brand = db.get(TargetFanpage, brand_id) if callable(getattr(db, "get", None)) else db.query(TargetFanpage).filter_by(id=brand_id).first()
        return _fp_niches(brand) if brand is not None else []
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.debug("local_layout: parent brand niche lookup failed for fanpage=%s: %s", fp_id, exc)
        return []


def ig_sport_for_fanpage(db: Any, fanpage: Any, sport: str = "") -> str:
    """Resolve IG sport, falling back to fanpage or lane parent brand niches when blank/general."""
    clean = sport.strip() if isinstance(sport, str) else ""
    if clean and clean.lower() != "general":
        return clean
    niches = fanpage_niches(db, fanpage)
    if not niches:
        return clean
    from app.services.ig_content_classifier import is_f1_niche

    if is_f1_niche(niches):
        return "Formula 1"
    lower = niches[0].lower()
    return "MotoGP" if "motogp" in lower else ("UFC" if "ufc" in lower else niches[0])


def _poster_text_roles(brief: Any, headline: str | None, story_text: str | None) -> TextRoles:
    def _first(role: str) -> str | None:
        return next((s.name for s in brief.subjects if s.role == role), None)

    return TextRoles(
        main=_first("hero"), second=_first("secondary"),
        people=tuple(s.name for s in brief.subjects if getattr(s, "name", None)),
        text=" — ".join(p.strip() for p in (headline, story_text) if isinstance(p, str) and p.strip()),
    )


def prepare_pro_poster_edit(
    db: Any, fanpage: Any, job: Any, brief: Any, selection: Any, *,
    headline: str | None, story_text: str | None, story_photo_path: str | None, story: str, promote_fn: Any,
    promoted_from: str | None = None,
) -> tuple[LocalEdit, RoleDecision, ImageFormat] | None:
    """Build a LocalEdit for News Pro poster, returning None on any fallback."""
    try:
        sport = getattr(getattr(brief, "event", None), "series", "") or ""
        if (fmt := service.local_layout_format(db, fanpage, sport)) is None:
            return None
        text_roles = _poster_text_roles(brief, headline, story_text)
        job_id, story_bytes = getattr(job, "id", None), _read_bytes_safe(story_photo_path)
        release_read_tx(db)
        seen = roles.resolve_roles(mode="news", text=text_roles, source_image=story_bytes, sport=sport)
        if not seen.confident:
            logger.info("local_layout skipped for pro_poster job=%s (%s)", job_id, seen.reason)
            return None
        people = select_poster_people(db, brief, selection, seen, story, promote_fn, promoted_from=promoted_from, job_id=job_id)
        if people is None:
            return None
        # From here on the decision names only people whose photos are really used.
        decision = replace(seen, main=people.main or None, second=people.second)
        main_paths = {p.path for p in people.main_photos}
        others = tuple(p for p in (seen.main, seen.second, *text_roles.people) if p and not _same_person(p, people.main))
        vk = service.resolve_vehicle_kind(decision, sport)
        edit = service.make_local_edit(
            db, fmt, decision, main_photos=people.main_photos, second_photos=people.second_photos, job_id=job_id, sport=sport,
            budget_s=service.DEFAULT_BUDGET_S,
            vehicle_loader=lambda: _pro_poster_vehicle_photos(db, selection, people.main, others, main_paths, vehicle_kind=vk, sport=sport),
        )
        return (edit, decision, fmt) if edit is not None else None
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout pro_poster adapter failed for job=%s: %s", getattr(job, "id", None), exc)
        return None


def _ig_nonface_verified(db: Any, path: str, person: str, sport: str) -> bool:
    img_bytes = _read_bytes_safe(path)
    if not img_bytes or not person.strip():
        return False
    release_read_tx(db)
    try:
        return design_images._is_confident_subject_match(design_images.vision_verify_subject(img_bytes, person, sport))
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout: ig identity check failed for %r: %s", person, exc)
        return False


def _inset_shows_person(inst: Any, analysis: Any, second_name: str, main_name: str | None) -> bool:
    if _text_mentions_person(getattr(inst, "context_desc", None), second_name, (main_name,) if main_name else ()):
        return True
    return (getattr(analysis, "secondary_kind", None) == "person" and _same_person(getattr(analysis, "secondary", None), second_name)
            and getattr(getattr(inst, "pick", None), "label", None) == "face")


def _ig_second_photos(plan: Any, analysis: Any, decision: RoleDecision, exclude_paths: set[str], *, db: Any = None, sport: str = "") -> list[SourcePhoto]:
    if decision.vehicle_only or not decision.second or not _is_person_name(decision.second):
        return []
    out, seen = [], set(exclude_paths)
    for inst in getattr(plan, "insets", ()) or ():
        pick = getattr(inst, "pick", None) if getattr(inst, "mode", None) == "real" else None
        path = getattr(pick, "path", None)
        if not isinstance(path, str) or not path.strip() or path in seen:
            continue
        if getattr(pick, "source", None) in ("gallery", "jina") and _inset_shows_person(inst, analysis, decision.second, decision.main):
            if getattr(pick, "source", None) == "gallery" and getattr(pick, "label", None) != "face" and not _ig_nonface_verified(db, path, decision.second, sport):
                continue
            seen.add(path)
            out.append(SourcePhoto(path=path, subject=decision.second, gallery_image_id=getattr(pick, "gallery_id", None)))
    return out


def _ig_vehicle_photos(
    db: Any, plan: Any, decision: RoleDecision, main_name: str, others: Sequence[str], exclude_paths: set[str], *, vehicle_kind: str = "car", sport: str = "",
) -> list[SourcePhoto]:
    # visual_sourcing.plan_photos skips vision_verify_subject when label != "face",
    # and speaker_design.pick_bike_photos has no vision check — verify every candidate.
    cands: list[VehicleCandidate] = []
    hero_pick = getattr(plan, "hero", None)
    if decision.vehicle_only and isinstance(hp := getattr(hero_pick, "path", None), str) and hp.strip() and getattr(hero_pick, "source", None) in ("gallery", "jina") and getattr(hero_pick, "label", None) == "action":
        cands.append(VehicleCandidate(SourcePhoto(path=hp, subject=main_name, gallery_image_id=getattr(hero_pick, "gallery_id", None))))
    for inst in getattr(plan, "insets", ()) or ():
        pick = getattr(inst, "pick", None) if getattr(inst, "mode", None) == "real" else None
        path = getattr(pick, "path", None)
        if isinstance(path, str) and path.strip() and getattr(pick, "source", None) in ("gallery", "jina") and getattr(pick, "label", None) == "action" and _text_mentions_person(desc := getattr(inst, "context_desc", None), main_name, others):
            cands.append(VehicleCandidate(SourcePhoto(path=path, subject=main_name, gallery_image_id=getattr(pick, "gallery_id", None)), caption=desc.strip() if isinstance(desc, str) else ""))
    return vehicle_check.gather_and_verify_vehicles(db, cands, owner=main_name, vehicle_kind=vehicle_kind, sport=sport, exclude_paths=exclude_paths, others=others)


def _ig_main_photos(plan: Any, decision: RoleDecision, main_name: str, *, db: Any = None, sport: str = "") -> list[SourcePhoto]:
    hero_pick = getattr(plan, "hero", None)
    if decision.vehicle_only or not (hero_path := _pick_path(hero_pick)) or getattr(hero_pick, "source", None) not in ("gallery", "jina"):
        return []
    if getattr(hero_pick, "source", None) == "gallery" and getattr(hero_pick, "label", None) != "face" and not _ig_nonface_verified(db, hero_path, main_name, sport):
        return []
    return [SourcePhoto(path=hero_path, subject=main_name, gallery_image_id=getattr(hero_pick, "gallery_id", None))]


def _ig_people_photos(
    db: Any, plan: Any, analysis: Any, decision: RoleDecision, main_name: str, sport: str, used_keys: Collection[str] = (),
) -> tuple[list[SourcePhoto], list[SourcePhoto]]:
    """Photos of the main and second person: the plan's own picks first, then verified gallery portraits."""
    if decision.vehicle_only:
        return [], []
    # Plan photos that were not accepted stay out: the portrait search must not bring a refused photo back.
    plan_paths = {
        path for pick in (getattr(plan, "hero", None), *(getattr(inst, "pick", None) for inst in getattr(plan, "insets", ()) or ()))
        if (path := _pick_path(pick))
    }
    main = _ig_main_photos(plan, decision, main_name, db=db, sport=sport)
    if decision.main:
        main = add_verified_portraits(db, main_name, main, limit=IG_MAIN_EXTRA_PHOTOS, exclude_paths=plan_paths, used_keys=used_keys)
    if not main:
        return [], []
    main_paths = {p.path for p in main}
    second = _ig_second_photos(plan, analysis, decision, main_paths, db=db, sport=sport)
    if decision.second and _is_person_name(decision.second) and len(second) < IG_MIN_SECOND_PHOTOS:
        second = add_verified_portraits(
            db, decision.second, second, limit=IG_SECOND_EXTRA_PHOTOS, exclude_paths=plan_paths | main_paths, used_keys=used_keys,
        )
    return photo_usage.approved_photos_first(db, main), photo_usage.approved_photos_first(db, second)


def _is_person_name(name: str | None) -> bool:
    return bool(isinstance(name, str) and name.strip() and name.strip() != SOURCE_CIRCLE_LABEL)


def _other_people(second: str | None, people: Sequence[str], main_name: str) -> tuple[str, ...]:
    return tuple(p for p in (second, *people) if _is_person_name(p) and not _same_person(p, main_name))


def _cut_source_circle(
    src_bytes: bytes, person: str | None, *, beside_main: bool = False, main: str | None = None,
) -> str | None:
    from pathlib import Path

    from app.config import get_settings
    from app.services.source_inset import crop_source_inset

    out_dir = Path(get_settings().storage_base_path) / "source_insets"
    path = crop_source_inset(src_bytes, person, out_dir)
    if path is None and beside_main and person:
        from app.services.source_person import crop_source_companion

        path = crop_source_companion(src_bytes, person, out_dir, others=(main,) if main else ())
    return path


def with_source_inset(
    second_photos: list[SourcePhoto], decision: RoleDecision, src_bytes: bytes | None, *, beside_main: bool = False,
) -> list[SourcePhoto]:
    """No gallery photo of the circle person: the source's own circle photo of him (owner 2026-12-18).

    `beside_main` also allows a portrait cut from a source photo that shows him next to the main person.
    """
    if second_photos or decision.vehicle_only or not decision.second or not _is_person_name(decision.second) or not src_bytes:
        return second_photos
    path = _cut_source_circle(src_bytes, decision.second, beside_main=beside_main, main=decision.main)
    if path is None:
        return second_photos
    logger.info("local_layout: circle photo of %r taken from the source picture", decision.second)
    return [SourcePhoto(path, subject=decision.second)]


def _seen_as(seen: roles.SeenImage, role: str, person: str) -> bool:
    return any(p.role == role and p.name.strip() and _same_person(p.name, person) for p in seen.people)


def _source_circle_repeats(seen: roles.SeenImage, main: str) -> bool:
    """The source shows `main` in its main photo and again in its circle."""
    return seen.confidence >= roles.CONF_MIN and _seen_as(seen, "main", main) and _seen_as(seen, "inset", main)


def _circle_subject(seen: roles.SeenImage, decision: RoleDecision, text: TextRoles) -> str:
    """Subject shown in the source circle: second, main, largest supported inset, or generic label."""
    if decision.second and _is_person_name(decision.second) and _seen_as(seen, "inset", decision.second):
        return decision.second
    if decision.main and _seen_as(seen, "inset", decision.main):
        return decision.main
    insets = [p for p in seen.people if p.role == "inset"]
    if insets:
        person = max(insets, key=lambda p: p.area)
        if person.name.strip() and roles._is_supported(person, text):
            return person.name.strip()
    return SOURCE_CIRCLE_LABEL


def with_source_circle_first(
    second_photos: list[SourcePhoto], decision: RoleDecision, src_bytes: bytes | None, text: TextRoles, sport: str,
) -> tuple[list[SourcePhoto], RoleDecision]:
    """Recreate: the circle of the source goes first, gallery photos stay behind it as the fallback.

    Owner 2026-12-19 (job 28289): "Verstappen couldn't hold back tears" had him crying in the circle and the
    card lost it. The circle shows the moment of the story, so it is kept even when it repeats the main person;
    only the source's own circle photo may do that, never a second gallery photo of him.
    Owner 2026-12-21 (job 28367): whenever the source post has its own circle, use that circle whatever it shows
    (object, unknown face, group or the main person), dropping gallery photos of any different person.
    """
    if decision.vehicle_only or not decision.main or not src_bytes:
        return second_photos, decision
    try:
        seen = roles.read_source_image(src_bytes, text, sport)  # cached by resolve_roles
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout: source circle not read: %s", exc)
        return second_photos, decision
    if seen.confidence < roles.CONF_MIN:
        return second_photos, decision
    if seen.style != "inset" and not any(p.role == "inset" for p in seen.people):
        return second_photos, decision
    path = _cut_source_circle(src_bytes, None)
    if path is None:
        return second_photos, decision
    subject = _circle_subject(seen, decision, text)
    kept = list(second_photos) if (_is_person_name(decision.second) and subject == decision.second) else []
    logger.info("local_layout: source circle used with subject %r", subject)
    return [SourcePhoto(path, subject=subject), *kept], replace(decision, second=subject)


def with_source_main(
    main_photos: list[SourcePhoto], decision: RoleDecision, src_bytes: bytes | None, text: TextRoles, sport: str,
) -> list[SourcePhoto]:
    """No gallery photo of the main person: the source's own photo, when it shows that one person (owner 2026-12-18)."""
    if main_photos or decision.vehicle_only or not decision.main or not src_bytes:
        return main_photos
    seen = roles.read_source_image(src_bytes, text, sport)  # cached by resolve_roles
    if len([p for p in seen.people if p.role != "background"]) != 1 or seen.confidence < roles.PAIR_CONF_MIN:
        logger.info("local_layout: no gallery photo of %r and the source does not show one clear person", decision.main)
        return main_photos
    from pathlib import Path

    from app.config import get_settings
    from app.services.source_person import crop_source_person

    others = [p for p in (text.main, text.second, *text.people) if p and not _same_person(p, decision.main)]
    path = crop_source_person(src_bytes, decision.main, Path(get_settings().storage_base_path) / "source_insets", others=tuple(dict.fromkeys(others)))
    if path is None:
        return main_photos
    logger.info("local_layout: main photo of %r taken from the source picture", decision.main)
    return [SourcePhoto(path, subject=decision.main)]


def _names_several(subject: str, person: str) -> bool:
    """True when `subject` joins several names and one of them is `person`."""
    parts = [part for part in re.split(r"\s+(?:and|und|y|e|et|vs\.?)\s+|\s*[&,/+]\s*", subject) if part.strip()]
    return len(parts) > 1 and any(_same_person(part, person) for part in parts)


def _settle_ig_main(db: Any, analysis: Any, decision: RoleDecision, plan_hero: str, *, has_plan_photo: bool) -> RoleDecision:
    """Name a real person when the decision names a topic, or somebody the gallery has no photo of.

    - Vehicle-only post with a topic as subject ("2026 crash damage"): the speaker or second person of the post owns
      the vehicle, else the only person named. The vehicle check still has to confirm it.
    - The first person has no verified photo and the second one is the plan hero: the plan hero becomes main.
    """
    if decision.vehicle_only:
        named: list[str] = []
        second = getattr(analysis, "secondary", "") if getattr(analysis, "secondary_kind", "none") == "person" else ""
        for name in (getattr(analysis, "speaker", ""), second, *(getattr(analysis, "people", ()) or ())):
            if isinstance(name, str) and name.strip() and not any(_same_person(name, seen) for seen in named):
                named.append(name.strip())
        is_topic = not any(_same_person(decision.main, name) for name in named)
        explicit = next((name.strip() for name in (getattr(analysis, "speaker", ""), second) if isinstance(name, str) and name.strip()), None)
        owner = explicit or (named[0] if len(named) == 1 else None)
        return replace(decision, main=owner) if is_topic and owner else decision
    if not has_plan_photo or not decision.main or _same_person(decision.main, plan_hero) or not _same_person(decision.second, plan_hero):
        return decision
    if add_verified_portraits(db, decision.main, (), limit=IG_MAIN_EXTRA_PHOTOS, exclude_paths=set()):
        return decision
    return replace(decision, main=plan_hero, second=None)


def _single_when_unsure(decision: RoleDecision, person: str, people: Sequence[str]) -> RoleDecision:
    """The source picture was not clear: a card of the story's main person alone, in this format.

    The card used to fall back to the old AI layout of the same person, with a small figure and no face size rule
    (owner 2026-12-19). Not for a post about a vehicle or a topic. The photos still pass the identity checks.
    """
    if decision.confident or decision.vehicle_only or not person or not any(_same_person(person, p) for p in people):
        return decision
    logger.info("local_layout: source picture unclear (%s), single card of %r", decision.reason, person)
    return RoleDecision(True, person, None, False, "none", f"main person from the text ({decision.reason})")


def _ig_text_roles(analysis: Any, post: Any) -> TextRoles:
    main_subj = (getattr(analysis, "main_subject", "") or getattr(analysis, "speaker", "") or "").strip() or None
    sec_subj = (getattr(analysis, "secondary", "").strip() or None) if getattr(analysis, "secondary_kind", "none") == "person" else None
    people = tuple(p.strip() for p in (getattr(analysis, "people", ()) or ()) if isinstance(p, str) and p.strip())
    text = "\n".join(p.strip() for p in (getattr(analysis, "text", ""), getattr(post, "original_caption", "") or "") if isinstance(p, str) and p.strip())
    raw_speaker = getattr(analysis, "speaker", None)
    speaker = raw_speaker.strip() if getattr(analysis, "type", None) == "quote" and isinstance(raw_speaker, str) else ""
    return TextRoles(main=main_subj, second=sec_subj, people=people, text=text, speaker=speaker)


def _merge_plan_speaker_photo(
    db: Any, orig_plan: Any, decision: RoleDecision, second_photos: list[SourcePhoto], main_paths: set[str], sport: str,
) -> list[SourcePhoto]:
    if not decision.second or not _is_person_name(decision.second):
        return second_photos
    from_plan = [p for p in _ig_main_photos(orig_plan, decision, decision.second, db=db, sport=sport) if p.path not in main_paths]
    if not from_plan:
        return second_photos
    plan_paths = {p.path for p in from_plan}
    return photo_usage.approved_photos_first(db, [*from_plan, *(p for p in second_photos if p.path not in plan_paths)])


def _ig_quote_pair_photos(
    db: Any, analysis: Any, decision: RoleDecision, orig_plan: Any, orig_has_plan_photo: bool, plan: Any,
    plan_hero: str, people: Sequence[str], src_bytes: bytes, text_roles: TextRoles, sport: str, used_keys: Collection[str],
) -> tuple[RoleDecision, list[SourcePhoto], list[SourcePhoto], Any] | None:
    def _fallback() -> tuple[RoleDecision, list[SourcePhoto], list[SourcePhoto], Any] | None:
        rejected = roles._rejected(decision.vehicle_kind, "seen main not supported by text")
        fb_dec = _single_when_unsure(rejected, plan_hero, people) if orig_has_plan_photo else rejected
        if not fb_dec.confident:
            return None
        m, s = _ig_people_photos(db, orig_plan, analysis, fb_dec, fb_dec.main or plan_hero, sport, used_keys)
        s, fb_dec = with_source_circle_first(s, fb_dec, src_bytes, text_roles, sport)
        return fb_dec, m, with_source_inset(s, fb_dec, src_bytes), orig_plan

    if not decision.main or _same_person(decision.main, plan_hero):
        return _fallback()
    work_plan = replace(plan, hero=None)
    main_photos, second_photos = _ig_people_photos(db, work_plan, analysis, decision, decision.main, sport, used_keys)
    if main_photos:
        if orig_has_plan_photo and _same_person(plan_hero, decision.second):
            second_photos = _merge_plan_speaker_photo(db, orig_plan, decision, second_photos, {p.path for p in main_photos}, sport)
        second_photos, decision = with_source_circle_first(second_photos, decision, src_bytes, text_roles, sport)
        second_photos = with_source_inset(second_photos, decision, src_bytes)
    if not main_photos or not second_photos:
        return _fallback()
    return decision, main_photos, second_photos, work_plan


def _ig_photos_for_card(
    db: Any, analysis: Any, decision: RoleDecision, orig_plan: Any, orig_has_plan_photo: bool, plan: Any,
    has_plan_photo: bool, plan_hero: str, people: Sequence[str], src_bytes: bytes, text_roles: TextRoles,
    sport: str, used_keys: Collection[str], job_id: Any,
) -> tuple[RoleDecision, list[SourcePhoto], list[SourcePhoto], Any] | None:
    if decision.reason == roles.QUOTE_PAIR_REASON:
        return _ig_quote_pair_photos(
            db, analysis, decision, orig_plan, orig_has_plan_photo, plan, plan_hero, people,
            src_bytes, text_roles, sport, used_keys,
        )
    if has_plan_photo and not decision.vehicle_only and decision.main and plan_hero and not _same_person(decision.main, plan_hero):
        logger.info("local_layout skipped for ig job=%s: decision main %r != plan hero %r", job_id, decision.main, plan_hero)
        return None
    main_photos, second_photos = _ig_people_photos(db, plan, analysis, decision, decision.main or plan_hero, sport, used_keys)
    second_photos, decision = with_source_circle_first(second_photos, decision, src_bytes, text_roles, sport)
    return decision, main_photos, with_source_inset(second_photos, decision, src_bytes), plan


def source_repeats_main(db: Any, fanpage: Any, analysis: Any, post: Any, source_image_bytes: bytes, sport: str) -> bool:
    """True when the source picture itself shows the main person again in its circle.

    Only then may a card repeat the main person in the inset (owner 2026-12-18). Uses the same cached
    vision answer as the local layout; any doubt or error means no.
    """
    try:
        text_roles = _ig_text_roles(analysis, post)
        main = (text_roles.main or "").strip()
        if not main:
            return False
        seen = roles.read_source_image(source_image_bytes, text_roles, ig_sport_for_fanpage(db, fanpage, sport))
        return _source_circle_repeats(seen, main)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("source_repeats_main failed: %s", exc)
        return False


def prepare_ig_redesign_edit(
    db: Any, fanpage: Any, job: Any, post: Any, analysis: Any, plan: Any, layout: str, source_image_bytes: bytes, sport: str,
    used_photo_keys: Collection[str] = (),
) -> tuple[LocalEdit, RoleDecision, ImageFormat] | None:
    """Build a LocalEdit for IG recreate redesign_card, returning None on any fallback.

    A plan without any hero photo is allowed: the main person then only gets verified gallery portraits.
    """
    try:
        # Rumour and transfer stories too: their AI "what-if" circle repeated the main person in a drawn kit
        # (jobs 28156, 28162, 28173-28175); the owner wants real photos (2026-12-18).
        if layout not in ("inset", "inset2", "solo", "action"):
            return None
        eff_sport = ig_sport_for_fanpage(db, fanpage, sport)
        if (fmt := service.local_layout_format(db, fanpage, eff_sport)) is None:
            return None
        text_roles = _ig_text_roles(analysis, post)
        people = text_roles.people
        plan_hero, job_id = (getattr(analysis, "speaker", "") or getattr(analysis, "main_subject", "") or "").strip(), getattr(job, "id", None)
        release_read_tx(db)
        decision = roles.resolve_roles(mode="ig_recreate", text=text_roles, source_image=source_image_bytes, sport=eff_sport)
        orig_plan = plan
        orig_has_plan_photo = _pick_path(getattr(plan, "hero", None)) is not None
        has_plan_photo = orig_has_plan_photo
        if has_plan_photo:  # without one there was no card before either: that stays so
            decision = _single_when_unsure(decision, plan_hero, people)
        if not decision.confident:
            logger.info("local_layout skipped for ig job=%s (%s)", job_id, decision.reason)
            return None
        is_topic_hero = bool(people) and not any(_same_person(plan_hero, p) for p in people)
        if has_plan_photo and decision.main and not _same_person(decision.main, plan_hero) and (is_topic_hero or _names_several(plan_hero, decision.main)):
            # "Lance Stroll and Yael" or "McLaren": the plan photo was not checked for the main person alone, so only portraits count.
            plan, has_plan_photo = replace(plan, hero=None), False
        decision = _settle_ig_main(db, analysis, decision, plan_hero, has_plan_photo=has_plan_photo)
        if (gathered := _ig_photos_for_card(
            db, analysis, decision, orig_plan, orig_has_plan_photo, plan, has_plan_photo, plan_hero,
            people, source_image_bytes, text_roles, eff_sport, used_photo_keys, job_id,
        )) is None:
            return None
        decision, main_photos, second_photos, plan = gathered
        main_name = decision.main or plan_hero
        main_paths = {p.path for p in main_photos}
        others = _other_people(decision.second, people, main_name)
        vk = service.resolve_vehicle_kind(decision, eff_sport)
        edit = service.make_local_edit(
            db, fmt, decision, main_photos=main_photos, second_photos=second_photos, job_id=job_id, sport=eff_sport,
            budget_s=service.IG_REDESIGN_BUDGET_S,
            vehicle_loader=lambda: _ig_vehicle_photos(db, plan, decision, main_name, others, main_paths, vehicle_kind=vk, sport=eff_sport),
        )
        return (edit, decision, fmt) if edit is not None else None
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout ig adapter failed for job=%s: %s", getattr(job, "id", None), exc)
        return None


def _gather_speaker_photos(
    db: Any, job_id: Any, speaker: str, decision: RoleDecision, mood: str, verified: Sequence[Any], candidates: Sequence[Any],
    *, include_vehicles: bool = True, others: Sequence[str] = (), vehicle_kind: str = "car", sport: str = "",
    allow_missing_main: bool = False,
) -> tuple[list[SourcePhoto], list[SourcePhoto], list[SourcePhoto], dict[str, Any]] | None:
    gallery_by_path: dict[str, Any] = {}
    main_name = decision.main or speaker
    main_photos: list[SourcePhoto] = []
    if not decision.vehicle_only:
        main_rows = _speaker_rows(db, speaker, main_name, mood, verified, candidates, limit=MAIN_PHOTO_LIMIT)
        if not main_rows and not allow_missing_main and not _same_person(main_name, speaker):
            logger.info("local_layout skipped for speaker job=%s: swapped main %r has no verified photo", job_id, main_name)
            return None
        main_photos = _rows_to_source_photos(main_rows, main_name, gallery_by_path)
    main_paths, second_photos = {p.path for p in main_photos}, []
    if not decision.vehicle_only and decision.second and _is_person_name(decision.second):
        sec_rows = _speaker_rows(db, speaker, decision.second, mood, verified, candidates, limit=SECOND_PHOTO_LIMIT)
        second_photos = _rows_to_source_photos(sec_rows, decision.second, gallery_by_path, exclude_paths=main_paths)
    # speaker_design.pick_bike_photos trusts the gallery keyword and runs no vision check.
    vehicle_photos = vehicle_check.gather_and_verify_vehicles(
        db, (), owner=main_name, vehicle_kind=vehicle_kind, sport=sport, exclude_paths=main_paths, others=others, gallery_by_path=gallery_by_path,
    ) if include_vehicles else []
    return main_photos, second_photos, vehicle_photos, gallery_by_path


def _gather_with_source(
    db: Any, job_id: Any, speaker: str, decision: RoleDecision, mood: str, verified: Sequence[Any], candidates: Sequence[Any],
    *, is_facebook: bool, src_bytes: bytes | None, text_roles: TextRoles, sport: str,
) -> tuple[list[SourcePhoto], list[SourcePhoto], dict[str, Any], RoleDecision] | None:
    if (gathered := _gather_speaker_photos(
        db, job_id, speaker, decision, mood, verified, candidates, include_vehicles=False, allow_missing_main=is_facebook,
    )) is None:
        return None
    main_photos, second_photos, _, gallery_by_path = gathered
    if is_facebook:  # never for News: a publisher's photo is not ours to reuse
        main_photos = with_source_main(main_photos, decision, src_bytes, text_roles, sport)
        second_photos, decision = with_source_circle_first(second_photos, decision, src_bytes, text_roles, sport)
    second_photos = with_source_inset(second_photos, decision, src_bytes, beside_main=is_facebook)
    return main_photos, second_photos, gallery_by_path, decision


def _speaker_photos_for_card(
    db: Any, job_id: Any, speaker: str, decision: RoleDecision, people: Sequence[str], mood: str,
    verified: Sequence[Any], candidates: Sequence[Any], *, is_facebook: bool, src_bytes: bytes | None, text_roles: TextRoles, sport: str,
) -> tuple[list[SourcePhoto], list[SourcePhoto], dict[str, Any], RoleDecision] | None:
    orig_decision = decision
    gathered = _gather_with_source(
        db, job_id, speaker, decision, mood, verified, candidates,
        is_facebook=is_facebook, src_bytes=src_bytes, text_roles=text_roles, sport=sport,
    )
    if gathered is None or orig_decision.reason != roles.QUOTE_PAIR_REASON:
        return gathered
    main_photos, second_photos, gallery_by_path, decision = gathered
    if not second_photos:
        if is_facebook and verified:
            fallback = _single_when_unsure(roles._rejected(orig_decision.vehicle_kind, "seen main not supported by text"), speaker, people)
            if fallback.confident:
                return _gather_with_source(
                    db, job_id, speaker, fallback, mood, verified, candidates,
                    is_facebook=is_facebook, src_bytes=src_bytes, text_roles=text_roles, sport=sport,
                )
        return None
    if not main_photos:
        swapped = replace(orig_decision, main=orig_decision.second, second=orig_decision.main)
        again = _gather_with_source(
            db, job_id, speaker, swapped, mood, verified, candidates,
            is_facebook=is_facebook, src_bytes=src_bytes, text_roles=text_roles, sport=sport,
        )
        if again is None:
            return None
        main_photos, second_photos, gallery_by_path, decision = again
        if not second_photos:
            decision = replace(decision, second=None)
    return main_photos, second_photos, gallery_by_path, decision


def prepare_speaker_edit(
    db: Any, fanpage: Any, job: Any, *, speaker: str, subjects: Sequence[str], article_text: str, sport: str,
    mood: str, content_kind: str, source_image_path: str | None, source_text: str, verified_speakers: Sequence[Any], candidate_speakers: Sequence[Any],
) -> tuple[LocalEdit, RoleDecision, ImageFormat, dict[str, Any]] | None:
    """Build a LocalEdit for speaker_design (Facebook recreate / News without Pro poster)."""
    try:
        if (fmt := service.local_layout_format(db, fanpage, sport)) is None:
            return None
        second = subjects[0] if subjects else None
        people = tuple(dict.fromkeys(p.strip() for p in (speaker, *subjects) if isinstance(p, str) and p.strip()))
        text = "\n".join(p.strip() for p in (source_text, article_text) if isinstance(p, str) and p.strip())
        # Read the job before releasing the transaction: a later read would hold a new one open during the vision calls.
        raw_sub = getattr(job, "design_subtitle", None)
        job_id, src_bytes = getattr(job, "id", None), _read_bytes_safe(source_image_path)
        release_read_tx(db)
        is_facebook = content_kind == "facebook"
        quote_speaker = (
            speaker if (is_facebook and isinstance(speaker, str) and isinstance(raw_sub, str) and _same_person(raw_sub, speaker)) else ""
        )
        text_roles = TextRoles(main=speaker, second=second, people=people, text=text, speaker=quote_speaker)
        decision = roles.resolve_roles(mode="facebook_recreate" if is_facebook else "news", text=text_roles, source_image=src_bytes, sport=sport)
        if is_facebook and verified_speakers:
            decision = _single_when_unsure(decision, speaker, people)
        if not decision.confident:
            logger.info("local_layout skipped for speaker job=%s (%s)", job_id, decision.reason)
            return None
        if decision.vehicle_only and not candidate_speakers:
            return None  # a car post without a person: vehicle_story makes that card
        if (gathered := _speaker_photos_for_card(
            db, job_id, speaker, decision, people, mood, verified_speakers, candidate_speakers,
            is_facebook=is_facebook, src_bytes=src_bytes, text_roles=text_roles, sport=sport,
        )) is None:
            return None
        main_photos, second_photos, gallery_by_path, decision = gathered
        main_paths, main_name = {p.path for p in main_photos}, decision.main or speaker
        others = _other_people(decision.second, people, main_name)
        vk = service.resolve_vehicle_kind(decision, sport)
        edit = service.make_local_edit(
            db, fmt, decision, main_photos=main_photos, second_photos=second_photos, job_id=job_id, sport=sport, budget_s=service.DEFAULT_BUDGET_S,
            vehicle_loader=lambda: vehicle_check.gather_and_verify_vehicles(
                db, (), owner=main_name, vehicle_kind=vk, sport=sport, exclude_paths=main_paths, others=others, gallery_by_path=gallery_by_path,
            ),
        )
        return (edit, decision, fmt, gallery_by_path) if edit is not None else None
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout speaker adapter failed for job=%s: %s", getattr(job, "id", None), exc)
        return None
