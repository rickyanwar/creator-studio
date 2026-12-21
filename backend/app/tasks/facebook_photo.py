"""Mode 6: Facebook photo content — watch other Facebook pages' photo grids
(competitor/inspiration pages, not the fanpage's own) and RECREATE each
post as this fanpage's own news/quote/discussion card.

Same two-stage shape as Mode 5 Pinterest (see app.tasks.pinterest's module
docstring): candidates pulled from a curated FacebookPhotoSource's `/photos`
grid become staged FacebookPhotoIdea rows (vision reads each photo's text
and type at topup time — see services.facebook_photo_source.
build_idea_from_candidate), consumed FIFO, paced by
facebook_photo_daily_count, into a real PublishJob.

Works like Mode 1 IG recreate: the source photo is only READ. At topup
time its text is rewritten into the fanpage's caption_language (news →
punchier headline, quote → faithful translation, discussion → the same
debate, localized — so the queue shows, and a hand edit changes, the final
on-card text), and design_renderer.render_facebook_photo builds the card
around a clean photo of the subject — the other page's graphic never
reaches the design.

When a source's ``minimum_likes`` is ``None``, candidates are evaluated in
grid discovery order with no engagement fetch. When it is configured,
every grid photo is remembered (services.facebook_photo_watch) and its
total reactions (exact Like count when the total is unreadable) are read
again every hour, later every three hours, until 30 hours after the first
check. Photos that reach the minimum are staged highest count first; the
others are never downloaded or marked seen.
"""

import logging
import random
import time
from datetime import datetime, timezone, timedelta
from typing import NamedTuple

from celery.exceptions import SoftTimeLimitExceeded

from app.tasks.celery_app import celery_app
from app.database import SessionLocal, release_read_tx

logger = logging.getLogger(__name__)

WIB = timezone(timedelta(hours=7))

_WINDOW_START_HOUR = 8
_WINDOW_END_HOUR = 22

# Same reasoning as pinterest.py's _MIN_QUEUE_SIZE/_TOPUP_BATCH — topup a
# small batch per tick rather than the full deficit at once, so paid
# webfetch/vision spend spreads across ticks instead of bursting.
_MIN_QUEUE_SIZE = 5
_TOPUP_BATCH = 6
MAX_SOURCES_PER_TICK = 3

# Sources with a minimum: one check takes 10 to 40 seconds, so each source
# gets a share per tick, and the checks of one fanpage and of one sweep have
# a time budget.
_GRID_LIMIT = 20
_MAX_CHECKS_PER_SOURCE = 8
_CHECK_BUDGET_SECONDS = 600
_SWEEP_CHECK_BUDGET_SECONDS = 900  # all fanpages together; the task's soft limit is 1500 s

# Same bounded catch-up loop as pinterest.py's _MAX_CATCHUP_PER_TICK — fixes
# the burstiness half of a daily-quota gap (a tick whose topup nets 0
# survivors shouldn't permanently lose that tick's quota slot), does not
# fix a genuinely-too-low total survival rate (see pinterest.py's own
# comment on this for the full reasoning, unchanged here).
_MAX_CATCHUP_PER_TICK = 3


def _wib_day_bounds_utc(now_utc: datetime) -> tuple[datetime, datetime]:
    day_wib = now_utc.replace(tzinfo=timezone.utc).astimezone(WIB)
    start_wib = day_wib.replace(hour=0, minute=0, second=0, microsecond=0)
    end_wib = start_wib + timedelta(days=1)
    return (
        start_wib.astimezone(timezone.utc).replace(tzinfo=None),
        end_wib.astimezone(timezone.utc).replace(tzinfo=None),
    )


def _target_by_now(quota: int, now_wib_hour: float) -> int:
    if now_wib_hour < _WINDOW_START_HOUR:
        return 0
    if now_wib_hour >= _WINDOW_END_HOUR:
        return quota
    frac = (now_wib_hour - _WINDOW_START_HOUR) / (_WINDOW_END_HOUR - _WINDOW_START_HOUR)
    import math
    return min(quota, math.ceil(quota * frac + 0.0001) if frac > 0 else 1)


