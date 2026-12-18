"""Mode 5 (Pinterest content source) — turns Pinterest pin candidates into
staged PinterestContentIdea rows (a title + description + a bound
GalleryImage), consumed FIFO by app/tasks/pinterest.py on the fanpage's own
pacing. See image_downloader.py's Mode 5 section for what each Pinterest URL
shape (profile/board/pin) actually returns.
"""

import logging
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from sqlalchemy.exc import IntegrityError

logger = logging.getLogger(__name__)

# A pin's downloaded resolution is whatever the CDN happens to serve at
# "originals" — smaller than a Getty editorial photo, so the usual 300x300
# gallery floor would reject too many genuinely usable pins.
_MIN_SIZE = (400, 400)
_CANDIDATES_PER_TICK = 3


def _existing_pinterest_urls(db) -> set[str]:
    from app.models.gallery import GalleryImage

    return {
        u for (u,) in
        db.query(GalleryImage.source_image_url).filter(GalleryImage.source_engine == "pinterest").all()
    }


_RECENT_TOPICS_LIMIT = 12


def _recent_pinterest_topics(db, fanpage) -> list[str]:
    """Recent Mode 5 subjects for this fanpage (published/queued job titles
    + whatever's still sitting pending in the idea queue) — passed as
    generate_pinterest_search_keyword's `avoid_keywords` so the AI-keyword
    path doesn't keep re-picking the same figure/car every tick.

    Real incident, 2026-08-31: a fanpage with an F1-golden-era persona
    prompt had its Mode 5 output dominated by Ayrton Senna (13 of 23 recent
    posts) because `avoid_keywords` existed on
    generate_pinterest_search_keyword but nothing here ever populated/passed
    it — each tick's AI call had zero memory of what the last tick already
    picked, so it kept converging on the most iconic answer for the prompt.

    Recent PublishJob rows are used rather than PinterestContentIdea (whose
    "used" rows get deleted once a job actually publishes — see
    app/tasks/publisher.py's Mode 5 cleanup note) so this still has
    real history to avoid even hours after a post went live."""
    from app.models.publish_jobs import PublishJob, ContentType
    from app.models.pinterest_content_ideas import PinterestContentIdea

    recent_jobs = (
        db.query(PublishJob.design_title)
        .filter(
            PublishJob.fanpage_id == fanpage.id,
            PublishJob.content_type == ContentType.pinterest_content,
        )
        .order_by(PublishJob.created_at.desc())
        .limit(_RECENT_TOPICS_LIMIT)
        .all()
    )
    pending = (
        db.query(PinterestContentIdea.title)
        .filter(PinterestContentIdea.fanpage_id == fanpage.id, PinterestContentIdea.status == "pending")
        .all()
    )
    seen: set[str] = set()
    out: list[str] = []
    for (title,) in list(pending) + list(recent_jobs):
        if title and title not in seen:
            seen.add(title)
            out.append(title)
    return out[:_RECENT_TOPICS_LIMIT]


def collect_new_candidates(db, fanpage, mode: str, limit: int = _CANDIDATES_PER_TICK):
    """Returns list[(PinCandidate, source_type, source_ref)] not already in
    gallery_images. "both" tries ai_keyword first, falling back to the
    curated PinterestSource rotation only when that yields nothing new —
    mirrors Mode 4's own "both" ordering (discussion.py's _create_one)."""
    from app.services.image_downloader import (
        classify_pinterest_url, fetch_profile_boards, fetch_board_pins, fetch_pin,
        search_pinterest_candidates, _dedup_key,
    )
    from app.services.news_copywriter import generate_pinterest_search_keyword
    from app.config import get_settings

    def _dedup(cands):
        seen = _existing_pinterest_urls(db)
        out = []
        for c in cands:
            key = _dedup_key(c.image_url)
            if key in seen:
                continue
            seen.add(key)
            out.append(c)
            if len(out) >= limit:
                break
        return out

    def _try_ai_keyword():
        try:
            avoid = _recent_pinterest_topics(db, fanpage)
            keyword = generate_pinterest_search_keyword(fanpage, avoid_keywords=avoid)
        except Exception as exc:
            logger.warning("Pinterest: AI-keyword generation failed for fanpage %d: %s", fanpage.id, exc)
            return []
        s = get_settings()
        search_url = s.pinterest_search_url_template.format(query=quote(keyword))
        try:
            cands = search_pinterest_candidates(search_url)
        except Exception as exc:
            logger.warning("Pinterest: AI-keyword search failed for %r (fanpage %d): %s", keyword, fanpage.id, exc)
            return []
        return [(c, "ai_keyword", keyword) for c in _dedup(cands)]

    def _try_curated():
        from app.models.pinterest_sources import PinterestSource

        source = (
            db.query(PinterestSource)
            .filter_by(fanpage_id=fanpage.id, is_active=True)
            .order_by(PinterestSource.last_used_at.asc().nullsfirst(), PinterestSource.id.asc())
            .first()
        )
        if not source:
            return []
        try:
            kind = classify_pinterest_url(source.source_url)
            if kind == "pin":
                pin = fetch_pin(source.source_url)
                cands = [pin] if pin else []
            elif kind == "profile":
                cands = []
                for board_url in fetch_profile_boards(source.source_url)[:3]:
                    cands.extend(fetch_board_pins(board_url))
                    if len(cands) >= limit * 2:
                        break
            else:
                cands = fetch_board_pins(source.source_url)
        except Exception as exc:
            logger.warning("Pinterest: curated fetch failed for source %d (%s): %s", source.id, source.source_url, exc)
            return []

        source.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
        source.times_used = (source.times_used or 0) + 1
        db.commit()
        return [(c, "curated", source.source_url) for c in _dedup(cands)]

    if mode == "ai_keyword":
        return _try_ai_keyword()
    if mode == "curated":
        return _try_curated()
    out = _try_ai_keyword()
    if not out:
        out = _try_curated()
    return out


