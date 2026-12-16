"""Caller-specific photo gathering and role-resolution adapters for local_layout."""
from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
from typing import Any, Sequence

from celery.exceptions import SoftTimeLimitExceeded

from app.database import release_read_tx
from app.services import design_images
from app.services.local_layout import roles, service, vehicle_check
from app.services.local_layout.formats import ImageFormat
from app.services.local_layout.roles import RoleDecision, TextRoles
from app.services.local_layout.types import LocalEdit, SourcePhoto
from app.services.local_layout.vehicle_check import VehicleCandidate

logger = logging.getLogger(__name__)
_text_mentions_person = vehicle_check.text_mentions_person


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


_same_person = vehicle_check._same_person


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


def _is_verified_poster_check(chk: Any) -> bool:
    cand, q = getattr(chk, "candidate", None), getattr(chk, "quality", 0)
    return (
        cand is not None and bool(_pick_path(cand, "path_or_url")) and getattr(chk, "person", None) == "yes"
        and getattr(chk, "obstructed", True) is False and getattr(chk, "watermark", True) is False
        and isinstance(q, int) and q >= 3
    )


def _poster_checks_to_photos(checks: Sequence[Any], subject: str, *, exclude_paths: set[str] | None = None) -> list[SourcePhoto]:
    seen, out = set(exclude_paths or ()), []
    for chk in checks:
        if _is_verified_poster_check(chk) and (path := chk.candidate.path_or_url) not in seen:
            seen.add(path)
            out.append(SourcePhoto(path=path, subject=subject, gallery_image_id=getattr(chk.candidate, "gallery_image_id", None)))
    return out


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


def _build_secondary_brief(brief: Any, person_name: str, promote_fn: Any) -> Any:
    from app.services.pro_poster.types import Subject

    sec_subj = next((s for s in brief.subjects if getattr(s, "role", None) == "secondary"), None)
    if sec_subj is not None and _same_person(sec_subj.name, person_name):
        return promote_fn(brief)
    matched = next((s for s in brief.subjects if _same_person(getattr(s, "name", ""), person_name)), None)
    others = [replace(s, role="mentioned") if getattr(s, "role", None) == "hero" else s for s in brief.subjects if not _same_person(getattr(s, "name", ""), person_name)]
    return replace(brief, subjects=(Subject(name=person_name, role="hero", team=getattr(matched, "team", None)), *others))


def _pro_poster_second_photos(db: Any, brief: Any, decision: RoleDecision, story: str, promote_fn: Any, exclude_paths: set[str]) -> list[SourcePhoto]:
    if decision.vehicle_only or not decision.second:
        return []
    from app.services.pro_poster import photos

    if (sec_brief := _build_secondary_brief(brief, decision.second, promote_fn)) is None:
        return []
    release_read_tx(db)
    sec_sel = photos.select_photos(db, sec_brief, story=story)
    return _poster_checks_to_photos((getattr(sec_sel, "hero", None), getattr(sec_sel, "portrait", None)), decision.second, exclude_paths=exclude_paths)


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