def _engagement_count(engagement) -> int | None:
    """Count compared with a source's ``minimum_likes``: every reaction
    (owner 2026-12-18), the same total Facebook shows under the photo. When
    the total is unreadable the exact Like count stands in; it can never be
    larger than the total, so it never lets a photo through too early."""
    for value in (getattr(engagement, "reactions", None), getattr(engagement, "likes", None)):
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _Source(NamedTuple):
    """Plain copy: ORM rows expire at every commit, and an admin may edit or delete the source during the slow reads."""
    id: int
    fanpage_id: int
    page_url: str
    minimum: int | None


def _sources_in_rotation(db, fanpage_id: int, *, with_minimum: bool) -> list[_Source]:
    from app.models.facebook_photo_sources import FacebookPhotoSource

    minimum = FacebookPhotoSource.minimum_likes
    rows = (
        db.query(FacebookPhotoSource)
        .filter(FacebookPhotoSource.fanpage_id == fanpage_id, FacebookPhotoSource.is_active.is_(True))
        .filter(minimum.isnot(None) if with_minimum else minimum.is_(None))
        .order_by(FacebookPhotoSource.last_fetched_at.asc().nullsfirst(), FacebookPhotoSource.id.asc())
        .limit(MAX_SOURCES_PER_TICK)
        .all()
    )
    return [_Source(row.id, row.fanpage_id, row.page_url, row.minimum_likes) for row in rows]


def _fetch_grid(db, source: _Source, limit: int) -> list:
    """The source's unseen grid photos; the source moves to the end of the rotation."""
    from app.models.facebook_photo_sources import FacebookPhotoSource
    from app.services.facebook_photo_source import fetch_photo_candidates, _seen_fbids
    from app.services.image_downloader import WebFetchUnavailable

    seen_fbids = _seen_fbids(db, source.fanpage_id)
    release_read_tx(db)
    try:
        candidates = fetch_photo_candidates(source.page_url, limit=limit, skip_fbids=seen_fbids)
    except (SoftTimeLimitExceeded, WebFetchUnavailable):
        raise
    except Exception as exc:
        logger.error("Facebook photo: candidate fetch failed for source %d (%s): %s", source.id, source.page_url, exc)
        candidates = None
    row = db.get(FacebookPhotoSource, source.id)
    if row is None:
        return []
    row.last_fetched_at = _utcnow()
    if candidates is not None:
        row.last_used_at = row.last_fetched_at
        row.times_used = (row.times_used or 0) + 1
    db.commit()
    return candidates or []


def _build_idea(db, fanpage, source: _Source, candidate, **kwargs) -> bool:
    from app.services.facebook_photo_source import build_idea_from_candidate

    try:
        return bool(build_idea_from_candidate(db, fanpage, candidate, source_id=source.id, **kwargs))
    except SoftTimeLimitExceeded:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.error("Facebook photo: idea build failed for fanpage %d: %s", source.fanpage_id, exc)
        return False


def _read_engagement(db, source: _Source, fbid: str, **kwargs):
    from app.services.facebook_photo_engagement import fetch_photo_engagement
    from app.services.image_downloader import WebFetchUnavailable

    release_read_tx(db)
    try:
        return fetch_photo_engagement(source.page_url, fbid, **kwargs)
    except (SoftTimeLimitExceeded, WebFetchUnavailable):
        raise
    except Exception as exc:
        logger.warning("Facebook photo: engagement fetch failed for source %d fbid=%s: %s", source.id, fbid, exc)
        return None


def _check_watched(db, source: _Source, deadline: float) -> dict:
    """Read new counts for the source's due photos; returns the engagements by fbid."""
    from app.services.facebook_photo_source import _seen_fbids
    from app.services.facebook_photo_watch import due_for_check, record_check, watched
    from app.services.image_downloader import WebFetchUnavailable

    now = _utcnow()
    due = due_for_check(watched(db, source.id, _seen_fbids(db, source.fanpage_id), now), source.minimum, now)
    planned = [(watch.id, watch.fbid) for watch in due[:_MAX_CHECKS_PER_SOURCE]]
    engagements, checked = {}, 0
    for watch_id, fbid in planned:
        if time.monotonic() >= deadline:
            break
        try:
            engagement = _read_engagement(db, source, fbid, fresh=True)
        except WebFetchUnavailable as exc:
            logger.warning("Facebook photo: source %d re-check deferred (%s)", source.id, exc)
            raise
        record_check(db, watch_id, _engagement_count(engagement), _utcnow())
        checked += 1
        if engagement is not None:
            engagements[fbid] = engagement
    if due:
        logger.info("Facebook photo: source %d checked %d of %d due photo(s)", source.id, checked, len(due))
    return engagements


