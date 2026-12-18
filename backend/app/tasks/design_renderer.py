"""Design renderer tasks — turn pending_design news jobs into rendered PNGs.

Auto mode (spec Fitur 2 §D): pick an image (workflow §C cascade), send the
fanpage's Fabric.js template + AI title + image to the renderer service
(Puppeteer + Fabric.js, concurrency 1), store the PNG under
/var/www/media/designs/, and move the job to pending_publish.

Review-mode jobs are NOT auto-rendered — the admin opens them in the designer
UI, edits freely, and exports (the export endpoint stores the PNG the same
way). The beat sweep therefore only dispatches jobs whose fanpage is in auto
mode; render_design itself can also be triggered manually from the UI.
"""

import base64
import hashlib
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

import httpx

from celery.exceptions import SoftTimeLimitExceeded
from app.tasks.celery_app import celery_app
from app.database import SessionLocal, release_read_tx
from app.config import get_settings
from app.services.brand_look import brand_look
from app.services.card_layout import fit_text, logo_fields

logger = logging.getLogger(__name__)
settings = get_settings()

import copy


def _redis():
    import redis
    return redis.from_url(get_settings().redis_url, decode_responses=True)


_RENDER_QUEUE_LOCK_TTL = 1800
NEWS_STALE_HOURS = 24


def _acquire_queued_lock(job_id: int) -> bool:
    """Take a per-job Redis lock before enqueueing render tasks (news, discussion, fb photo, ig recreate).
    SET render_design:queued:<job_id> 1 NX EX 1800.
    Returns True if lock acquired or Redis is unreachable (fall back to enqueue).
    Returns False if key already exists (skip this sweep).
    """
    key = f"render_design:queued:{job_id}"
    try:
        r = _redis()
        acquired = r.set(key, "1", nx=True, ex=_RENDER_QUEUE_LOCK_TTL)
        return bool(acquired)
    except Exception as exc:
        logger.warning("Redis unreachable while acquiring queue lock for job %s: %s", job_id, exc)
        return True


def _release_queued_lock(job_id: int | None) -> None:
    """Delete the per-job Redis queue lock when render finishes."""
    if not job_id:
        return
    key = f"render_design:queued:{job_id}"
    try:
        r = _redis()
        r.delete(key)
    except Exception as exc:
        logger.warning("Redis unreachable while releasing queue lock for job %s: %s", job_id, exc)


def clean_title_for_render(title: str) -> str:
    if not title:
        return ""
    return title.strip()

def clear_template_text_objects(template_json: dict) -> dict:
    if not template_json:
        return template_json
    tj = copy.deepcopy(template_json)
    for obj in tj.get("objects", []):
        role = obj.get("placeholderRole")
        if role in ("title", "subtitle", "caption", "label"):
            if "text" in obj:
                obj["text"] = ""
    return tj


def _speaker_line_fields(template_json, subtitle: str, caption: str) -> tuple[str, str]:
    """Templates without a subtitle placeholder (GP Quote) show the speaker
    name in their caption line. Returns (subtitle, caption) for the payload."""
    from app.services.design_images import find_role_object
    if (not caption) and subtitle and find_role_object(template_json, "subtitle") is None \
            and find_role_object(template_json, "caption") is not None:
        return "", subtitle
    return subtitle, caption

_RENDER_TIMEOUT = 120.0
_HEADLINE_NAME_RE = re.compile(
    r"^\s*([A-Z][A-Za-zÀ-ſ.'’-]+(?:\s+[A-Z][A-Za-zÀ-ſ.'’-]+){0,3})\s*:\s+\S"
)


_FB_DISCUSSION_LABELS = ("DISCUSSION", "HOT TAKE")


def _name_badge(value: str | None) -> str | None:
    value = (value or "").replace("**", "").strip()
    if not value or len(value) > 40 or any(char in value for char in ".?,;!"):
        return None
    if value.upper() in _FB_DISCUSSION_LABELS:
        return None
    words = value.split()
    if not 1 <= len(words) <= 4 or any(not word[0].isupper() for word in words):
        return None
    return value


def _is_likely_speaker_person(db, name: str) -> bool:
    """Return True if *name* from a headline prefix looks like a real person:
    - 2 or more capitalized words (e.g. 'Max Verstappen', 'Jorge Martin'), OR
    - A single word that equals a known driver surname or full name in f1_drivers, OR
    - A single word that equals a confirmed person in GalleryImage (where keyword matches
      and label is 'face' or shot_type is portrait/face/half_body, or where attributes['people']
      records the person).
    Never treats circuits, venues, teams, or locations (e.g. 'Portimao') as a person."""
    if not name:
        return False
    words = name.strip().split()
    if not words:
        return False
    if len(words) >= 2 and all(w[0].isupper() for w in words):
        return True
    if len(words) == 1 and db is not None:
        single = words[0].strip()
        try:
            from app.models.f1_drivers import F1Driver
            from sqlalchemy import func, or_
            driver = db.query(F1Driver.id).filter(
                or_(
                    func.lower(F1Driver.surname) == single.lower(),
                    func.lower(F1Driver.full_name) == single.lower(),
                )
            ).first()
            if driver is not None:
                return True
        except Exception:
            pass

        try:
            from app.models.gallery import GalleryImage
            from sqlalchemy import func, or_, and_, cast, String
            pattern = f"%{single}%"
            row = db.query(GalleryImage.id).filter(
                GalleryImage.is_deleted.is_(False),
                or_(
                    and_(
                        func.lower(GalleryImage.keyword) == single.lower(),
                        or_(
                            GalleryImage.label == "face",
                            cast(GalleryImage.attributes["shot_type"], String).in_(["face_closeup", "portrait", "half_body"]),
                        ),
                    ),
                    cast(GalleryImage.attributes["people"], String).ilike(pattern),
                ),
            ).first()
            if row is not None:
                return True
        except Exception:
            pass
    return False


def _facebook_source_image(db, job, idea: Any = None) -> str | None:
    """Path of the original Facebook picture a job was made from."""
    if idea is None and getattr(job, "source_gallery_image_id", None) is not None:
        try:
            from app.models.facebook_photo_ideas import FacebookPhotoIdea

            idea = (
                db.query(FacebookPhotoIdea)
                .filter_by(gallery_image_id=job.source_gallery_image_id, fanpage_id=job.fanpage_id)
                .order_by(FacebookPhotoIdea.created_at.desc(), FacebookPhotoIdea.id.desc())
                .first()
            )
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            idea = None
    return getattr(idea, "image_local_path", None) if idea is not None else None


def _compose_facebook_vehicle(db, fanpage, job, sport: str, idea: Any = None) -> bytes | None:
    """Car picture for a Facebook news post that has no person as its subject."""
    if _name_badge(job.design_subtitle):
        return None
    from app.services.vehicle_story import compose_vehicle_design

    text = "\n".join(
        part.strip() for part in (job.design_title, getattr(job, "design_caption", None), getattr(job, "ai_generated_caption", None))
        if isinstance(part, str) and part.strip()
    )
    return compose_vehicle_design(
        db, fanpage, job, source_image_path=_facebook_source_image(db, job, idea), source_text=text, sport=sport,
    )


def _maybe_compose_speaker_design(db, fanpage, job, article, *, mode: str, force: bool = False, idea: Any = None) -> bytes | None:
    """Return a speaker-led image when requested by a source or the News toggle."""
    if not force and (mode != "news" or getattr(fanpage, "news_visual_engine", "off") != "chatgpt"):
        return None

    from app.services.design_images import extract_secondary_subject, extract_two_subjects
    from app.services.speaker_design import (
        compose_speaker_design, pick_speaker_photos, remember_speaker_design, reuse_sibling_speaker_design,
        speaker_reuse_key,
    )

    niche = (fanpage.mode2_gallery_niches or [None])[0] or fanpage.name
    niche_lower = niche.lower()
    sport = "MotoGP" if any(term in niche_lower for term in ("motogp", "motorsport", "motorcycle", "bike")) else niche
    article_title = getattr(article, "scraped_title", "") or ""
    title = job.design_title or article_title
    speaker = _name_badge(job.design_subtitle)
    if not speaker:
        match = _HEADLINE_NAME_RE.match(article_title) or _HEADLINE_NAME_RE.match(title)
        candidate = match.group(1).strip() if match else ""
        if candidate and _is_likely_speaker_person(db, candidate):
            speaker = candidate

    extraction_title = " — ".join(
        part for part in (job.design_subtitle, getattr(article, "scraped_title", None), title) if part
    ) or title
    from app.services.local_layout import service as local_layout_service
    if local_layout_service.local_layout_format(db, fanpage, sport) is not None:
        local_layout_service.commit_pending(db)
    release_read_tx(db)
    primary, secondary = extract_two_subjects(extraction_title, niche)
    if not speaker:
        speaker = (primary or "").strip()
    subjects = [name for name in (primary, secondary) if name and name.strip() and name.strip().lower() != speaker.lower()]
    if not subjects and speaker:
        release_read_tx(db)
        secondary_name = extract_secondary_subject(extraction_title, niche)
        if secondary_name and secondary_name.strip().lower() != speaker.lower():
            subjects = [secondary_name.strip()]
    if not speaker:
        return _compose_facebook_vehicle(db, fanpage, job, sport, idea) if mode == "facebook" else None
    if not pick_speaker_photos(db, speaker):
        # The source picture may show somebody we do have, or a clear photo of the speaker (owner 2026-12-18).
        can_use_source = (
            mode == "facebook" and local_layout_service.local_layout_format(db, fanpage, sport) is not None
            and _facebook_source_image(db, job, idea) is not None
        )
        if not can_use_source:
            return _compose_facebook_vehicle(db, fanpage, job, sport, idea) if mode == "facebook" else None

    article_text = "\n".join(
        part for part in (
            getattr(article, "scraped_title", None),
            getattr(article, "scraped_content", None),
        ) if part
    )[:2000]
    around = (
        getattr(article, "article_published_at", None)
        or getattr(article, "scraped_at", None)
        or getattr(job, "created_at", None)
        or datetime.now(timezone.utc).replace(tzinfo=None)
    )

    # Edit once: a sibling fanpage (brand / group lane / same profile) already made this design.
    # The key never holds the fanpage-name fallback: a brand and its lane have different names.
    key_sport = sport if (fanpage.mode2_gallery_niches or [None])[0] else ""
    reuse_key = speaker_reuse_key(
        db, job, article, mode=mode, speaker=speaker, subjects=subjects, sport=key_sport,
        fanpage=fanpage, format_sport=sport,
    )
    if reuse_key:
        reused = reuse_sibling_speaker_design(db, fanpage, job, reuse_key, mode=mode)
        if reused is not None:
            return reused

    story_photo_path: str | None = None
    story_photo_desc: str | None = None
    if article is not None:
        try:
            import io
            from PIL import Image
            from app.config import get_settings
            from app.services.story_photo import describe_story_photo, fetch_story_photo

            release_read_tx(db)
            photo_bytes = fetch_story_photo(article)
            if photo_bytes:
                fmt = (Image.open(io.BytesIO(photo_bytes)).format or "JPEG").upper()
                ext = ".png" if fmt == "PNG" else (".webp" if fmt == "WEBP" else ".jpg")
                designs_dir = Path(get_settings().storage_base_path) / "designs"
                designs_dir.mkdir(parents=True, exist_ok=True)
                job_id = getattr(job, "id", None) or "tmp"
                p = designs_dir / f"story_photo_{job_id}_{uuid.uuid4().hex[:8]}{ext}"
                p.write_bytes(photo_bytes)
                story_photo_path = str(p)
                story_photo_desc = describe_story_photo(photo_bytes, article_title)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            logger.info("Story photo inset preparation failed: %s", exc)
            story_photo_path = None
            story_photo_desc = None

    source_image_path = _facebook_source_image(db, job, idea) if mode == "facebook" else None
    source_text = "\n".join(
        p.strip()
        for p in (
            getattr(job, "design_title", None),
            getattr(job, "design_caption", None),
            getattr(job, "ai_generated_caption", None),
        )
        if isinstance(p, str) and p.strip()
    )

    try:
        release_read_tx(db)
        res = compose_speaker_design(
            db,
            fanpage,
            speaker=speaker,
            subjects=subjects,
            article_text=article_text,
            sport=sport,
            around=around,
            story_photo_path=story_photo_path,
            story_photo_desc=story_photo_desc,
            content_kind=mode,
            source_image_path=source_image_path,
            source_text=source_text,
            job=job,
        )
        if res and reuse_key:
            remember_speaker_design(db, fanpage, job, res, reuse_key, mode=mode)
        if res is None and mode == "facebook":
            return _compose_facebook_vehicle(db, fanpage, job, sport, idea)
        return res
    finally:
        if story_photo_path:
            try:
                Path(story_photo_path).unlink(missing_ok=True)
            except Exception:
                pass