def build_idea_from_candidate(db, fanpage, candidate, source_type: str):
    """Download one candidate pin, verify/identify it via vision, and store
    it as a pending PinterestContentIdea. Returns None (and leaves no trace)
    on any rejection — download failure, usability-gate rejection
    (_fetch_and_store's classify_and_gate_image), a failed description
    fact-check, or an unidentifiable photo."""
    from app.config import get_settings
    from app.models.gallery import GalleryImage
    from app.models.pinterest_content_ideas import PinterestContentIdea
    from app.services.design_images import (
        vision_check_pin_description, vision_identify_pin_subject, vision_has_watermark,
        vision_check_photo_quality, _is_low_quality_photo,
    )
    from app.services.image_downloader import _fetch_and_store

    s = get_settings()
    niche = (fanpage.mode2_gallery_niches or [None])[0] or fanpage.name
    dest_dir = Path(s.storage_base_path) / "gallery" / "pinterest"

    allow_low_quality = getattr(fanpage, "pinterest_allow_low_quality", False)
    saved = _fetch_and_store(
        [candidate.image_url], dest_dir, 1, _MIN_SIZE, _existing_pinterest_urls(db), "pinterest",
        allow_low_quality=allow_low_quality,
    )
    if not saved:
        logger.warning(f"[Pinterest] candidate {candidate.image_url} failed download/dedup")
        return None
    item = saved[0]
    image_bytes = Path(item.local_path).read_bytes()

    def _reject(reason: str):
        logger.info("Pinterest: candidate %s dropped: %s", candidate.image_url, reason)
        Path(item.local_path).unlink(missing_ok=True)
        return None

    if not allow_low_quality and _is_low_quality_photo(image_bytes):
        return _reject("low quality pixel math")

    # Pins are often landscape photos turned sideways to fill a phone screen.
    from app.services.photo_orientation import make_upright
    upright_size = make_upright(item.local_path)
    if upright_size is None:
        return _reject("cannot tell which way is up")
    if upright_size != (item.width, item.height):
        item.width, item.height = upright_size
    image_bytes = Path(item.local_path).read_bytes()

    if vision_has_watermark(image_bytes):
        return _reject("watermark detected")

    if not allow_low_quality and not vision_check_photo_quality(image_bytes):
        return _reject("vision quality failed")

    # Content-sourcing persona for Pinterest (what to search/pick) is a mode-specific
    # setting, not a caption setting, so it stays per-mode (owner decision 2026-10-12).
    custom_prompt = fanpage.pinterest_custom_prompt or ""
    claim = candidate.description
    if getattr(fanpage, "pinterest_chatgpt_identify", False):
        from app.services.pinterest_identify import claim_texts, identify_twice
        agreed = identify_twice(image_bytes, niche, claim or "", fanpage.id)
        if not agreed:
            return _reject("two models do not agree on what the photo shows")
        ok, (title, description) = True, claim_texts(agreed)
    elif claim:
        result = vision_check_pin_description(image_bytes, claim, niche, custom_prompt)
        ok, title, description = result["valid"], result["title"], result["description"]
    else:
        result = vision_identify_pin_subject(image_bytes, niche, custom_prompt)
        ok, title, description = result["identified"], result["title"], result["description"]

    if not ok or not title or not description:
        return _reject(f"description/identify failed (ok={ok})")

    extra = {}
    if getattr(item, "attributes", None):
        from app.services.muse_labeler import merge_label_attributes
        extra["attributes"] = merge_label_attributes(None, item.attributes)
        extra["labeled_at"] = datetime.now(timezone.utc).replace(tzinfo=None)
        extra["label_error"] = None

    gi = GalleryImage(
        keyword=title.lower()[:128],
        source_image_url=item.source_url,
        local_path=item.local_path,
        public_url=f"{s.storage_base_url.rstrip('/')}/gallery/pinterest/{item.filename}",
        width=item.width,
        height=item.height,
        source_engine="pinterest",
        label=item.label,
        **extra,
    )
    try:
        db.add(gi)
        db.flush()  # Assign gi.id before binding the idea, without committing.
        idea = PinterestContentIdea(
            fanpage_id=fanpage.id,
            gallery_image_id=gi.id,
            title=title,
            description=description,
            source_type=source_type,
            status="pending",
        )
        db.add(idea)
        db.commit()
    except IntegrityError:
        # Concurrent tick claimed this URL; unique source_image_url keeps dedupe.
        db.rollback()
        Path(item.local_path).unlink(missing_ok=True)
        return None
    except Exception:
        db.rollback()
        Path(item.local_path).unlink(missing_ok=True)
        raise
    logger.info(
        "Pinterest: fanpage %d — new idea %d (%s) title=%r",
        fanpage.id, idea.id, source_type, title,
    )
    return idea