def _ready_photos(db, source: _Source) -> list[tuple]:
    """(count, source, candidate) for every watched photo at or above the minimum."""
    from app.services.facebook_photo_source import _seen_fbids
    from app.services.facebook_photo_watch import to_candidate, watched

    return [
        (watch.last_count, source, to_candidate(watch))
        for watch in watched(db, source.id, _seen_fbids(db, source.fanpage_id), _utcnow())
        if watch.last_count is not None and watch.last_count >= source.minimum
    ]


def _topup_watched(db, fanpage, room: int, deadline: float) -> tuple[int, bool]:
    """Sources with a minimum: check every due photo, then stage the photos with the most reactions of all sources.

    The checks also run while the idea queue is full (`room` 0), otherwise the 30 hours would pass unseen.
    Returns `(created_count, provider_unavailable)`.
    """
    from app.services.facebook_photo_watch import remember
    from app.services.image_downloader import WebFetchUnavailable

    ready, engagements = [], {}
    try:
        for source in _sources_in_rotation(db, fanpage.id, with_minimum=True):
            remember(db, source.id, _fetch_grid(db, source, _GRID_LIMIT))
            engagements[source.id] = _check_watched(db, source, deadline)
            ready += _ready_photos(db, source)
    except WebFetchUnavailable as exc:
        logger.warning("Facebook photo: fanpage %d watched fetch deferred (%s)", fanpage.id, exc)
        return 0, True

    created = 0
    for _count, source, candidate in sorted(ready, key=lambda item: -item[0]):
        if created >= room:
            break
        # Counted in an earlier sweep that had no room left: read the counters again for the idea row.
        try:
            engagement = engagements[source.id].get(candidate.fbid) or _read_engagement(db, source, candidate.fbid)
        except WebFetchUnavailable as exc:
            logger.warning(
                "Facebook photo: fanpage %d ready photo %s deferred (%s)",
                fanpage.id, candidate.fbid, exc,
            )
            return created, True
        created += _build_idea(db, fanpage, source, candidate, engagement=engagement)
    return created, False


def _topup_queue(db, fanpage, deadline: float | None = None) -> int:
    """Fetch small batches from the least recently fetched curated sources
    and turn each that survives classification into a pending idea. Returns
    how many were added. Sources with a minimum go first: their photos expire."""
    from sqlalchemy import func
    from app.models.facebook_photo_ideas import FacebookPhotoIdea
    from app.services.image_downloader import WebFetchUnavailable

    fanpage_id = fanpage.id
    pending_count = (
        db.query(func.count(FacebookPhotoIdea.id))
        .filter(FacebookPhotoIdea.fanpage_id == fanpage_id, FacebookPhotoIdea.status == "pending")
        .scalar()
    ) or 0
    room = max(_MIN_QUEUE_SIZE - pending_count, 0)
    own_deadline = time.monotonic() + _CHECK_BUDGET_SECONDS
    created, provider_unavailable = _topup_watched(
        db, fanpage, room, min(own_deadline, deadline) if deadline else own_deadline,
    )

    if provider_unavailable or created >= room:
        return created
    for source in _sources_in_rotation(db, fanpage_id, with_minimum=False):
        if created >= room:
            break
        try:
            candidates = _fetch_grid(db, source, _TOPUP_BATCH)
        except WebFetchUnavailable as exc:
            logger.warning("Facebook photo: source %d fetch deferred (%s)", source.id, exc)
            break
        for candidate in candidates:
            if created >= room:
                break
            created += _build_idea(db, fanpage, source, candidate)
    return created