def select_image_for_job(db, job, fanpage, article, exclude_marker: str | None = None) -> tuple[str | None, object | None, str | None]:
    """Workflow §C cascade. Returns (image_src_data_uri_or_none, gallery_image_or_none, marker).

    1. the article's actual subject (AI-extracted from the title) → a photo of
       THAT person specifically: gallery vision-match first, fresh Getty search
       if the gallery has nothing — same subject-sourcing Mode 3 IG-recreate
       uses (design_images.source_news_main). This is what keeps the photo on
       the person the headline is actually about instead of a random face from
       the niche pool.
    2. niche keywords that literally appear in the article title/content →
       unused gallery image (covers headlines with no single clear subject)
    3. no gallery match at all → fresh topic search (Getty, then Google Images)
       on the headline itself, kept only if 9Router vision confirms the result
       actually matches this story (design_images.fetch_topic_datauri).
    4. None → job needs a manual image

    The article's own scraped_image_url (its og:image / hero photo) is
    deliberately NOT used here (removed 2026-08-17) — it's the original
    publisher's/photographer's photo, not licensed editorial stock like
    Getty, so auto-publishing it is a real copyright exposure. It's still
    offered as one labelled, human-reviewed option in the Designer's manual
    candidate list (api/publish_jobs.get_design_payload) — a person
    consciously choosing it is a different risk than the pipeline silently
    picking it for them.

    `exclude_marker` (from job.last_image_marker) is whatever this function
    returned as the marker last time it ran for this job — the History
    "Re-edit with new image" action resets the job to pending_design without
    clearing it, specifically so this retry skips landing on the exact same
    photo again: tier 1 excludes it via source_news_main's exclude_path (its
    gallery lookup is NOT a fresh search — it hits the same downloaded photos
    first, so without this a subject with only one or two gallery images
    would just get the same one back forever), and the matching GalleryImage
    row is skipped in tier 2. Tier 3 is a genuinely fresh AI search each call
    already, so no exclusion is needed there.
    """
    from sqlalchemy import or_
    from app.models.gallery import GalleryImage
    from app.services.gallery_filters import not_keyword_mismatch, not_label_pending, not_pinterest
    from app.services.design_images import (
        niche_keywords, source_news_main, fetch_topic_datauri,
        _eligible_rows, _mark_gallery_image_used,
    )

    excluded_gallery_id = (
        int(exclude_marker.split(":", 1)[1])
        if exclude_marker and exclude_marker.startswith("gallery:")
        else None
    )
    excluded_local_path = (
        db.query(GalleryImage.local_path).filter_by(id=excluded_gallery_id).scalar()
        if excluded_gallery_id is not None
        else None
    )

    niche = (fanpage.mode2_gallery_niches or [None])[0] or fanpage.name
    # Names often land in the subtitle, not the headline (e.g. "X could leave
    # the team" / "Y reportedly picked over Z for the seat") — give the
    # subject-extraction both lines, not just the title.
    heading = job.design_title or article.scraped_title
    subtitle = job.design_subtitle or ""
    title = f"{heading}. {subtitle}".strip(". ")
    try:
        release_read_tx(db)
        src, path = source_news_main(db, title, niche, exclude_paths={excluded_local_path} if excluded_local_path else None)
        if src:
            gi = db.query(GalleryImage).filter_by(local_path=path).first() if path else None
            return src, gi, (f"gallery:{gi.id}" if gi else "search")
    except Exception as exc:
        logger.warning("Design: subject-photo lookup failed for job %d: %s", job.id, exc)

    keywords = niche_keywords(db, fanpage.mode2_gallery_niches or [])
    text = f"{article.scraped_title} {article.scraped_content or ''}".lower()
    matched = [k for k in keywords if k in text]

    def _pick_from_pool(pool):
        for img in pool:
            if excluded_gallery_id is not None and img.id == excluded_gallery_id:
                continue
            if not img.local_path or not os.path.exists(img.local_path):
                continue
            try:
                data = Path(img.local_path).read_bytes()
                _mark_gallery_image_used(db, img)
                return f"data:image/jpeg;base64,{base64.b64encode(data).decode()}", img, f"gallery:{img.id}"
            except OSError as exc:
                logger.warning("Design: gallery image %d unreadable (%s) — skipping", img.id, exc)
        return None

    matched_query = None
    if matched:
        matched_query = db.query(GalleryImage).filter(
            # A photo can feature more than one person — also match images
            # tagged with a pool keyword as a secondary (extra) tag.
            or_(GalleryImage.keyword.in_(matched), GalleryImage.extra_keywords.overlap(matched)),
            GalleryImage.is_deleted == False,
            not_keyword_mismatch(),
            not_label_pending(), not_pinterest(),
        )
        # Cooldown-fresh only here — a stale match isn't allowed to win over
        # the fresh Getty/Google search below just because it exists.
        picked = _pick_from_pool(_eligible_rows(matched_query, allow_stale_reuse=False))
        if picked:
            return picked

    # No cooldown-fresh gallery image (subject-specific AND niche-keyword both
    # came up empty/stale) — search fresh instead of jumping straight to a
    # stale reuse. Deliberately does NOT fall back to the article's own
    # scraped_image_url — see the docstring's copyright note.
    excerpt = (article.scraped_content or "")[:600]
    try:
        release_read_tx(db)
        uri = fetch_topic_datauri(title, niche, excerpt=excerpt)
        if uri:
            return uri, None, "search"
    except Exception as exc:
        logger.warning("Design: topic-photo search failed for job %d: %s", job.id, exc)

    # Absolute last resort: nothing fresh anywhere — reuse a stale niche-pool
    # photo rather than stall the job entirely.
    if matched_query is not None:
        picked = _pick_from_pool(_eligible_rows(matched_query))
        if picked:
            logger.info("Design: job %d falling back to a stale (cooldown-expired) gallery photo — nothing fresher available", job.id)
            return picked

    return None, None, None