def prepare_pro_poster_edit(
    db: Any, fanpage: Any, job: Any, brief: Any, selection: Any, *,
    headline: str | None, story_text: str | None, story_photo_path: str | None, story: str, promote_fn: Any,
) -> tuple[LocalEdit, RoleDecision, ImageFormat] | None:
    """Build a LocalEdit for News Pro poster, returning None on any fallback."""
    try:
        sport = getattr(getattr(brief, "event", None), "series", "") or ""
        if (fmt := service.local_layout_format(db, fanpage, sport)) is None:
            return None
        hero_subj = next((s for s in brief.subjects if s.role == "hero"), None)
        sec_subj = next((s for s in brief.subjects if s.role == "secondary"), None)
        text = " — ".join(p.strip() for p in (headline, story_text) if isinstance(p, str) and p.strip())
        text_roles = TextRoles(main=hero_subj.name if hero_subj else None, second=sec_subj.name if sec_subj else None,
                               people=tuple(s.name for s in brief.subjects if getattr(s, "name", None)), text=text)
        job_id, story_bytes = getattr(job, "id", None), _read_bytes_safe(story_photo_path)
        release_read_tx(db)
        decision = roles.resolve_roles(mode="news", text=text_roles, source_image=story_bytes, sport=sport)
        if not decision.confident:
            logger.info("local_layout skipped for pro_poster job=%s (%s)", job_id, decision.reason)
            return None
        main_name = decision.main or (hero_subj.name if hero_subj else "")
        main_photos = [] if decision.vehicle_only else _poster_checks_to_photos((getattr(selection, "hero", None), getattr(selection, "portrait", None)), main_name)
        main_paths = {p.path for p in main_photos}
        second_photos = _pro_poster_second_photos(db, brief, decision, story, promote_fn, main_paths)
        others = tuple(p for p in (decision.second, *text_roles.people) if p and not _same_person(p, main_name))
        vk = service.resolve_vehicle_kind(decision, sport)
        edit = service.make_local_edit(
            db, fmt, decision, main_photos=main_photos, second_photos=second_photos, job_id=job_id, sport=sport,
            budget_s=service.DEFAULT_BUDGET_S,
            vehicle_loader=lambda: _pro_poster_vehicle_photos(db, selection, main_name, others, main_paths, vehicle_kind=vk, sport=sport),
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
    if decision.vehicle_only or not decision.second:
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


def prepare_ig_redesign_edit(
    db: Any, fanpage: Any, job: Any, post: Any, analysis: Any, plan: Any, layout: str, source_image_bytes: bytes, sport: str,
) -> tuple[LocalEdit, RoleDecision, ImageFormat] | None:
    """Build a LocalEdit for IG recreate redesign_card, returning None on any fallback."""
    try:
        if layout not in ("inset", "inset2", "solo", "action") or getattr(analysis, "scenario", "none") in ("transfer", "rumor", "hypothetical"):
            return None
        eff_sport = ig_sport_for_fanpage(db, fanpage, sport)
        if (fmt := service.local_layout_format(db, fanpage, eff_sport)) is None:
            return None
        main_subj = (getattr(analysis, "main_subject", "") or getattr(analysis, "speaker", "") or "").strip() or None
        sec_subj = (getattr(analysis, "secondary", "").strip() or None) if getattr(analysis, "secondary_kind", "none") == "person" else None
        people = tuple(p.strip() for p in (getattr(analysis, "people", ()) or ()) if isinstance(p, str) and p.strip())
        text = "\n".join(p.strip() for p in (getattr(analysis, "text", ""), getattr(post, "original_caption", "") or "") if isinstance(p, str) and p.strip())
        plan_hero, job_id = (getattr(analysis, "speaker", "") or getattr(analysis, "main_subject", "") or "").strip(), getattr(job, "id", None)
        release_read_tx(db)
        decision = roles.resolve_roles(mode="ig_recreate", text=TextRoles(main=main_subj, second=sec_subj, people=people, text=text), source_image=source_image_bytes, sport=eff_sport)
        if not decision.confident:
            logger.info("local_layout skipped for ig job=%s (%s)", job_id, decision.reason)
            return None
        if not decision.vehicle_only and decision.main and plan_hero and not _same_person(decision.main, plan_hero):
            logger.info("local_layout skipped for ig job=%s: decision main %r != plan hero %r", job_id, decision.main, plan_hero)
            return None
        main_name = decision.main or plan_hero
        main_photos = _ig_main_photos(plan, decision, main_name, db=db, sport=eff_sport)
        main_paths = {p.path for p in main_photos}
        second_photos = _ig_second_photos(plan, analysis, decision, main_paths, db=db, sport=eff_sport)
        others = tuple(p for p in (decision.second, *people) if p and not _same_person(p, main_name))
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


def _verify_speaker_rows(db: Any, name: str, candidates: Sequence[Any]) -> list[Any]:
    from app.services import speaker_design

    if not (preloaded := [(cand, _read_bytes_safe(path)) for cand in candidates if (path := _pick_path(cand, "local_path"))]):
        return []
    release_read_tx(db)
    return [cand for cand, raw in preloaded if speaker_design.verify_speaker_photo(raw if raw is not None else cand, name) == "yes"]


def _pick_and_verify_speaker(db: Any, name: str, *, mood: str) -> list[Any]:
    from app.services import speaker_design

    try:
        try:
            cands = speaker_design.pick_speaker_photos(db, name, mood=mood)
        except TypeError:
            cands = speaker_design.pick_speaker_photos(db, name)
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("local_layout: pick_speaker_photos failed for %r: %s", name, exc)
        return []
    return _verify_speaker_rows(db, name, cands or ())


def _speaker_main_rows(db: Any, speaker: str, main_name: str, mood: str, verified: Sequence[Any], candidates: Sequence[Any]) -> list[Any]:
    if not _same_person(main_name, speaker):
        return _pick_and_verify_speaker(db, main_name, mood=mood)
    verified_ids = {id(r) for r in verified}
    return list(verified) + _verify_speaker_rows(db, speaker, [c for c in candidates if id(c) not in verified_ids])


def _gather_speaker_photos(
    db: Any, job_id: Any, speaker: str, decision: RoleDecision, mood: str, verified: Sequence[Any], candidates: Sequence[Any],
    *, include_vehicles: bool = True, others: Sequence[str] = (), vehicle_kind: str = "car", sport: str = "",
) -> tuple[list[SourcePhoto], list[SourcePhoto], list[SourcePhoto], dict[str, Any]] | None:
    gallery_by_path: dict[str, Any] = {}
    main_name = decision.main or speaker
    main_photos: list[SourcePhoto] = []
    if not decision.vehicle_only:
        main_rows = _speaker_main_rows(db, speaker, main_name, mood, verified, candidates)
        if not main_rows and not _same_person(main_name, speaker):
            logger.info("local_layout skipped for speaker job=%s: swapped main %r has no verified photo", job_id, main_name)
            return None
        main_photos = _rows_to_source_photos(main_rows, main_name, gallery_by_path)
    main_paths, second_photos = {p.path for p in main_photos}, []
    if not decision.vehicle_only and decision.second:
        sec_rows = list(verified) if (_same_person(decision.second, speaker) and verified) else _pick_and_verify_speaker(db, decision.second, mood=mood)
        second_photos = _rows_to_source_photos(sec_rows, decision.second, gallery_by_path, exclude_paths=main_paths)
    # speaker_design.pick_bike_photos trusts the gallery keyword and runs no vision check.
    vehicle_photos = vehicle_check.gather_and_verify_vehicles(
        db, (), owner=main_name, vehicle_kind=vehicle_kind, sport=sport, exclude_paths=main_paths, others=others, gallery_by_path=gallery_by_path,
    ) if include_vehicles else []
    return main_photos, second_photos, vehicle_photos, gallery_by_path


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
        job_id, src_bytes = getattr(job, "id", None), _read_bytes_safe(source_image_path)
        release_read_tx(db)
        decision = roles.resolve_roles(mode="facebook_recreate" if content_kind == "facebook" else "news",
                                       text=TextRoles(main=speaker, second=second, people=people, text=text), source_image=src_bytes, sport=sport)
        if not decision.confident:
            logger.info("local_layout skipped for speaker job=%s (%s)", job_id, decision.reason)
            return None
        if (gathered := _gather_speaker_photos(db, job_id, speaker, decision, mood, verified_speakers, candidate_speakers, include_vehicles=False)) is None:
            return None
        main_photos, second_photos, _, gallery_by_path = gathered
        main_paths, main_name = {p.path for p in main_photos}, decision.main or speaker
        others = tuple(p for p in (decision.second, *people) if p and not _same_person(p, main_name))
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