def _photo_description(idea) -> dict:
    """image_description for build_caption_prompt, rebuilt from a plain-photo idea."""
    return {
        "description": idea.design_title or "",
        "visible_text": idea.design_caption or "",
        "people": [n.strip() for n in (idea.design_subtitle or "").split(",") if n.strip()],
        "is_meme": False,
    }


def _caption_inputs(idea, title: str) -> tuple[str, str | None]:
    """(caption context, verbatim quote) for build_caption_prompt. A quote's
    caption must repeat the exact quote rendered on the card (same reason
    as ig_recreate); a discussion's must invite readers to take a side."""
    if idea.category == "photo":
        return (
            "A photo post with no text of its own. Write the caption from the IMAGE DESCRIPTION below; "
            "do not invent facts it does not support.",
            None,
        )
    if idea.category == "quote":
        speaker = (idea.design_subtitle or "").strip()
        quoted = f'{speaker}: "{title}"' if speaker else f'"{title}"'
        return quoted, quoted
    if idea.category == "discussion":
        subject = (idea.design_caption or "").strip()
        about = f" (about {subject})" if subject else ""
        return (
            f'A fan-debate post asking: "{title}"{about}. The caption must invite readers '
            f"to take a side and comment their opinion.",
            None,
        )
    return title, None


def _next_consumable_idea(db, fanpage_id: int):
    """Return the oldest pending idea, marking any quote repeated by a recent job as used."""
    from app.models.facebook_photo_ideas import FacebookPhotoIdea
    from app.services.quote_dedup import find_repeated_quote

    while True:
        idea = (
            db.query(FacebookPhotoIdea)
            .filter(FacebookPhotoIdea.fanpage_id == fanpage_id, FacebookPhotoIdea.status == "pending")
            .order_by(FacebookPhotoIdea.created_at.asc(), FacebookPhotoIdea.id.asc())
            .first()
        )
        if not idea:
            return None
        if idea.category == "quote":
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            match = find_repeated_quote(
                db,
                fanpage_id,
                (idea.design_title,),
                now=now,
                exclude_idea_id=idea.id,
                include_ideas=False,
            )
            if match:
                idea.status = "used"
                idea.used_at = now
                db.commit()
                logger.info(
                    "Facebook photo: fanpage %d skipped repeated quote idea %d (matches %s)",
                    fanpage_id, idea.id, match,
                )
                continue
        return idea


def _consume_one(db, fanpage) -> bool:
    """Pop the oldest pending idea into a PublishJob. Returns True if one
    was created. The idea's text is already final (rewritten into the
    fanpage's language at topup, then possibly hand-edited in the queue),
    so only the FB caption is written here. An AI failure leaves the idea
    pending for a later tick."""
    from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType, AIProvider
    from app.models.target_fanpages import PublishMode
    from app.services.ai_caption import build_caption_prompt, generate_caption
    from app.services.design_images import resolve_template
    from app.services.fanpage_caption import strip_credit_lines

    idea = _next_consumable_idea(db, fanpage.id)
    if not idea:
        return False

    title = idea.design_title
    is_photo = idea.category == "photo"
    try:
        context, quote_text = _caption_inputs(idea, title)
        caption, provider = generate_caption(
            build_caption_prompt(
                fanpage, fanpage.name, context, source=None,
                quote_text=quote_text, with_attribution=False,
                image_description=_photo_description(idea) if is_photo else None,
            ),
        )
        caption = strip_credit_lines(caption)
    except Exception as exc:
        logger.warning("Facebook photo: copy for idea %d (fanpage %d) failed: %s", idea.id, fanpage.id, exc)
        return False

    # render_facebook_photo re-resolves (and falls back from) this; pinning
    # it here keeps the category visible on the job for the Queue/History.
    template = None if is_photo else resolve_template(db, idea.category, fanpage=fanpage)

    job = PublishJob(
        fanpage_id=fanpage.id,
        post_id=None,
        content_type=ContentType.facebook_recreate,
        # S9: record which gallery_image (= the dedup marker for the source FB
        # photo) this idea came from, so _enrich_job can build a "Source photo
        # on Facebook" link for the History page.
        source_gallery_image_id=idea.gallery_image_id,
        design_title=title,
        design_subtitle=None if is_photo else idea.design_subtitle,
        design_caption=None if is_photo else idea.design_caption,
        ai_generated_caption=caption,
        ai_provider_used=AIProvider(provider),
        design_template_id=template.id if template else None,
        status=PublishJobStatus.pending_design,
    )
    db.add(job)

    idea.status = "used"
    idea.used_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()

    logger.info(
        "Facebook photo: fanpage %d created job %d from idea %d (%s) title=%r",
        fanpage.id, job.id, idea.id, idea.category, idea.design_title,
    )

    if fanpage.facebook_photo_publish_mode == PublishMode.auto:
        from app.tasks.design_renderer import render_facebook_photo
        from app.services.engine_router import render_queue_for
        from app.models.facebook_photo_sources import FacebookPhotoSource
        from app.services.fb_source_format import format_of, queue_override
        source = db.query(FacebookPhotoSource).filter_by(id=idea.source_id).first() if idea.source_id else None
        countdown = random.randint(5, 90)
        q = render_queue_for(db, fanpage, "facebook", visual_engine_override=queue_override(format_of(source), source))
        if q:
            render_facebook_photo.apply_async(args=[job.id], countdown=countdown, queue=q)
        else:
            render_facebook_photo.apply_async(args=[job.id], countdown=countdown)

    return True