def render_card_png(
    job: Any,
    fanpage: Any,
    template: Any,
    image_src: str,
    *,
    label: str | None = None,
    article: Any = None,
    db: Any = None,
    main_path: str | None = None,
    skip_face_fix: bool = False,
    ai_image: bool = False,
) -> bytes:
    """Render a card PNG through the headless renderer service.

    Extracts the payload construction and POST to renderer:3001 so both
    render_design and pro_poster_eval produce identical card layouts.
    """
    from app.services.design_images import (
        prepare_design_images,
        focus_points_for,
        align_split_focus_points,
        watermark_datauri,
        find_role_object,
        _safe_face_cy_ceiling,
        fix_unsafe_single_photo_face,
    )

    art = article or getattr(job, "source_article", None)
    scraped_title = getattr(art, "scraped_title", "") if art else ""
    title = getattr(job, "design_title", None) or scraped_title or ""
    subtitle = getattr(job, "design_subtitle", None) or ""
    caption = getattr(job, "design_caption", None) or ""

    subject_title = " — ".join(
        p for p in (subtitle, scraped_title, title) if p
    ) or title

    session = db or (Session.object_session(job) if hasattr(job, "_sa_instance_state") else None)

    tpl_json = template.template_json
    canvas_w = template.canvas_width
    canvas_h = template.canvas_height
    fanpage_name = getattr(fanpage, "name", "") if fanpage else ""
    expand = bool(getattr(fanpage, "design_expand", False))
    release_read_tx(session)

    template_json, image_srcs = prepare_design_images(
        session,
        tpl_json,
        canvas_w,
        subject_title,
        fanpage_name,
        image_src,
        main_path=main_path,
        expand=expand,
        smart=not ai_image,
    )
    image_zooms = template_json.pop("_splitImageZooms", None)

    image_2_slot = find_role_object(template_json, "image_2")
    is_split = (
        image_2_slot is not None
        and image_2_slot.get("type") == "rect"
        and len(image_srcs) >= 2
        and image_srcs[0]
        and image_srcs[1]
    )
    safe_cy_ceiling = _safe_face_cy_ceiling(template_json, canvas_h)
    # An AI-made image is used exactly as generated: no content-aware fill, crop from the top.
    if not is_split and not skip_face_fix and not ai_image and image_srcs and image_srcs[0]:
        try:
            main_bytes = base64.b64decode(image_srcs[0].split(",", 1)[1])
            fixed = fix_unsafe_single_photo_face(
                main_bytes, canvas_w, canvas_h, safe_cy_ceiling,
            )
            if fixed:
                image_srcs[0] = fixed
        except Exception as exc:
            logger.warning("Design: fix_unsafe_single_photo_face failed for job %s: %s", getattr(job, "id", None), exc)

    focus_points = focus_points_for(image_srcs, for_split=False, safe_cy_ceiling=safe_cy_ceiling, keep_top=ai_image)
    if is_split:
        focus_points = align_split_focus_points(focus_points)

    job_id = getattr(job, "id", None)
    if label is not None:
        news_badge_text = label
        if news_badge_text.upper() in _FB_DISCUSSION_LABELS:
            # Discussion labels follow only the discussion switch, never the news percentage.
            news_badge_text = _discussion_badge_text(fanpage, news_badge_text)
        elif news_badge_text:
            if not _is_badge_selected(job_id, _badge_percent(fanpage)):
                news_badge_text = ""
            elif news_badge_text == "BREAKING" and getattr(fanpage, "badge_breaking_enabled", None) is False:
                news_badge_text = _news_badge_text(fanpage, breaking=False, job_id=job_id)
    else:
        category = getattr(template, "category", "news") or "news"
        breaking = getattr(job, "is_breaking", False)
        news_badge_text = _news_badge_text(fanpage, breaking=breaking, job_id=job_id) if category == "news" else ""

    title = clean_title_for_render(title)
    template_json = fit_text(clear_template_text_objects(template_json), title)
    sub_text, cap_text = _speaker_line_fields(template_json, subtitle, caption)

    cfg = get_settings()
    renderer_url = cfg.renderer_url.rstrip("/")
    logo = watermark_datauri(fanpage) if fanpage else None
    payload = {
        "template_json": template_json,
        "width": canvas_w,
        "height": canvas_h,
        "title": title,
        "subtitle": sub_text,
        "caption": cap_text,
        "label": news_badge_text,
        "watermark": (getattr(fanpage, "watermark_text", None) or "") if fanpage else "",
        "watermark_image": logo,
        **logo_fields(fanpage, image_srcs, canvas_w, canvas_h, logo, avoid_heads=ai_image),
        "image_srcs": image_srcs,
        "focus_points": focus_points,
        "image_zooms": image_zooms,
        "scale": cfg.design_render_scale,
        "accent": getattr(fanpage, "accent_color", None) if fanpage else None,
        "look": brand_look(fanpage, template_json) if fanpage else None,
    }
    release_read_tx(session)
    resp = httpx.post(
        f"{renderer_url}/render",
        json=payload,
        timeout=_RENDER_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.content


@celery_app.task(name="app.tasks.design_renderer.render_design", bind=True, max_retries=2)
def render_design(self, job_id: int):
    db = SessionLocal()
    try:
        from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
        from app.models.target_fanpages import TargetFanpage
        from app.models.scraped_articles import ScrapedArticle, ArticleStatus

        # Atomic claim: pending_design -> rendering. If another runner (a
        # slow prior attempt still in flight when the beat sweep re-dispatched
        # it, a retry, a manual render-now click) already claimed this job,
        # this UPDATE matches zero rows and we exit — preventing two renders
        # (and two downstream publishes) for the same job.
        claimed = (
            db.query(PublishJob)
            .filter(
                PublishJob.id == job_id,
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.news_content,
            )
            .update({"status": PublishJobStatus.rendering, "design_not_before": None}, synchronize_session=False)
        )
        db.commit()
        if not claimed:
            return

        job = db.query(PublishJob).filter_by(id=job_id).first()
        if job.design_not_before is not None:
            job.design_not_before = None
            db.commit()

        fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
        article = db.query(ScrapedArticle).filter_by(id=job.source_article_id).first()
        if not fanpage or not article:
            job.status = PublishJobStatus.pending_design
            job.last_error = "fanpage or article missing"
            db.commit()
            return

        # ── Resolve template: job override → fanpage's default_{category}_template_id
        # → shared category default (see design_images.resolve_template).
        # The copywriter classifies each article as "news" or "quote" and pins
        # job.design_template_id to the matching pool; that template's own
        # category is the source of truth here (survives falling back to a
        # shared default, not just the fanpage's own pinned template) — same
        # pattern as ig_recreate's is_news_template check. ──
        from app.models.design_templates import DesignTemplate
        from app.services.design_images import resolve_template

        job_template = (
            db.query(DesignTemplate).filter_by(id=job.design_template_id).first()
            if job.design_template_id else None
        )
        category = job_template.category if job_template and job_template.category else "news"
        template = resolve_template(db, category, fanpage=fanpage, job_template_id=job.design_template_id)
        if not template or not template.template_json:
            job.status = PublishJobStatus.pending_design
            job.last_error = "no design template configured — create one in Template Designer"
            db.commit()
            logger.warning("Design: job %d has no usable template", job_id)
            return

        # ── Image selection (workflow §C) ──
        from app.services.design_images import (
            prepare_design_images, focus_points_for, align_split_focus_points,
            watermark_datauri, find_role_object, _safe_face_cy_ceiling,
            fix_unsafe_single_photo_face, single_photo_face_fits,
        )

        safe_cy_ceiling = _safe_face_cy_ceiling(template.template_json, template.canvas_height)

        # A candidate whose face is already too large to ever clear the
        # text zone (see single_photo_face_fits — real incident, 2026-08-27:
        # quote cards shipped with the mouth/chin cropped off by the caption)
        # is rejected outright and the NEXT candidate tried, same
        # exclude_marker mechanism the manual "re-edit with new image" action
        # already uses — capped so a niche with only bad photos still lands
        # on manual review instead of looping forever.
        image_src = gallery_image = image_marker = None
        speaker_gallery_images = []
        pro_poster_label = None
        pro_poster_engine = None
        pro_poster_engine_note = None
        pro_poster_spent = False

        from app.services.visual_engine import VisualEngineDeferred
        from app.services.pro_poster.pipeline import compose_pro_poster, pro_poster_applies

        if pro_poster_applies(db, fanpage):
            try:
                release_read_tx(db)
                pp_res = compose_pro_poster(db, fanpage, job, article)
                pro_poster_spent = bool(pp_res and pp_res.attempts >= 1 and not pp_res.image)
                analysis = dict(job.design_analysis_json or {})
                if pp_res.qa is not None:
                    analysis["pro_poster_qa"] = {
                        "scores": pp_res.qa.scores,
                        "issues": list(pp_res.qa.issues),
                        "passed": pp_res.qa.passed,
                    }
                else:
                    analysis["pro_poster_qa"] = None
                job.design_analysis_json = analysis

                if pp_res.image:
                    image_src = f"data:image/png;base64,{base64.b64encode(pp_res.image).decode()}"
                    image_marker = "pro_poster"
                    pro_poster_engine = {"9router": "codex", "gptcli": "chatgpt"}.get(pp_res.engine, pp_res.engine)
                    scores_str = " ".join(f"{k}:{v}" for k, v in pp_res.qa.scores.items()) if (pp_res.qa and pp_res.qa.scores) else ""
                    note_text = f"pro poster · qa {scores_str}".strip()
                    if pp_res.direction is not None and pp_res.direction.layout == "scene":
                        note_text = f"pro poster scene (no verified photo) · qa {scores_str}".strip()
                    promoted = (job.design_analysis_json or {}).get("pro_poster_promoted")
                    if promoted:
                        note_text = f"pro poster (photo of {promoted['to']}, none of {promoted['from']}) · qa {scores_str}".strip()
                    reused_from = (job.design_analysis_json or {}).get("pro_poster_reused_from")
                    if reused_from:
                        from app.services.ai_image_reuse import reused_note
                        note_text = reused_note("pro poster", reused_from)
                    ll_meta = (job.design_analysis_json or {}).get("local_layout")
                    if isinstance(ll_meta, dict) and isinstance(ll_meta.get("format"), str):
                        from app.services.local_layout.service import append_note, note_from_meta
                        note_text = append_note(note_text, note_from_meta(ll_meta)) or ""
                    pro_poster_engine_note = note_text[:200]
                    pro_poster_label = pp_res.brief.badge_label
                    db.commit()
                elif pp_res.fallback_reason in ("no verified photo", "photo check error"):
                    if pp_res.fallback_reason == "photo check error":
                        from datetime import timedelta

                        retries = int(analysis.get("photo_check_retries", 0) or 0)
                        if retries < PHOTO_CHECK_MAX_RETRIES:
                            analysis["photo_check_retries"] = retries + 1
                            job.design_analysis_json = analysis
                            try:
                                from app.services.visual_fair_queue import release_page
                                release_page(_redis(), job.fanpage_id)
                            except Exception as exc:
                                logger.warning("Design: job %d could not release the JIT claim: %s", job_id, exc)
                            raise VisualEngineDeferred(
                                until=datetime.now(timezone.utc) + timedelta(minutes=PHOTO_CHECK_RETRY_MINUTES),
                                reason=f"photo check error, retry {retries + 1}/{PHOTO_CHECK_MAX_RETRIES}",
                            )
                    logger.info("Pro poster job %d has no verified photo (%s); using the old path", job_id, pp_res.fallback_reason)
                    db.commit()
                else:
                    logger.info("Pro poster job %d fell back to the old path: %s", job_id, pp_res.fallback_reason)
                    db.commit()
            except VisualEngineDeferred as exc:
                _defer_job(db, job, exc)
                return
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:
                db.rollback()
                logger.exception("Pro poster compose failed for job %d, continuing: %s", job_id, exc)

        if not image_src:
            if pro_poster_spent:
                logger.info("Pro poster job %d already used its AI generation; fallback uses the template card", job_id)
                speaker_design = None
            else:
                try:
                    release_read_tx(db)
                    speaker_design = _maybe_compose_speaker_design(db, fanpage, job, article, mode="news")
                except VisualEngineDeferred as exc:
                    _defer_job(db, job, exc)
                    return
            if speaker_design:
                speaker_gallery_images = getattr(speaker_design, "used_gallery_images", [])
                image_src = f"data:image/png;base64,{base64.b64encode(speaker_design).decode()}"
                image_marker = "speaker_design"
            else:
                exclude_marker = job.last_image_marker
                for _attempt in range(3):
                    release_read_tx(db)
                    cand_src, cand_gi, cand_marker = select_image_for_job(
                        db, job, fanpage, article, exclude_marker=exclude_marker,
                    )
                    if not cand_src:
                        break
                    try:
                        cand_bytes = base64.b64decode(cand_src.split(",", 1)[1])
                        fits = single_photo_face_fits(
                            cand_bytes, template.canvas_width, template.canvas_height, safe_cy_ceiling,
                        )
                    except Exception:
                        fits = True  # can't decode to check — don't block over a hiccup
                    if fits:
                        image_src, gallery_image, image_marker = cand_src, cand_gi, cand_marker
                        break
                    logger.info(
                        "Design: job %d rejected candidate %s — face too large for this template's safe zone",
                        job_id, cand_marker,
                    )
                    exclude_marker = cand_marker
        if not image_src:
            job.status = PublishJobStatus.pending_design
            job.last_error = "needs manual image — no gallery match and no article hero image"
            db.commit()
            logger.warning("Design: job %d needs a manual image", job_id)
            return

        skip_face_fix = (image_marker == "pro_poster_typo")
        png_bytes = render_card_png(
            job,
            fanpage,
            template,
            image_src,
            label=pro_poster_label,
            article=article,
            db=db,
            main_path=gallery_image.local_path if gallery_image else None,
            skip_face_fix=skip_face_fix,
            ai_image=image_marker in ("pro_poster", "speaker_design"),
        )

        designs_dir = Path(settings.storage_base_path) / "designs"
        designs_dir.mkdir(parents=True, exist_ok=True)
        filename = f"job_{job.id}_{uuid.uuid4().hex[:8]}.png"
        (designs_dir / filename).write_bytes(png_bytes)

        job.design_image_path = str(designs_dir / filename)
        job.design_image_url = f"{settings.storage_base_url.rstrip('/')}/designs/{filename}"
        job.design_template_id = template.id
        job.last_image_marker = image_marker
        if image_marker in ("pro_poster", "pro_poster_typo"):
            job.design_engine = pro_poster_engine
            job.design_engine_note = pro_poster_engine_note
        elif image_marker == "speaker_design":
            job.design_engine = getattr(speaker_design, "engine", None) or "codex"
            note = getattr(speaker_design, "engine_note", "") or None
            job.design_engine_note = note[:200] if note else None
        else:
            job.design_engine = "template"
            job.design_engine_note = (
                "AI image failed → template"
                if getattr(fanpage, "news_visual_engine", None) == "chatgpt"
                else None
            )
        job.status = PublishJobStatus.pending_publish
        job.last_error = None
        if gallery_image:
            gallery_image.is_used = True
            gallery_image.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        for s_gi in speaker_gallery_images:
            s_gi.is_used = True
            s_gi.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        article.status = ArticleStatus.designed
        db.commit()

        logger.info("Design: job %d rendered → %s (%d bytes)", job_id, filename, len(png_bytes))

        # Auto-mode fanpages go straight to Repliz (Phase 2E); review-mode jobs
        # wait for the admin to publish from the queue/designer.
        from app.models.target_fanpages import PublishMode
        from app.services.fb_share.group_jobs import is_group_only
        if fanpage.mode2_publish_mode == PublishMode.auto or is_group_only(db, job.id):
            from app.tasks.publisher import publish_job
            publish_job.delay(job.id)

    except SoftTimeLimitExceeded:
        db.rollback()
        try:
            from app.models.publish_jobs import PublishJob, PublishJobStatus
            job = db.query(PublishJob).filter_by(id=job_id).first()
            if job and job.status == PublishJobStatus.rendering:
                job.status = PublishJobStatus.pending_design
                job.last_error = "time limit"
                db.commit()
        except Exception:
            db.rollback()
        raise
    except Exception as exc:
        from celery.exceptions import Retry, MaxRetriesExceededError
        if isinstance(exc, (Retry, MaxRetriesExceededError)):
            raise
        db.rollback()
        logger.error("Design: job %d render failed: %s", job_id, exc, exc_info=True)
        try:
            from app.models.publish_jobs import PublishJob, PublishJobStatus
            job = db.query(PublishJob).filter_by(id=job_id).first()
            # Release the claim so the retry (or, once retries are exhausted,
            # the next beat sweep) can pick this job up again — otherwise it
            # would be stranded in 'rendering' forever, invisible to both.
            if job and job.status == PublishJobStatus.rendering:
                job.status = PublishJobStatus.pending_design
                db.commit()
        except Exception:
            db.rollback()
        raise self.retry(exc=exc, countdown=180)
    finally:
        _release_queued_lock(job_id)
        db.close()


@celery_app.task(name="app.tasks.design_renderer.render_discussion", bind=True, max_retries=2)
def render_discussion(self, job_id: int):
    """Render a Mode 4 discussion card: a full-canvas subject photo + the
    "DISCUSSION:/HOT TAKE:" label badge + the big debate line (job.design_title).

    Fields carried on the job by the discussion scheduler (see
    app/tasks/discussion.py): design_title=question, design_subtitle=label,
    design_caption=subject name (used here only to source the photo — the
    discussion template has no subtitle/caption slot, so neither renders as
    body text). Image sourcing is gallery-first (by subject) then a fresh Getty
    search — the same cascade Mode 2/3 use, minus the article/topic tiers a
    discussion card doesn't have.
    """
    db = SessionLocal()
    try:
        from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
        from app.models.target_fanpages import TargetFanpage, PublishMode

        claimed = (
            db.query(PublishJob)
            .filter(
                PublishJob.id == job_id,
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.discussion,
            )
            .update({"status": PublishJobStatus.rendering}, synchronize_session=False)
        )
        db.commit()
        if not claimed:
            return

        job = db.query(PublishJob).filter_by(id=job_id).first()
        fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
        if not fanpage:
            job.status = PublishJobStatus.pending_design
            job.last_error = "fanpage missing"
            db.commit()
            return

        from app.services.design_images import (
            resolve_template, find_gallery_datauri, fetch_subject_datauri,
            prepare_design_images, focus_points_for, watermark_datauri,
            align_split_focus_points, find_role_object, _safe_face_cy_ceiling,
            fix_unsafe_single_photo_face,
        )

        template = resolve_template(db, "discussion", fanpage=fanpage, job_template_id=job.design_template_id)
        if not template or not template.template_json:
            # Graceful fallback: no discussion template set/seeded → use the
            # fanpage's News template (already-existing or its configured
            # default). The label badge won't render on a news layout, but the
            # card still goes out (photo + big question) instead of stalling.
            template = resolve_template(db, "news", fanpage=fanpage)
            if template and template.template_json:
                logger.info("Discussion: job %d — no discussion template, falling back to News template %d", job_id, template.id)
        if not template or not template.template_json:
            job.status = PublishJobStatus.pending_design
            job.last_error = "no discussion or news template configured — create one in Template Designer"
            db.commit()
            logger.warning("Discussion: job %d has no usable template", job_id)
            return

        # ── Image: fresh-gallery first (cooldown-respecting), fresh Getty
        # fallback, stale-gallery reuse only as the true last resort ──
        subject = (job.design_caption or "").strip()
        niche = (fanpage.mode2_gallery_niches or [None])[0] or fanpage.name
        image_src, gallery_image, image_marker = None, None, None
        if subject:
            try:
                release_read_tx(db)
                uri, gi = find_gallery_datauri(db, subject, use_vision=True, image_type="face", allow_stale_reuse=False, niche=niche)
                if uri:
                    image_src, gallery_image, image_marker = uri, gi, (f"gallery:{gi.id}" if gi else "gallery")
            except Exception as exc:
                logger.warning("Discussion: gallery lookup failed for %r (job %d): %s", subject, job_id, exc)
            if not image_src:
                try:
                    release_read_tx(db)
                    uri, _ = fetch_subject_datauri(db, subject, "face", niche)
                    if uri:
                        image_src, image_marker = uri, "search"
                except Exception as exc:
                    logger.warning("Discussion: Getty fetch failed for %r (job %d): %s", subject, job_id, exc)
            if not image_src:
                # Nothing fresh anywhere — reuse a stale gallery photo rather
                # than stall the card entirely.
                try:
                    release_read_tx(db)
                    uri, gi = find_gallery_datauri(db, subject, use_vision=True, image_type="face", niche=niche)
                    if uri:
                        image_src, gallery_image, image_marker = uri, gi, (f"gallery:{gi.id}" if gi else "gallery")
                except Exception as exc:
                    logger.warning("Discussion: stale-gallery fallback failed for %r (job %d): %s", subject, job_id, exc)

        if not image_src:
            job.status = PublishJobStatus.pending_design
            job.last_error = f"needs manual image — no photo found for subject {subject!r}"
            db.commit()
            logger.warning("Discussion: job %d needs a manual image (subject=%r)", job_id, subject)
            return

        # smart=True: a discussion card whose template has a rect image_2 slot
        # (see extract_two_subjects/build_split_srcs) can now split into two
        # photos when job.design_title itself reads as a genuine head-to-head
        # ("X vs Y", "who's better") — hot-take questions are framed as
        # debates far more often than regular news headlines, so this tier
        # fires often. Falls back to the single `image_src` already sourced
        # above (main_datauri) whenever the title isn't duel-shaped or split
        # sourcing comes up empty — unchanged single-photo behavior either way.
        tpl_json = template.template_json
        canvas_w = template.canvas_width
        canvas_h = template.canvas_height
        d_title = clean_title_for_render(job.design_title or "")
        main_path = gallery_image.local_path if gallery_image else None
        expand = bool(fanpage.design_expand)
        release_read_tx(db)

        template_json, image_srcs = prepare_design_images(
            db, tpl_json, canvas_w,
            d_title, niche, image_src,
            main_path=main_path,
            smart=True, expand=expand,
        )
        image_zooms = template_json.pop("_splitImageZooms", None)

        image_2_slot = find_role_object(template_json, "image_2")
        is_split = (
            image_2_slot is not None and image_2_slot.get("type") == "rect"
            and len(image_srcs) >= 2 and image_srcs[0] and image_srcs[1]
        )
        safe_cy_ceiling = _safe_face_cy_ceiling(template_json, canvas_h)
        # See render_design's identical block for why this is needed
        # (zero cover-fit vertical slack on a landscape photo — the ceiling
        # alone can't be honored without it).
        if not is_split and image_srcs and image_srcs[0]:
            try:
                main_bytes = base64.b64decode(image_srcs[0].split(",", 1)[1])
                fixed = fix_unsafe_single_photo_face(
                    main_bytes, canvas_w, canvas_h, safe_cy_ceiling,
                )
                if fixed:
                    image_srcs[0] = fixed
            except Exception as exc:
                logger.warning("Discussion: fix_unsafe_single_photo_face failed for job %d: %s", job_id, exc)
        focus_points = focus_points_for(image_srcs, for_split=False, safe_cy_ceiling=safe_cy_ceiling)
        if is_split:
            focus_points = align_split_focus_points(focus_points)

        template_json = fit_text(clear_template_text_objects(template_json), d_title)
        payload = {
            "template_json": template_json,
            "width": canvas_w,
            "height": canvas_h,
            "title": d_title,
            "label": _discussion_badge_text(fanpage, job.design_subtitle),
            "watermark": fanpage.watermark_text or "",
            "watermark_image": watermark_datauri(fanpage),
            **logo_fields(fanpage, (), 0, 0, None, avoid_heads=False),
            "image_srcs": image_srcs,
            "focus_points": focus_points,
            "image_zooms": image_zooms,
            "scale": settings.design_render_scale,
            "accent": fanpage.accent_color,
            "look": brand_look(fanpage, template_json),
        }
        release_read_tx(db)
        resp = httpx.post(
            f"{settings.renderer_url.rstrip('/')}/render",
            json=payload,
            timeout=_RENDER_TIMEOUT,
        )
        resp.raise_for_status()
        png_bytes = resp.content

        designs_dir = Path(settings.storage_base_path) / "designs"
        designs_dir.mkdir(parents=True, exist_ok=True)
        filename = f"job_{job.id}_{uuid.uuid4().hex[:8]}.png"
        (designs_dir / filename).write_bytes(png_bytes)

        job.design_image_path = str(designs_dir / filename)
        job.design_image_url = f"{settings.storage_base_url.rstrip('/')}/designs/{filename}"
        job.design_template_id = template.id
        job.last_image_marker = image_marker
        job.design_engine = "template"
        job.design_engine_note = None
        job.status = PublishJobStatus.pending_publish
        job.last_error = None
        if gallery_image:
            gallery_image.is_used = True
            gallery_image.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()

        logger.info("Discussion: job %d rendered → %s (%d bytes)", job_id, filename, len(png_bytes))

        from app.services.fb_share.group_jobs import is_group_only
        if fanpage.discussion_publish_mode == PublishMode.auto or is_group_only(db, job.id):
            from app.tasks.publisher import publish_job
            publish_job.delay(job.id)

    except Exception as exc:
        from celery.exceptions import Retry, MaxRetriesExceededError
        if isinstance(exc, (Retry, MaxRetriesExceededError)):
            raise
        db.rollback()
        logger.error("Discussion: job %d render failed: %s", job_id, exc, exc_info=True)
        try:
            from app.models.publish_jobs import PublishJob, PublishJobStatus
            job = db.query(PublishJob).filter_by(id=job_id).first()
            if job and job.status == PublishJobStatus.rendering:
                job.status = PublishJobStatus.pending_design
                db.commit()
        except Exception:
            db.rollback()
        raise self.retry(exc=exc, countdown=180)
    finally:
        _release_queued_lock(job_id)
        db.close()


def pinterest_queue(wants_restore) -> str:
    """AI image edits go to the visual worker; plain photos and cards stay on the default queue."""
    return "visual" if wants_restore else "celery"


def _post_pinterest_photo(db, job, fanpage, gallery_image, reason: str) -> None:
    """Post the (already-upscaled, see image_downloader._fetch_and_store) photo as it is: no crop, no overlay.

    Brands can have Codex make the photo clearer first and get a long article as post text; when either does not
    work out the post keeps the original photo or its short caption.
    """
    from app.models.publish_jobs import PublishJobStatus
    from app.models.target_fanpages import PublishMode
    from app.services.fb_share.group_jobs import is_group_only
    from app.services.fanpage_caption import caption_settings
    from app.services.photo_restore import restore_photo
    from app.services.pinterest_article import article_language, with_hashtags_of, write_article

    job_id, fanpage_id = job.id, fanpage.id
    photo_path, photo_url, photo_id = gallery_image.local_path, gallery_image.public_url, gallery_image.id
    title, description, caption = job.design_title or "", job.design_caption or "", getattr(job, "ai_generated_caption", None) or ""
    wants_restore = bool(getattr(fanpage, "pinterest_ai_restore", False))
    # A caption that is already long was written earlier (a retry) or by hand.
    wants_article = bool(getattr(fanpage, "pinterest_long_article", False)) and len(caption) < _SHORT_PIN_CAPTION_MAX
    niche = (getattr(fanpage, "mode2_gallery_niches", None) or [None])[0] or fanpage.name
    language = (
        article_language(caption_settings(fanpage).language, getattr(fanpage, "target_country", None)) if wants_article else ""
    )
    release_read_tx(db)

    article = restored_path = engine_note = None
    if wants_article:
        article = write_article(
            title=title, description=description, niche=niche, language=language, fanpage_id=fanpage_id,
        )
    if wants_restore:
        restored_path, problem = restore_photo(
            db, photo_path, fanpage_id=fanpage_id, out_dir=Path(settings.storage_base_path) / "designs",
        )
        engine_note = f"Original photo: {problem[:150]}" if problem else "Codex made the original photo clearer"

    job.design_image_path = restored_path or photo_path
    job.design_image_url = (
        f"{settings.storage_base_url.rstrip('/')}/designs/{Path(restored_path).name}" if restored_path else photo_url
    )
    if article:
        job.ai_generated_caption = with_hashtags_of(article, caption)
    job.design_template_id = None
    job.last_image_marker = f"gallery:{photo_id}"
    job.design_engine = "codex" if restored_path else ("original" if wants_restore else "template")
    job.design_engine_note = engine_note
    job.status = PublishJobStatus.pending_publish
    job.last_error = None
    gallery_image.is_used = True
    gallery_image.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    logger.info("Pinterest: job %d posted directly (%s; photo: %s; article: %s)",
                job_id, reason, engine_note or "as it is", "yes" if article else "no")
    if fanpage.pinterest_publish_mode == PublishMode.auto or is_group_only(db, job_id):
        from app.tasks.publisher import publish_job
        publish_job.delay(job_id)


@celery_app.task(name="app.tasks.design_renderer.render_pinterest", bind=True, max_retries=2)
def render_pinterest(self, job_id: int):
    """Render a Mode 5 Pinterest card: the exact photo a consumed
    PinterestContentIdea was bound to (job.source_gallery_image_id) — no
    article, no photo search, unlike render_design/render_discussion.
    job.design_title/design_caption carry the idea's own title/description
    verbatim (see app/tasks/pinterest.py's _create_one) — no separate AI
    copywriting step, per the user's own flow: the idea's text IS the post's
    text. No dedicated Mode 5 template — reuses the Quote/News pools,
    picking between them per idea by whether the bound photo has a
    detected face (quote = has a face, news = doesn't). Every text field is
    sent in the render payload regardless of which ones that template
    actually defines (each is a no-op in the renderer when absent)."""
    db = SessionLocal()
    try:
        from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
        from app.models.target_fanpages import TargetFanpage, PublishMode
        from app.models.gallery import GalleryImage

        claimed = (
            db.query(PublishJob)
            .filter(
                PublishJob.id == job_id,
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.pinterest_content,
            )
            .update({"status": PublishJobStatus.rendering}, synchronize_session=False)
        )
        db.commit()
        if not claimed:
            return

        job = db.query(PublishJob).filter_by(id=job_id).first()
        fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
        gallery_image = (
            db.query(GalleryImage).filter_by(id=job.source_gallery_image_id).first()
            if job.source_gallery_image_id else None
        )
        if not fanpage or not gallery_image or not gallery_image.local_path or not os.path.exists(gallery_image.local_path):
            job.status = PublishJobStatus.pending_design
            job.last_error = "fanpage or source photo missing"
            db.commit()
            return

        from app.services.design_images import (
            resolve_template, prepare_design_images, focus_points_for, watermark_datauri,
            _safe_face_cy_ceiling, fix_unsafe_single_photo_face, photo_crops_well,
            _dominant_face_bbox,
        )

        image_bytes = Path(gallery_image.local_path).read_bytes()

        # The brand can ask for every Pinterest photo to be posted without a template.
        if getattr(fanpage, "pinterest_post_direct", False):
            _post_pinterest_photo(db, job, fanpage, gallery_image, "brand posts photos directly")
            return

        # No dedicated Mode 5 template setting — reuses the same Quote/News
        # pools Mode 2/3 already have, per the user's own call ("bisa
        # memilih template news atau quote, tergantung jenis kontennya").
        # A detected face reads as a quote-style portrait (name/badge
        # treatment); no face reads as a news-style scene (headline over
        # the full photo) — same signal photo_crops_well/
        # pick the category instead of gating a crop-time fix.
        from app.services.pinterest_classifier import classify_pinterest_content
        category = classify_pinterest_content(job.design_title, job.design_subtitle)
        template = resolve_template(db, category, fanpage=fanpage, job_template_id=job.design_template_id)
        if not template or not template.template_json:
            job.status = PublishJobStatus.pending_design
            job.last_error = f"no {category} template configured — create one in Template Designer"
            db.commit()
            logger.warning("Pinterest: job %d has no usable template", job_id)
            return

        # A photo that doesn't crop well onto this template (landscape, no
        # detected face — see photo_crops_well's docstring for why no
        # automatic fix was kept for that case) skips the template
        # entirely and posts directly. Per the user's own call for Mode 5:
        # don't force a bad crop onto a photo that was never going to fit.
        if not photo_crops_well(image_bytes, template.canvas_width, template.canvas_height):
            _post_pinterest_photo(db, job, fanpage, gallery_image, "photo doesn't crop well")
            return

        image_src = f"data:image/jpeg;base64,{base64.b64encode(image_bytes).decode()}"
        niche = (fanpage.mode2_gallery_niches or [None])[0] or fanpage.name

        template_json, image_srcs = prepare_design_images(
            db, template.template_json, template.canvas_width,
            job.design_title or "", niche, image_src,
            main_path=gallery_image.local_path, smart=False, expand=bool(fanpage.design_expand),
        )

        # Single photo only (smart=False never splits) — same face-safety
        # pass render_design/render_discussion apply, see their identical
        # blocks for why fix_unsafe_single_photo_face is needed alongside
        # the ceiling alone.
        safe_cy_ceiling = _safe_face_cy_ceiling(template_json, template.canvas_height)
        if image_srcs and image_srcs[0]:
            try:
                main_bytes = base64.b64decode(image_srcs[0].split(",", 1)[1])
                fixed = fix_unsafe_single_photo_face(
                    main_bytes, template.canvas_width, template.canvas_height, safe_cy_ceiling,
                )
                if fixed:
                    image_srcs[0] = fixed
            except Exception as exc:
                logger.warning("Pinterest: fix_unsafe_single_photo_face failed for job %d: %s", job_id, exc)
        focus_points = focus_points_for(image_srcs, for_split=False, safe_cy_ceiling=safe_cy_ceiling)

        # No render-style branch: the renderer only touches a
        # title/subtitle/caption/label slot when the template actually
        # defines that placeholderRole (a no-op otherwise, confirmed in
        # renderer/inject.js — each block is gated on `objectFound &&
        # value`), so sending all of them is safe regardless of which
        # roles this one dedicated Pinterest template happens to use.
        #
        # label intentionally omitted (2026-09-05, user request): Pinterest
        # has no dedicated template of its own — it reuses the News/Quote
        # pools (see classify_pinterest_content above), several of which
        # carry a label/labelBadge pill meant to say "NEWS"/"DISCUSSION".
        # This render used to hardcode "SPOTLIGHT" into that same slot
        # since Mode 5 was first built; inject.js hides the label AND its
        # badge together when no label value is sent (see its
        # `if (labelObj && label) ... else labelObj.set({visible:false})`
        # branch), so leaving this out cleanly removes the badge/pill from
        # Pinterest cards instead of showing a label that was never
        # actually about the reused template's own News/Discussion framing.
        d_title = clean_title_for_render(job.design_title or "")
        template_json = fit_text(clear_template_text_objects(template_json), d_title)
        payload = {
            "template_json": template_json,
            "width": template.canvas_width,
            "height": template.canvas_height,
            "title": d_title,
            "subtitle": "",
            "caption": job.design_caption or "",
            "watermark": fanpage.watermark_text or "",
            "watermark_image": watermark_datauri(fanpage),
            **logo_fields(fanpage, (), 0, 0, None, avoid_heads=False),
            "image_srcs": image_srcs,
            "focus_points": focus_points,
            "image_zooms": None,
            "scale": settings.design_render_scale,
            "accent": fanpage.accent_color,
            "look": brand_look(fanpage, template_json),
        }

        release_read_tx(db)
        resp = httpx.post(f"{settings.renderer_url.rstrip('/')}/render", json=payload, timeout=_RENDER_TIMEOUT)
        resp.raise_for_status()
        png_bytes = resp.content

        designs_dir = Path(settings.storage_base_path) / "designs"
        designs_dir.mkdir(parents=True, exist_ok=True)
        filename = f"job_{job.id}_{uuid.uuid4().hex[:8]}.png"
        (designs_dir / filename).write_bytes(png_bytes)

        job.design_image_path = str(designs_dir / filename)
        job.design_image_url = f"{settings.storage_base_url.rstrip('/')}/designs/{filename}"
        job.design_template_id = template.id
        job.last_image_marker = f"gallery:{gallery_image.id}"
        job.design_engine = "template"
        job.design_engine_note = None
        job.status = PublishJobStatus.pending_publish
        job.last_error = None
        if gallery_image:
            gallery_image.is_used = True
            gallery_image.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()

        logger.info("Pinterest: job %d rendered → %s (%d bytes)", job_id, filename, len(png_bytes))

        from app.services.fb_share.group_jobs import is_group_only
        if fanpage.pinterest_publish_mode == PublishMode.auto or is_group_only(db, job.id):
            from app.tasks.publisher import publish_job
            publish_job.delay(job.id)

    except Exception as exc:
        from celery.exceptions import Retry, MaxRetriesExceededError
        if isinstance(exc, (Retry, MaxRetriesExceededError)):
            raise
        db.rollback()
        logger.error("Pinterest: job %d render failed: %s", job_id, exc, exc_info=True)
        try:
            from app.models.publish_jobs import PublishJob, PublishJobStatus
            job = db.query(PublishJob).filter_by(id=job_id).first()
            if job and job.status == PublishJobStatus.rendering:
                job.status = PublishJobStatus.pending_design
                db.commit()
        except Exception:
            db.rollback()
        raise self.retry(exc=exc, countdown=180)
    finally:
        db.close()


def _badge_percent(fanpage) -> int:
    """news_badge_percent as an int 0-100; anything else (missing, None, a mock) counts as 100 (always a badge)."""
    value = getattr(fanpage, "news_badge_percent", None)
    if isinstance(value, bool) or not isinstance(value, int):
        return 100
    return max(0, min(100, value))


def _is_badge_selected(job_id: int | None, percent: int) -> bool:
    if job_id is None:
        return True
    if percent >= 100:
        return True
    if percent <= 0:
        return False
    slot = int(hashlib.sha1(f"badge:{job_id}".encode()).hexdigest(), 16) % 100
    return slot < percent


def _news_badge_text(fanpage, breaking: bool = False, job_id: int | None = None) -> str:
    """The small pill badge above a News template's headline (e.g. "F1
    NEWS" or "BREAKING")."""
    if not _is_badge_selected(job_id, _badge_percent(fanpage)):
        return ""
    breaking_enabled = getattr(fanpage, "badge_breaking_enabled", None) is not False
    if breaking and breaking_enabled:
        return "BREAKING"
    if getattr(fanpage, "mode2_badge_text", None):
        return fanpage.mode2_badge_text
    if getattr(fanpage, "mode2_gallery_niches", None):
        return f"{fanpage.mode2_gallery_niches[0]} NEWS"
    return ""


def _discussion_badge_text(fanpage, label: str | None = None) -> str:
    """The label badge on a Discussion template ("DISCUSSION" or "HOT TAKE"),
    or empty string when badge_discussion_enabled is False."""
    if getattr(fanpage, "badge_discussion_enabled", None) is False:
        return ""
    return label or "DISCUSSION"


def badge_label_for(
    fanpage, *, kind: str, label: str = "", breaking: bool = False, job_id: int | None = None
) -> str:
    """Resolve card badge label for a fanpage by kind ('news' or 'discussion')."""
    if kind == "news":
        return _news_badge_text(fanpage, breaking=breaking, job_id=job_id)
    if kind in ("discussion", "hot_take"):
        return _discussion_badge_text(fanpage, label)
    return label


def _facebook_photo_category(db, job) -> str:
    """news | quote | discussion — the category _consume_one pinned via
    job.design_template_id, else inferred from the fields it filled (a
    discussion's subtitle is its label, a quote's is the speaker)."""
    from app.models.design_templates import DesignTemplate

    if job.design_template_id:
        tpl = db.query(DesignTemplate).filter_by(id=job.design_template_id).first()
        if tpl and tpl.category in ("news", "quote", "discussion"):
            return tpl.category
    if (job.design_subtitle or "").upper() in _FB_DISCUSSION_LABELS:
        return "discussion"
    return "quote" if job.design_subtitle else "news"


def _facebook_photo_grounding(category: str, job) -> str:
    """Card text with the subject's name spliced in, for photo sourcing: a
    quote's title is the bare quote (the name lives in the speaker badge),
    a discussion's subject lives in design_caption — without the name the
    subject extraction guesses (see render_design's subject_title note)."""
    title = job.design_title or ""
    name = job.design_subtitle if category == "quote" else job.design_caption if category == "discussion" else None
    return f"{name.strip()}: {title}" if name and name.strip() else title


def _select_facebook_photo_image(db, job, category: str, niche: str, exclude_marker: str | None):
    """A clean photo for a recreated Mode 6 card — never the source page's
    graphic. Subject photo first (fresh gallery → fresh Getty → stale
    gallery, see source_news_main); news/discussion then fall back to a
    vision-verified topic search. A quote card must show its speaker, so it
    gets no topic fallback. Returns (datauri, GalleryImage|None, marker) or
    (None, None, None)."""
    from app.models.gallery import GalleryImage
    from app.services.design_images import source_news_main, fetch_topic_datauri

    excluded_path = None
    if exclude_marker and exclude_marker.startswith("gallery:"):
        excluded_path = (
            db.query(GalleryImage.local_path).filter_by(id=int(exclude_marker.split(":", 1)[1])).scalar()
        )

    grounding = _facebook_photo_grounding(category, job)
    try:
        release_read_tx(db)
        src, path = source_news_main(db, grounding, niche, exclude_paths={excluded_path} if excluded_path else None)
        if src:
            gi = db.query(GalleryImage).filter_by(local_path=path).first() if path else None
            return src, gi, (f"gallery:{gi.id}" if gi else "search")
    except Exception as exc:
        logger.warning("Facebook photo: subject-photo lookup failed for job %d: %s", job.id, exc)

    if category == "quote":
        return None, None, None
    try:
        release_read_tx(db)
        uri = fetch_topic_datauri(grounding, niche)
        if uri:
            return uri, None, "search"
    except Exception as exc:
        logger.warning("Facebook photo: topic-photo search failed for job %d: %s", job.id, exc)
    return None, None, None


def _pick_fitting_facebook_photo(db, job, template, category: str, niche: str):
    """Up to 3 candidates through the same face-fits + quality gate
    render_design uses, each retry excluding the last rejected photo."""
    from app.services.design_images import _safe_face_cy_ceiling, single_photo_face_fits

    safe_cy_ceiling = _safe_face_cy_ceiling(template.template_json, template.canvas_height)
    exclude_marker = job.last_image_marker
    for _attempt in range(3):
        src, gi, marker = _select_facebook_photo_image(db, job, category, niche, exclude_marker)
        if not src:
            return None, None, None
        try:
            fits = single_photo_face_fits(
                base64.b64decode(src.split(",", 1)[1]),
                template.canvas_width, template.canvas_height, safe_cy_ceiling,
            )
        except Exception:
            fits = True  # can't decode to check — don't block over a hiccup
        if fits:
            return src, gi, marker
        logger.info("Facebook photo: job %d rejected candidate %s — failed the face-fit/quality gate", job.id, marker)
        exclude_marker = marker
    return None, None, None


def _render_facebook_direct(db, job, fanpage, idea, prompt=None):
    from app.models.publish_jobs import PublishJobStatus
    from app.models.target_fanpages import PublishMode
    from app.services.ig_photo_edit import clean_jpeg, edit_ig_photo
    from app.services.qa_toggles import qa_enabled
    from app.services.visual_engine import VisualEngineDeferred

    from app.services import ai_image_reuse

    result = None
    reusable = None
    reuse_key = None
    qa_on = qa_enabled(fanpage, "facebook")
    if prompt:
        source_key = ai_image_reuse.facebook_source_key(db, job)
        if source_key:
            reuse_key = dict(source_key=source_key, format_key="fb_edit", prompt_text=prompt)
            # Edit once: a sibling (brand / lane / same profile) already edited this photo the same way.
            reusable = ai_image_reuse.find_reusable(db, job, qa_required=qa_on, **reuse_key)
        if reusable:
            try:
                result = {"ok": True, "image_path": ai_image_reuse.copy_reused(reusable.path, job),
                          "engine": reusable.record.get("engine"), "reason": ""}
            except OSError as exc:
                logger.warning("Facebook photo: job %s could not reuse job %s image: %s", job.id, reusable.job_id, exc)
                reusable = None
        if not reusable:
            try:
                photo_path = idea.image_local_path
                fanpage_id = fanpage.id
                subject = _name_badge(idea.design_subtitle)
                release_read_tx(db)
                result = edit_ig_photo(
                    db, photo_path=photo_path, owner_prompt=prompt,
                    fanpage_id=fanpage_id, subject=subject,
                    qa_enabled=qa_on,
                )
            except VisualEngineDeferred as exc:
                _defer_job(db, job, exc)
                return
    if result and result["ok"] and result["image_path"]:
        path = result["image_path"]
        job.design_engine = result["engine"]
        job.design_engine_note = "ChatGPT edit of the original Facebook photo (custom prompt)"
        if reusable:
            job.design_engine_note = ai_image_reuse.reused_note(job.design_engine_note, reusable.job_id)
        if reuse_key:
            ai_image_reuse.remember(job, path, engine=result["engine"],
                                    qa_checked=qa_on or bool(reusable and reusable.record.get("qa_checked")),
                                    reused_from=reusable, **reuse_key)
    else:
        designs = Path(settings.storage_base_path) / "designs"
        designs.mkdir(parents=True, exist_ok=True)
        path = clean_jpeg(
            idea.image_local_path,
            str(designs / f"job_{job.id}_fb_original_{uuid.uuid4().hex[:8]}.jpg"), size=None,
        )
        job.design_engine = "original"
        reason = (result["reason"] or "empty output") if result else None
        job.design_engine_note = (
            f"ChatGPT edit failed ({reason[:120]}) -> original photo"
            if result else "Repost of the original Facebook photo"
        )
    job.design_image_path = path
    job.design_image_url = f"{settings.storage_base_url.rstrip('/')}/designs/{Path(path).name}"
    job.status = PublishJobStatus.pending_publish
    job.last_error = None
    db.commit()
    from app.services.fb_share.group_jobs import is_group_only
    if fanpage.facebook_photo_publish_mode == PublishMode.auto or is_group_only(db, job.id):
        from app.tasks.publisher import publish_job
        publish_job.delay(job.id)


@celery_app.task(name="app.tasks.design_renderer.render_facebook_photo", bind=True, max_retries=2)
def render_facebook_photo(self, job_id: int):
    """Render Mode 6 using the source's direct-photo or template format."""
    db = SessionLocal()
    try:
        from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
        from app.models.target_fanpages import TargetFanpage, PublishMode

        claimed = (
            db.query(PublishJob)
            .filter(
                PublishJob.id == job_id,
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.facebook_recreate,
            )
            .update({"status": PublishJobStatus.rendering, "design_not_before": None}, synchronize_session=False)
        )
        db.commit()
        if not claimed:
            return

        job = db.query(PublishJob).filter_by(id=job_id).first()
        if job.design_not_before is not None:
            job.design_not_before = None
            db.commit()
        fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first()
        if not fanpage:
            job.status = PublishJobStatus.pending_design
            job.last_error = "fanpage missing"
            db.commit()
            return

        from app.models.facebook_photo_ideas import FacebookPhotoIdea
        from app.models.facebook_photo_sources import FacebookPhotoSource
        from app.services.fb_source_format import format_of

        idea = None
        if job.source_gallery_image_id is not None:
            idea = (
                db.query(FacebookPhotoIdea)
                .filter_by(gallery_image_id=job.source_gallery_image_id, fanpage_id=job.fanpage_id)
                .order_by(FacebookPhotoIdea.created_at.desc(), FacebookPhotoIdea.id.desc())
                .first()
            )
        source = db.query(FacebookPhotoSource).filter_by(id=idea.source_id).first() if idea and idea.source_id else None
        fmt = format_of(source)
        prompt = (source.chatgpt_edit_prompt or "").strip() if source else ""
        direct = fmt == "repost" or (fmt == "chatgpt" and prompt)
        original_missing = False
        if direct:
            if idea and idea.image_local_path and Path(idea.image_local_path).is_file():
                _render_facebook_direct(db, job, fanpage, idea, prompt=source.chatgpt_edit_prompt if fmt == "chatgpt" else None)
                return
            original_missing = True
            job.design_engine_note = "original photo missing"
        if idea is not None and idea.category == "photo":
            job.status = PublishJobStatus.pending_design
            job.last_error = (
                "original photo missing" if original_missing
                else "plain photo needs a repost or ChatGPT-edit source"
            )
            db.commit()
            logger.warning("Facebook photo: job %d is a plain photo without a direct source/original", job_id)
            return
        speaker_enabled = fmt == "chatgpt" and not prompt
        article = None
        if speaker_enabled and job.source_article_id:
            from app.models.scraped_articles import ScrapedArticle
            article = db.query(ScrapedArticle).filter_by(id=job.source_article_id).first()

        from app.services.design_images import (
            resolve_template, prepare_design_images, focus_points_for, watermark_datauri,
            align_split_focus_points, find_role_object, _safe_face_cy_ceiling,
            fix_unsafe_single_photo_face,
        )

        category = _facebook_photo_category(db, job)
        template = resolve_template(db, category, fanpage=fanpage, job_template_id=job.design_template_id)
        if (not template or not template.template_json) and category != "news":
            # Same graceful fallback as render_discussion: no quote/discussion
            # template anywhere → the card still goes out on the News layout.
            template = resolve_template(db, "news", fanpage=fanpage)
        if not template or not template.template_json:
            job.status = PublishJobStatus.pending_design
            job.last_error = f"no {category} or news template configured — create one in Template Designer"
            db.commit()
            logger.warning("Facebook photo: job %d has no usable template", job_id)
            return

        niche = (fanpage.mode2_gallery_niches or [None])[0] or fanpage.name
        speaker_gallery_images = []
        from app.services.visual_engine import VisualEngineDeferred
        try:
            speaker_design = None
            if speaker_enabled:
                release_read_tx(db)
                speaker_design = _maybe_compose_speaker_design(db, fanpage, job, article, mode="facebook", force=True)
        except VisualEngineDeferred as exc:
            _defer_job(db, job, exc)
            return
        if speaker_design:
            speaker_gallery_images = getattr(speaker_design, "used_gallery_images", [])
            image_src, gallery_image, image_marker = (
                f"data:image/png;base64,{base64.b64encode(speaker_design).decode()}",
                None,
                "speaker_design",
            )
        else:
            release_read_tx(db)
            image_src, gallery_image, image_marker = _pick_fitting_facebook_photo(db, job, template, category, niche)
        if not image_src:
            job.status = PublishJobStatus.pending_design
            job.last_error = f"needs manual image — no clean {category} photo found for this card"
            db.commit()
            logger.warning("Facebook photo: job %d needs a manual image", job_id)
            return

        tpl_json = template.template_json
        canvas_w = template.canvas_width
        canvas_h = template.canvas_height
        grounding = _facebook_photo_grounding(category, job)
        main_path = gallery_image.local_path if gallery_image else None
        expand = bool(fanpage.design_expand)
        release_read_tx(db)

        template_json, image_srcs = prepare_design_images(
            db, tpl_json, canvas_w,
            grounding, niche, image_src,
            main_path=main_path,
            expand=expand,
            smart=False if image_marker == "speaker_design" else True,
        )
        image_zooms = template_json.pop("_splitImageZooms", None)

        image_2_slot = find_role_object(template_json, "image_2")
        is_split = (
            image_2_slot is not None and image_2_slot.get("type") == "rect"
            and len(image_srcs) >= 2 and image_srcs[0] and image_srcs[1]
        )
        safe_cy_ceiling = _safe_face_cy_ceiling(template_json, canvas_h)
        # See render_design's identical block (zero cover-fit vertical slack
        # on a landscape photo — the ceiling alone can't be honored).
        ai_image = image_marker == "speaker_design"
        if not is_split and not ai_image and image_srcs and image_srcs[0]:
            try:
                main_bytes = base64.b64decode(image_srcs[0].split(",", 1)[1])
                fixed = fix_unsafe_single_photo_face(
                    main_bytes, canvas_w, canvas_h, safe_cy_ceiling,
                )
                if fixed:
                    image_srcs[0] = fixed
            except Exception as exc:
                logger.warning("Facebook photo: fix_unsafe_single_photo_face failed for job %d: %s", job_id, exc)
        focus_points = focus_points_for(image_srcs, for_split=False, safe_cy_ceiling=safe_cy_ceiling, keep_top=ai_image)
        if is_split:
            focus_points = align_split_focus_points(focus_points)

        # Field contract per category: a quote's speaker is the subtitle
        # (name badge); a discussion's subtitle is its label and its caption
        # is the subject (used for the photo only, never rendered); the News
        # pill badge only on news cards.
        if category == "discussion":
            subtitle, label = "", _discussion_badge_text(fanpage, job.design_subtitle)
        elif category == "quote":
            subtitle, label = job.design_subtitle or "", ""
        else:
            subtitle, label = "", _news_badge_text(
                fanpage,
                breaking=getattr(job, "is_breaking", False),
                job_id=getattr(job, "id", None),
            )

        d_title = clean_title_for_render(job.design_title or "")
        template_json = fit_text(clear_template_text_objects(template_json), d_title)
        logo = watermark_datauri(fanpage)
        sub_text, cap_text = _speaker_line_fields(template_json, subtitle, "")
        payload = {
            "template_json": template_json,
            "width": canvas_w,
            "height": canvas_h,
            "title": d_title,
            "subtitle": sub_text,
            "caption": cap_text,
            "label": label,
            "watermark": fanpage.watermark_text or "",
            "watermark_image": logo,
            **logo_fields(fanpage, image_srcs, canvas_w, canvas_h, logo, avoid_heads=ai_image),
            "image_srcs": image_srcs,
            "focus_points": focus_points,
            "image_zooms": image_zooms,
            "scale": settings.design_render_scale,
            "accent": fanpage.accent_color,
            "look": brand_look(fanpage, template_json),
        }
        release_read_tx(db)
        resp = httpx.post(
            f"{settings.renderer_url.rstrip('/')}/render",
            json=payload,
            timeout=_RENDER_TIMEOUT,
        )
        resp.raise_for_status()
        png_bytes = resp.content

        designs_dir = Path(settings.storage_base_path) / "designs"
        designs_dir.mkdir(parents=True, exist_ok=True)
        filename = f"job_{job.id}_{uuid.uuid4().hex[:8]}.png"
        (designs_dir / filename).write_bytes(png_bytes)

        job.design_image_path = str(designs_dir / filename)
        job.design_image_url = f"{settings.storage_base_url.rstrip('/')}/designs/{filename}"
        job.design_template_id = template.id
        job.last_image_marker = image_marker
        if image_marker == "speaker_design":
            job.design_engine = getattr(speaker_design, "engine", None) or "codex"
            note = getattr(speaker_design, "engine_note", "") or None
            job.design_engine_note = note[:200] if note else None
        else:
            job.design_engine = "template"
            job.design_engine_note = (
                "AI image failed → template"
                if speaker_enabled
                else None
            )
        if original_missing:
            job.design_engine_note = "; ".join(filter(None, [job.design_engine_note, "original photo missing"]))[:200]
        job.status = PublishJobStatus.pending_publish
        job.last_error = None
        if gallery_image:
            gallery_image.is_used = True
            gallery_image.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        for s_gi in speaker_gallery_images:
            s_gi.is_used = True
            s_gi.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()

        logger.info(
            "Facebook photo: job %d (%s) rendered → %s (%d bytes)", job_id, category, filename, len(png_bytes),
        )

        from app.services.fb_share.group_jobs import is_group_only
        if fanpage.facebook_photo_publish_mode == PublishMode.auto or is_group_only(db, job.id):
            from app.tasks.publisher import publish_job
            publish_job.delay(job.id)

    except SoftTimeLimitExceeded:
        db.rollback()
        try:
            from app.models.publish_jobs import PublishJob, PublishJobStatus
            job = db.query(PublishJob).filter_by(id=job_id).first()
            if job and job.status == PublishJobStatus.rendering:
                job.status = PublishJobStatus.pending_design
                job.last_error = "time limit"
                db.commit()
        except Exception:
            db.rollback()
        raise
    except Exception as exc:
        from celery.exceptions import Retry, MaxRetriesExceededError
        if isinstance(exc, (Retry, MaxRetriesExceededError)):
            raise
        db.rollback()
        logger.error("Facebook photo: job %d render failed: %s", job_id, exc, exc_info=True)
        try:
            from app.models.publish_jobs import PublishJob, PublishJobStatus
            job = db.query(PublishJob).filter_by(id=job_id).first()
            if job and job.status == PublishJobStatus.rendering:
                job.status = PublishJobStatus.pending_design
                db.commit()
        except Exception:
            db.rollback()
        raise self.retry(exc=exc, countdown=180)
    finally:
        _release_queued_lock(job_id)
        db.close()


# How long a job that already failed with "needs manual image" sits out
# before this sweep will retry it automatically again. Without this, a
# subject with no findable photo (select_image_for_job /
# render_discussion both just set status back to pending_design — see
# their "needs a manual image" branches) never leaves this query's result
# set, so every ~2min tick re-ran the full (expensive, paid Getty/gallery
# search) photo lookup for the exact same doomed-to-fail job forever —
# found 2026-08-20 via 9 "Fight Today" discussion jobs stuck retrying in a
# loop, each attempt burning real web/fetch spend for zero progress and
# crowding the shared 10-per-sweep slot budget other fanpages' genuinely
# new jobs need. A human can still jump the cooldown any time via "Open in
# Designer" in the Queue, which attaches a photo directly.
_NEEDS_MANUAL_IMAGE_RETRY_COOLDOWN_HOURS = 6
PHOTO_CHECK_MAX_RETRIES = 2
PHOTO_CHECK_RETRY_MINUTES = 10


def _defer_job(db, job, exc) -> None:
    """Wait until exc.until before rendering again. Back to pending_design;
    render_pending_designs dispatches it again after design_not_before. Does not use a Celery retry."""
    from app.models.publish_jobs import PublishJobStatus
    job.status = PublishJobStatus.pending_design
    job.design_not_before = exc.until.astimezone(timezone.utc).replace(tzinfo=None)
    job.last_error = f"AI image deferred until {exc.until.isoformat()} ({exc.reason})"
    db.commit()


# Longer Pinterest captions are articles already.
_SHORT_PIN_CAPTION_MAX = 900

_INTERRUPTED_RENDER_ERROR = "Recovered from a stuck 'rendering' state (likely an interrupted worker) — retried automatically."


@celery_app.task(name="app.tasks.design_renderer.render_pending_designs")
def render_pending_designs():
    """Sweep: auto-render pending_design jobs for fanpages in auto mode."""
    db = SessionLocal()
    try:
        from datetime import datetime, timedelta, timezone

        from sqlalchemy import and_, or_

        from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
        from app.models.target_fanpages import TargetFanpage, PublishMode

        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        stale_cutoff = now_naive - timedelta(hours=NEWS_STALE_HOURS)
        retry_cutoff = now_naive - timedelta(
            hours=_NEEDS_MANUAL_IMAGE_RETRY_COOLDOWN_HOURS
        )
        not_deferred = or_(
            PublishJob.design_not_before.is_(None),
            PublishJob.design_not_before <= now_naive,
        )
        # A job stuck on "needs manual image" only re-qualifies once its
        # last attempt is older than the cooldown; anything else (a job
        # that's never been attempted, or failed for some other reason)
        # is untouched by this and still picked up every sweep as before.
        not_stuck_on_missing_image = or_(
            PublishJob.last_error.is_(None),
            ~PublishJob.last_error.ilike("needs manual image%"),
            PublishJob.updated_at < retry_cutoff,
        )

        from app.services.fb_share.group_jobs import group_publish_job_ids
        # No stale news for groups either (owner rule): marked group jobs are skipped here like
        # Page jobs, whatever the lane's publish mode. They keep every other Page bypass below.
        stale_jobs = (
            db.query(PublishJob)
            .join(TargetFanpage, TargetFanpage.id == PublishJob.fanpage_id)
            .filter(
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.news_content,
                or_(
                    TargetFanpage.mode2_publish_mode == PublishMode.auto,
                    PublishJob.id.in_(group_publish_job_ids()),
                ),
                PublishJob.created_at < stale_cutoff,
            )
            .all()
        )
        if stale_jobs:
            for sj in stale_jobs:
                sj.status = PublishJobStatus.skipped
                sj.last_error = "stale: news older than 24 h, not rendered"
            db.commit()
            logger.info("Marked %d stale news jobs as skipped (older than %dh)", len(stale_jobs), NEWS_STALE_HOURS)

        from app.services.visual_fair_queue import visual_news_fanpage_ids
        visual_ids = visual_news_fanpage_ids(db)

        # Group renders use the normal engine queue, without Page fairness counters or JIT claims.
        group_jobs = db.query(PublishJob).filter(
            PublishJob.status == PublishJobStatus.pending_design,
            PublishJob.content_type == ContentType.news_content,
            PublishJob.id.in_(group_publish_job_ids()),
            PublishJob.created_at >= stale_cutoff,
            not_stuck_on_missing_image, not_deferred,
        ).limit(10).all()
        from app.services.engine_router import render_queue_for
        for group_job in group_jobs:
            if not _acquire_queued_lock(group_job.id):
                continue
            fp = db.query(TargetFanpage).filter_by(id=group_job.fanpage_id).first()
            queue = render_queue_for(db, fp, "news") if fp else None
            if queue:
                render_design.apply_async(args=[group_job.id], queue=queue, expires=1800)
            else:
                render_design.delay(group_job.id)

        jobs_filter = [
            PublishJob.status == PublishJobStatus.pending_design,
            PublishJob.content_type == ContentType.news_content,
            TargetFanpage.mode2_publish_mode == PublishMode.auto,
            PublishJob.created_at >= stale_cutoff,
            PublishJob.id.notin_(group_publish_job_ids()),
            not_stuck_on_missing_image,
            not_deferred,
        ]
        if visual_ids:
            jobs_filter.append(~PublishJob.fanpage_id.in_(visual_ids))

        jobs = (
            db.query(PublishJob.id)
            .join(TargetFanpage, TargetFanpage.id == PublishJob.fanpage_id)
            .filter(*jobs_filter)
            .limit(10)
            .all()
        )
        from app.services.engine_router import render_queue_for

        for (job_id,) in jobs:
            if not _acquire_queued_lock(job_id):
                continue
            job = db.query(PublishJob).filter_by(id=job_id).first()
            fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first() if job else None
            q = render_queue_for(db, fanpage, "news") if fanpage else None
            if q:
                render_design.apply_async(args=[job_id], queue=q, expires=1800)
            else:
                render_design.delay(job_id)

        # Mode 4 discussion cards: always auto-render regardless of publish
        # mode — unlike news_content, discussion has no manual Designer-canvas
        # path (design-payload/design-image don't support it), so this sweep
        # is the only way a card ever gets its image. render_discussion itself
        # gates auto-*publish* on discussion_publish_mode; manual_review
        # fanpages get the rendered card parked in pending_publish for a human
        # to approve in the Queue instead of never rendering at all.
        djobs = (
            db.query(PublishJob.id)
            .join(TargetFanpage, TargetFanpage.id == PublishJob.fanpage_id)
            .filter(
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.discussion,
                not_stuck_on_missing_image,
            )
            .limit(10)
            .all()
        )
        for (job_id,) in djobs:
            if not _acquire_queued_lock(job_id):
                continue
            render_discussion.delay(job_id)

        # Mode 5 Pinterest cards: same "always auto-render" reasoning as
        # discussion — no manual Designer-canvas path, render_pinterest
        # itself gates auto-*publish* on pinterest_publish_mode.
        pjobs = (
            db.query(PublishJob.id, TargetFanpage.pinterest_ai_restore)
            .join(TargetFanpage, TargetFanpage.id == PublishJob.fanpage_id)
            .filter(
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.pinterest_content,
                not_stuck_on_missing_image,
            )
            .limit(10)
            .all()
        )
        for job_id, wants_restore in pjobs:
            render_pinterest.apply_async(args=[job_id], queue=pinterest_queue(wants_restore))

        # Mode 6 Facebook-photo cards: same "always auto-render" reasoning as
        # Pinterest. _consume_one only dispatches the render itself when the
        # fanpage is auto, so without this a manual_review fanpage's jobs
        # would never get an image at all.
        fjobs = (
            db.query(PublishJob.id)
            .join(TargetFanpage, TargetFanpage.id == PublishJob.fanpage_id)
            .filter(
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.facebook_recreate,
                not_stuck_on_missing_image,
                not_deferred,
            )
            .limit(10)
            .all()
        )
        for (job_id,) in fjobs:
            if not _acquire_queued_lock(job_id):
                continue
            job = db.query(PublishJob).filter_by(id=job_id).first()
            fanpage = db.query(TargetFanpage).filter_by(id=job.fanpage_id).first() if job else None
            from app.services.fb_source_format import format_for_job, queue_override
            q = render_queue_for(
                db, fanpage, "facebook", visual_engine_override=queue_override(format_for_job(db, job), None),
            ) if fanpage else None
            if q:
                render_facebook_photo.apply_async(args=[job_id], queue=q, expires=1800)
            else:
                render_facebook_photo.delay(job_id)

        ijobs = (
            db.query(PublishJob.id)
            .filter(
                PublishJob.status == PublishJobStatus.pending_design,
                PublishJob.content_type == ContentType.ig_recreate,
                PublishJob.is_deleted.is_(False),
                or_(
                    PublishJob.design_not_before <= now_naive,
                    and_(
                        PublishJob.design_not_before.is_(None),
                        PublishJob.last_error == _INTERRUPTED_RENDER_ERROR,
                    ),
                ),
            )
            .order_by(PublishJob.updated_at, PublishJob.id)
            .limit(10)
            .all()
        )
        for (job_id,) in ijobs:
            if not _acquire_queued_lock(job_id):
                continue
            from app.tasks.ig_recreate import render_ig_recreate
            render_ig_recreate.apply_async((job_id,), queue="visual", expires=1800)

        if jobs or djobs or pjobs or fjobs or ijobs:
            logger.info(
                "Design sweep: dispatched %d news + %d discussion + %d pinterest + %d facebook-photo + %d ig-recreate renders",
                len(jobs), len(djobs), len(pjobs), len(fjobs), len(ijobs),
            )
    finally:
        db.close()


@celery_app.task(name="app.tasks.design_renderer.dispatch_fair_visual_news")
def dispatch_fair_visual_news():
    """Fair gpt-cli dispatch: one ChatGPT-routed news job at a time, least-served fan page first (owner 2026-10-20)."""
    from datetime import datetime, timezone
    from app.services.visual_fair_queue import (
        LAST_JOB_KEY,
        claim_page,
        mark_served,
        news_job_waiting,
        pick_next_news_job,
    )

    db = SessionLocal()
    try:
        r = _redis()
        if news_job_waiting(db, r):
            return "busy"
        now = datetime.now(timezone.utc)
        job = pick_next_news_job(db, r, now)
        if not job:
            return "idle"
        if not _acquire_queued_lock(job.id):
            return "locked"
        render_design.apply_async(args=[job.id], queue="visual", expires=1800)
        try:
            r.set(LAST_JOB_KEY, job.id, ex=1800)
        except Exception as exc:
            logger.warning("fair dispatch: could not record last job %s: %s", job.id, exc)
        mark_served(r, job.fanpage_id, now)
        lookahead = bool(getattr(job, "_lookahead", False))
        if not lookahead and getattr(job, "_jit_slot", None):
            claim_page(r, job.fanpage_id, job._jit_slot, now)
        return f"dispatched {job.id}" + (" lookahead" if lookahead else "")
    finally:
        db.close()


# Generous relative to the actual render pipeline: a single /render HTTP
# call times out at _RENDER_TIMEOUT=120s, but the FULL task (subject/photo
# search, several vision-verification calls) has been observed taking up
# to ~600s/10min for a genuinely slow one — long enough that this sweep
# never touches a render that's actually still in progress, short enough
# that a real orphan doesn't sit for days.
_STALE_RENDERING_MINUTES = 30


@celery_app.task(name="app.tasks.design_renderer.recover_stuck_renders")
def recover_stuck_renders():
    """Reset jobs stuck in 'rendering' for longer than any real render
    could legitimately take, back to 'pending_design' so the ordinary
    render_pending_designs sweep above picks them up again.

    render_design/render_discussion/render_pinterest's own except blocks
    already release a job back to pending_design when they catch a Python
    exception (a bad candidate photo, a renderer HTTP error, etc.) — but
    that cleanup code only runs if the TASK ITSELF gets a chance to run at
    all. A worker process getting killed mid-task (the ordinary case: a
    deploy's `docker compose up -d --remove-orphans` recreating the worker
    container while it's mid-render) leaves nothing to ever run that
    cleanup — the job is orphaned in 'rendering' forever, with no other
    recovery path anywhere in the codebase before this.

    Real incident, 2026-09-01: investigating a user report of unusually
    few published posts on a normal day led to finding 12 jobs stuck this
    way, the oldest from 2026-08-22 (over a week earlier) — this had
    apparently been happening silently for a while, one job at a time,
    with nothing to ever surface or fix it short of someone manually
    querying `status='rendering'` and noticing. This sweep exists so that
    investigation doesn't need to happen by hand again."""
    db = SessionLocal()
    try:
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import and_, or_

        from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
        from app.tasks.yt_clip_render import YT_RENDER_RECOVERY_AGE

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        cutoff = now - timedelta(minutes=_STALE_RENDERING_MINUTES)
        yt_cutoff = now - YT_RENDER_RECOVERY_AGE
        recovered = (
            db.query(PublishJob)
            .filter(
                PublishJob.status == PublishJobStatus.rendering,
                PublishJob.is_deleted.is_(False),
                or_(
                    and_(PublishJob.content_type != ContentType.youtube_clip, PublishJob.updated_at < cutoff),
                    and_(PublishJob.content_type == ContentType.youtube_clip, PublishJob.updated_at < yt_cutoff),
                ),
            )
            .update({
                PublishJob.status: PublishJobStatus.pending_design,
                PublishJob.last_error: _INTERRUPTED_RENDER_ERROR,
            }, synchronize_session=False)
        )
        if recovered:
            db.commit()
            logger.info("Recovery: reset %d stale rendering job(s) back to pending_design", recovered)
    finally:
        db.close()