@celery_app.task(
    name="app.tasks.facebook_photo.generate_facebook_photo_content",
    soft_time_limit=1500,
    time_limit=1620,
)
def generate_facebook_photo_content():
    """Beat tick: top up each Mode-6 fanpage's idea queue, then consume
    toward today's paced quota."""
    db = SessionLocal()
    try:
        from sqlalchemy import func
        from app.models.target_fanpages import TargetFanpage
        from app.models.publish_jobs import PublishJob, ContentType
        from app.services.social_project_eligibility import project_can_generate

        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        now_wib = now_utc.replace(tzinfo=timezone.utc).astimezone(WIB)
        now_hour = now_wib.hour + now_wib.minute / 60.0
        if now_hour < _WINDOW_START_HOUR or now_hour >= _WINDOW_END_HOUR:
            return

        day_start_utc, day_end_utc = _wib_day_bounds_utc(now_utc)

        fanpages = (
            db.query(TargetFanpage)
            .filter(
                TargetFanpage.facebook_photo_enabled == True,
                TargetFanpage.is_active == True,
                project_can_generate(),
                TargetFanpage.facebook_photo_daily_count > 0,
            )
            .all()
        )

        topped_up = 0
        created = 0
        check_deadline = time.monotonic() + _SWEEP_CHECK_BUDGET_SECONDS
        for fp in fanpages:
            fp_id = fp.id
            try:
                topped_up += _topup_queue(db, fp, check_deadline)

                quota = fp.facebook_photo_daily_count or 0
                count_today = (
                    db.query(func.count(PublishJob.id))
                    .filter(
                        PublishJob.fanpage_id == fp_id,
                        PublishJob.content_type == ContentType.facebook_recreate,
                        PublishJob.is_deleted == False,
                        PublishJob.created_at >= day_start_utc,
                        PublishJob.created_at < day_end_utc,
                    )
                    .scalar()
                ) or 0

                target_now = _target_by_now(quota, now_hour)
                catchup_left = _MAX_CATCHUP_PER_TICK
                while count_today < quota and count_today < target_now and catchup_left > 0:
                    if not _consume_one(db, fp):
                        break
                    count_today += 1
                    catchup_left -= 1
                    created += 1
            except SoftTimeLimitExceeded:
                db.rollback()
                logger.warning("Facebook photo: soft time limit exceeded during sweep (fanpage %d)", fp_id)
                break
            except Exception:
                db.rollback()
                logger.exception("Facebook photo: sweep failed for fanpage %d", fp_id)

        if topped_up or created:
            logger.info(
                "Facebook photo sweep: +%d idea(s), %d job(s) across %d fanpage(s)",
                topped_up, created, len(fanpages),
            )
    finally:
        db.close()
