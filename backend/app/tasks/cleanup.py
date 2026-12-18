"""Cleanup task — deletes media files after publishing or when stuck."""

import logging
import shutil
from datetime import datetime, timezone, timedelta
from pathlib import Path

from app.tasks.celery_app import celery_app
from app.database import SessionLocal
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# Delete files from stuck/orphaned posts after this long regardless
_STUCK_POST_MAX_AGE_HOURS = 12

# Delete rendered design PNGs (Mode 2/3/4/5 job output) once they're this
# old. Added 2026-08-31 — unlike cleanup_old_media below (Mode 1's posts/
# folder, cleaned a few hours after publish), design output had NO
# retention at all before this: designs/ had grown to 16GB/4429 files
# spanning the app's whole ~33-day history, ~485MB/day and rising with
# Mode 5 now active. The actual post already lives on Facebook/Instagram —
# the local PNG only serves the app's own History/Queue preview, which has
# no reason to reach back this far. 21 days matches the one-time backlog
# cleanup run the same day (user's choice — freed 5.48GB/1475 files).
_DESIGN_RETENTION_DAYS = 21
# Owner 2026-10-14: media of a successful post is deleted 7 days after publish (it is already on Facebook). Failed/skipped media keeps the longer retention for reposts.
_PUBLISHED_DESIGN_RETENTION_DAYS = 7
_AI_VIDEO_RETENTION_DAYS = 14
_PUBLISHED_AI_VIDEO_RETENTION_DAYS = 7
_THUMB_RETENTION_DAYS = 30
CLIP_QC_RETENTION_DAYS = 14

# Repliz and the phone fetch post images at go-live, not at scheduling time.
_KEEP_AFTER_GO_LIVE = timedelta(hours=6)
_PENDING_JOB_KEEP_HOURS = 48
# status_sync looks an uncertain delivery up on Repliz for 3 days; after a week nothing will settle it any more.
_UNCERTAIN_JOB_KEEP = timedelta(days=7)
_LIVE_DELIVERY_STATES = (
    "waiting_for_slot",
    "scheduled",
    "publishing",
    "waiting_for_device",
    "uncertain",
    "needs_human",
    "repliz_scheduled",
)


def _post_media_still_needed(db, jobs, now) -> bool:
    """True while any job of the post may still publish its images (naive UTC `now`)."""
    if not jobs:
        return False

    now_naive = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo is not None else now

    for job in jobs:
        if job.scheduled_for:
            sf = job.scheduled_for
            if sf.tzinfo is not None:
                sf = sf.astimezone(timezone.utc).replace(tzinfo=None)
            if sf + _KEEP_AFTER_GO_LIVE > now_naive:
                return True

        if job.status in ("pending_publish", "publishing"):
            if job.created_at is None:
                return True
            ca = job.created_at
            if ca.tzinfo is not None:
                ca = ca.astimezone(timezone.utc).replace(tzinfo=None)
            if (now_naive - ca) <= timedelta(hours=_PENDING_JOB_KEEP_HOURS):
                return True

    job_ids = [j.id for j in jobs if j.id is not None]
    if not job_ids:
        return False

    from sqlalchemy import or_
    from app.models.social_publishing import PublishDelivery

    cutoff = now_naive - _KEEP_AFTER_GO_LIVE
    live_delivery = (
        db.query(PublishDelivery.id)
        .filter(
            PublishDelivery.publish_job_id.in_(job_ids),
            PublishDelivery.state.in_(_LIVE_DELIVERY_STATES),
            or_(
                PublishDelivery.scheduled_for.is_(None),
                PublishDelivery.scheduled_for > cutoff,
            ),
        )
        .first()
    )
    return live_delivery is not None


def _job_go_live_pending(db, job_ids, now) -> set[int]:
    """Return ids of jobs that still have a live delivery:
    PublishDelivery.state in _LIVE_DELIVERY_STATES AND
    (scheduled_for IS NULL OR scheduled_for + _KEEP_AFTER_GO_LIVE > now)."""
    if not job_ids:
        return set()

    from sqlalchemy import or_
    from app.models.social_publishing import PublishDelivery

    now_naive = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo is not None else now
    cutoff = now_naive - _KEEP_AFTER_GO_LIVE

    rows = (
        db.query(PublishDelivery.publish_job_id)
        .filter(
            PublishDelivery.publish_job_id.in_(job_ids),
            PublishDelivery.state.in_(_LIVE_DELIVERY_STATES),
            or_(
                PublishDelivery.scheduled_for.is_(None),
                PublishDelivery.scheduled_for > cutoff,
            ),
        )
        .all()
    )
    return {row[0] for row in rows if row[0] is not None}


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _radar_still_watching(db, post, now, track_max_age_h=48) -> bool:
    """Keep source media while an active viral-only destination still awaits Radar."""
    if not post.ig_source_id or not post.crawled_at:
        return False
    if _to_naive_utc(now) - _to_naive_utc(post.crawled_at) >= timedelta(hours=track_max_age_h):
        return False

    from app.models.fanpage_sources import FanpageSource
    from app.models.target_fanpages import TargetFanpage
    from app.models.publish_jobs import PublishJob

    has_job = db.query(PublishJob.id).filter(
        PublishJob.post_id == post.id,
        PublishJob.fanpage_id == FanpageSource.fanpage_id,
    ).exists()
    return db.query(FanpageSource.id).join(TargetFanpage).filter(
        FanpageSource.ig_source_id == post.ig_source_id,
        FanpageSource.trigger == "viral_only",
        FanpageSource.is_active.is_(True),
        TargetFanpage.is_active.is_(True),
        TargetFanpage.radar_enabled.is_(True),
        ~has_job,
    ).first() is not None


def _waiting_for_likes(db, post, now, wait_hours: int = 24) -> bool:
    """Keep source media for at least 24h after crawled_at while an active thresholded link awaits likes."""
    if not post.ig_source_id or not post.crawled_at:
        return False
    if _to_naive_utc(now) - _to_naive_utc(post.crawled_at) >= timedelta(hours=wait_hours):
        return False

    from sqlalchemy import or_
    from app.models.fanpage_sources import FanpageSource
    from app.models.target_fanpages import TargetFanpage
    from app.models.publish_jobs import PublishJob

    has_job = db.query(PublishJob.id).filter(
        PublishJob.post_id == post.id,
        PublishJob.fanpage_id == FanpageSource.fanpage_id,
    ).exists()
    return db.query(FanpageSource.id).join(TargetFanpage).filter(
        FanpageSource.ig_source_id == post.ig_source_id,
        FanpageSource.minimum_likes.isnot(None),
        FanpageSource.is_active.is_(True),
        or_(FanpageSource.trigger.is_(None), FanpageSource.trigger != "viral_only"),
        TargetFanpage.is_active.is_(True),
        TargetFanpage.mode1_ig_repost_enabled.is_(True),
        ~has_job,
    ).first() is not None


_THRESHOLD_UNMET_MEDIA_MAX_AGE_HOURS = 72
_TERMINAL_RADAR_DECISION_STATUSES = (
    "shadow_logged",
    "skipped_dedup",
    "skipped_stale",
    "skipped_no_distinct_photo",
    "skipped_similar_caption",
    "skipped_daily_max",
    "skipped_no_text",
    "failed",
)


def _post_shortcode(post) -> str | None:
    url = getattr(post, "ig_post_url", None) or ""
    if "/p/" in url:
        code = url.split("/p/", 1)[1].strip("/").split("/", 1)[0]
        if code:
            return code
    media_id = getattr(post, "ig_media_id", None) or ""
    if media_id.startswith("radar:") and len(media_id) > 6:
        return media_id[6:]
    return None


def _radar_decision_needs_post(db, post) -> bool:
    """Return True if any non-terminal Radar decision still references or matches this post."""
    from sqlalchemy import or_
    from sqlalchemy.exc import OperationalError
    from app.models.radar import RadarPost, RadarStoryDecision

    active_statuses = or_(
        RadarStoryDecision.status.notin_(_TERMINAL_RADAR_DECISION_STATUSES),
        RadarStoryDecision.preview_status.in_(("queued", "running", "deferred")),
    )
    try:
        if (
            db.query(RadarStoryDecision.id)
            .filter(RadarStoryDecision.post_id == post.id, active_statuses)
            .first()
            is not None
        ):
            return True
        shortcode = _post_shortcode(post)
        if not shortcode:
            return False
        matching_stories = db.query(RadarPost.story_id).filter(
            RadarPost.shortcode == shortcode,
            RadarPost.story_id.isnot(None),
        )
        return (
            db.query(RadarStoryDecision.id)
            .filter(RadarStoryDecision.story_id.in_(matching_stories), active_statuses)
            .first()
            is not None
        )
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return True
        raise


def _unmet_threshold_media_expired(db, post, now, track_max_age_h: int) -> bool:
    """Allow deleting media of jobless posts from threshold-only sources after 72 h."""
    if not post.ig_source_id or not post.crawled_at:
        return False
    if _to_naive_utc(now) - _to_naive_utc(post.crawled_at) <= timedelta(hours=_THRESHOLD_UNMET_MEDIA_MAX_AGE_HOURS):
        return False
    if _radar_still_watching(db, post, now, track_max_age_h):
        return False

    from sqlalchemy.exc import OperationalError
    from app.models.fanpage_sources import FanpageSource

    try:
        active_links = (
            db.query(FanpageSource)
            .filter(
                FanpageSource.ig_source_id == post.ig_source_id,
                FanpageSource.is_active.is_(True),
            )
            .all()
        )
    except OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise
    if not active_links:
        return False
    if any(
        getattr(link, "minimum_likes", None) is None
        or getattr(link, "trigger", None) == "viral_only"
        for link in active_links
    ):
        return False
    return not _radar_decision_needs_post(db, post)


def _job_go_live_time(job) -> datetime | None:
    """Return latest of (job.scheduled_for, latest delivery scheduled_for or published_at of its deliveries, job.published_at)."""
    timestamps = []
    if job.scheduled_for is not None:
        sf = _to_naive_utc(job.scheduled_for)
        if sf:
            timestamps.append(sf)
    if job.published_at is not None:
        pa = _to_naive_utc(job.published_at)
        if pa:
            timestamps.append(pa)
    deliveries = getattr(job, "deliveries", None) or []
    for d in deliveries:
        if d.scheduled_for is not None:
            dsf = _to_naive_utc(d.scheduled_for)
            if dsf:
                timestamps.append(dsf)
        if d.published_at is not None:
            dpa = _to_naive_utc(d.published_at)
            if dpa:
                timestamps.append(dpa)
    return max(timestamps) if timestamps else None


@celery_app.task(name="app.tasks.cleanup.cleanup_old_media")
def cleanup_old_media():
    """Remove media files for:
    - Posts where all jobs published, cleanup_at passed (6h after publish),
      and no media is still needed (go-live + 6 h, live deliveries, pending jobs < 48 h)
    """
    db = SessionLocal()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cleaned = 0

    try:
        from app.models.posts import Post, PostStatus
        from app.models.publish_jobs import PublishJob, PublishJobStatus
        from app.models.settings import Settings
        from app.models.fb_group_share import FbShareGroupJob
        from app.services.fb_share.group_jobs import media_cleanup_allowed

        radar_settings = db.query(Settings).filter_by(id=1).first()
        track_max_age_h = getattr(radar_settings, "radar_track_max_age_h", None)
        if track_max_age_h is None:
            track_max_age_h = 48

        candidates = (
            db.query(Post)
            .filter(
                Post.status.in_([
                    PostStatus.done,
                    PostStatus.stored,
                    PostStatus.pending_fanout,
                ]),
                Post.image_local_paths != "{}",
            )
            .all()
        )

        for post in candidates:
            jobs = db.query(PublishJob).filter_by(post_id=post.id).all()
            if not jobs:
                if not _unmet_threshold_media_expired(db, post, now, track_max_age_h):
                    continue
            else:
                finished_group_ids = {
                    row.publish_job_id for row in db.query(FbShareGroupJob).filter(
                        FbShareGroupJob.publish_job_id.in_([j.id for j in jobs]),
                        FbShareGroupJob.handed_at.isnot(None),
                    ) if media_cleanup_allowed(db, row.publish_job_id, now)
                }
                # Completed group shares have their own retention instead of cleanup_at.
                if not all(j.status == PublishJobStatus.published or (
                    j.status == PublishJobStatus.skipped and j.id in finished_group_ids
                ) for j in jobs):
                    continue

                if not all(j.id in finished_group_ids or (j.cleanup_at and j.cleanup_at <= now) for j in jobs):
                    continue

                if _post_media_still_needed(db, jobs, now):
                    continue
                if _radar_still_watching(db, post, now, track_max_age_h):
                    continue
                if _waiting_for_likes(db, post, now):
                    continue

            if not post.uuid:
                continue
            posts_root = (Path(settings.storage_base_path) / "posts").resolve()
            post_dir = Path(settings.storage_base_path) / "posts" / str(post.uuid)
            if post_dir.is_symlink() or (post_dir.exists() and post_dir.resolve().parent != posts_root):
                logger.warning("Skipping post dir outside posts root: %s", post_dir)
                continue
            if post_dir.exists():
                try:
                    shutil.rmtree(post_dir)
                    logger.info("Cleaned media for post %d (%s) [status=%s]", post.id, post.uuid, post.status)
                except OSError as exc:
                    logger.error("Failed to delete %s: %s", post_dir, exc)
                    continue

            post.image_local_paths = []
            post.image_public_urls = []
            post.status = PostStatus.cleaned
            db.add(post)
            cleaned += 1

        db.commit()
        logger.info("Cleanup complete: %d posts cleaned", cleaned)

    except Exception as exc:
        db.rollback()
        logger.error("Cleanup task error: %s", exc, exc_info=True)
    finally:
        db.close()


def _cleanup_facebook_photos(db, now) -> int:
    """Keep originals until every matching job is published and live for seven days."""
    from app.models.facebook_photo_ideas import FacebookPhotoIdea
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    cutoff = _to_naive_utc(now) - timedelta(days=7)
    ideas = db.query(FacebookPhotoIdea).filter(
        FacebookPhotoIdea.status == "used",
        FacebookPhotoIdea.image_local_path.isnot(None),
    ).all()
    cleaned = 0
    for idea in ideas:
        jobs = db.query(PublishJob).filter(
            PublishJob.fanpage_id == idea.fanpage_id,
            PublishJob.source_gallery_image_id == idea.gallery_image_id,
        ).all()
        if not jobs or any(job.status != PublishJobStatus.published for job in jobs):
            continue
        if _job_go_live_pending(db, [job.id for job in jobs], now):
            continue
        go_live_times = [_job_go_live_time(job) for job in jobs]
        if any(stamp is None or stamp >= cutoff for stamp in go_live_times):
            continue
        try:
            Path(idea.image_local_path).unlink(missing_ok=True)
        except OSError as exc:
            logger.error("Failed to delete Facebook photo %s: %s", idea.image_local_path, exc)
            continue
        idea.image_local_path = None
        cleaned += 1
    return cleaned


@celery_app.task(name="app.tasks.cleanup.cleanup_old_designs")
def cleanup_old_designs():
    """Delete design_image_path files (Mode 2/3/4/5 rendered PNGs) for
    published jobs older than _PUBLISHED_DESIGN_RETENTION_DAYS (7) days, and failed/skipped jobs older than
    _DESIGN_RETENTION_DAYS. Age is measured from published_at when the job
    actually went live, else from updated_at (failed/skipped jobs have no
    published_at). Clears design_image_path/design_image_url on the row too,
    so the Queue/History UI doesn't try to load a file that's gone — same
    pattern cleanup_old_media uses for Post.image_local_paths above."""
    db = SessionLocal()
    now = datetime.now(timezone.utc)
    now_naive = now.replace(tzinfo=None)
    cutoff = (now - timedelta(days=_DESIGN_RETENTION_DAYS)).replace(tzinfo=None)
    published_cutoff = (now - timedelta(days=_PUBLISHED_DESIGN_RETENTION_DAYS)).replace(tzinfo=None)
    cleaned = 0
    kept_not_live = 0

    try:
        from sqlalchemy import and_, or_
        from app.models.publish_jobs import PublishJob, PublishJobStatus
        from app.services.fb_share.group_jobs import group_publish_job_ids, media_cleanup_allowed
        from app.services.ai_image_reuse import owned_reuse_file

        candidates = (
            db.query(PublishJob)
            .filter(
                PublishJob.design_image_path.isnot(None),
                or_(
                    and_(PublishJob.status == PublishJobStatus.published, or_(
                        and_(PublishJob.published_at.isnot(None), PublishJob.published_at <= published_cutoff),
                        and_(PublishJob.published_at.is_(None), PublishJob.updated_at <= cutoff),
                    )),
                    PublishJob.id.in_(group_publish_job_ids()),
                ),
            )
            .all()
        )

        published_ids = [j.id for j in candidates if j.status == PublishJobStatus.published and j.id is not None]
        pending_ids = _job_go_live_pending(db, published_ids, now)

        for job in candidates:
            if not media_cleanup_allowed(db, job.id, now):
                continue
            if job.status == PublishJobStatus.published:
                if job.id in pending_ids:
                    kept_not_live += 1
                    continue
                if job.scheduled_for:
                    sf = _to_naive_utc(job.scheduled_for)
                    if sf and sf + _KEEP_AFTER_GO_LIVE > now_naive:
                        kept_not_live += 1
                        continue
                go_live = _job_go_live_time(job)
                if go_live is not None:
                    if go_live + _KEEP_AFTER_GO_LIVE > now_naive or go_live > published_cutoff:
                        kept_not_live += 1
                        continue

            raw_path = owned_reuse_file(job)
            try:
                Path(job.design_image_path).unlink(missing_ok=True)
            except OSError as exc:
                logger.error("Failed to delete design %s: %s", job.design_image_path, exc)
                continue
            if raw_path:
                # Edit once: the raw AI image kept for sibling fanpages goes with the design.
                try:
                    Path(raw_path).unlink(missing_ok=True)
                except OSError as exc:
                    logger.error("Failed to delete raw AI image %s: %s", raw_path, exc)
            job.design_image_path = None
            job.design_image_url = None
            cleaned += 1

        facebook_cleaned = _cleanup_facebook_photos(db, now)
        db.commit()
        if facebook_cleaned:
            logger.info("Facebook photo cleanup: removed %d original(s)", facebook_cleaned)
        if cleaned:
            logger.info("Design cleanup: removed %d file(s) (published > %d day, other > %d days)", cleaned, _PUBLISHED_DESIGN_RETENTION_DAYS, _DESIGN_RETENTION_DAYS)
        logger.info("Design cleanup: kept %d file(s) not live yet", kept_not_live)

    except Exception as exc:
        db.rollback()
        logger.error("Design cleanup task error: %s", exc, exc_info=True)
    finally:
        db.close()


@celery_app.task(name="app.tasks.cleanup.close_stale_uncertain_jobs")
def close_stale_uncertain_jobs() -> int:
    """Take posts with an unknown result out of the Ready queue after a week (owner 2026-12-19).

    Only the job is closed. The delivery stays `uncertain` and is never sent again, because it may be live already.
    """
    from app.models.publish_jobs import PublishJob, PublishJobStatus
    from app.models.social_publishing import PublishDelivery

    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - _UNCERTAIN_JOB_KEEP
    db = SessionLocal()
    try:
        deliveries = db.query(PublishDelivery.id).filter(PublishDelivery.publish_job_id == PublishJob.id)
        jobs = (
            db.query(PublishJob)
            .filter(
                PublishJob.status == PublishJobStatus.pending_publish,
                PublishJob.is_deleted.is_(False),
                deliveries.filter(PublishDelivery.state == "uncertain").exists(),
                ~deliveries.filter(
                    (PublishDelivery.state != "uncertain") | (PublishDelivery.uncertain_since.is_(None))
                    | (PublishDelivery.uncertain_since > cutoff)
                ).exists(),
            )
            .all()
        )
        for job in jobs:
            job.status = PublishJobStatus.skipped
        db.commit()
        if jobs:
            logger.info("Closed %d job(s) with an unknown delivery result: %s", len(jobs), [job.id for job in jobs])
        return len(jobs)
    except Exception:
        db.rollback()
        logger.exception("close_stale_uncertain_jobs failed")
        raise
    finally:
        db.close()


@celery_app.task(name="app.tasks.cleanup.cleanup_old_ai_videos")
def cleanup_old_ai_videos():
    """Delete terminal Mode 8 video files older than the retention period."""
    db = SessionLocal()
    now = datetime.now(timezone.utc)
    now_naive = now.replace(tzinfo=None)
    cutoff = (now - timedelta(days=_AI_VIDEO_RETENTION_DAYS)).replace(tzinfo=None)
    published_cutoff = (now - timedelta(days=_PUBLISHED_AI_VIDEO_RETENTION_DAYS)).replace(tzinfo=None)
    cleaned = 0
    kept_not_live = 0
    media_dir = (Path(settings.storage_base_path) / "ai_videos").resolve()

    def safe_path(raw_path):
        if not raw_path:
            return None
        path = Path(raw_path)
        try:
            resolved = path.resolve()
            resolved.relative_to(media_dir)
            return resolved
        except ValueError:
            logger.warning("Skipping AI video path outside media root: %s", raw_path)
            return None

    def delete_paths(paths):
        resolved_paths = []
        for raw_path in paths:
            if raw_path:
                resolved = safe_path(raw_path)
                if resolved is None:
                    return False
                resolved_paths.append(resolved)
        try:
            for path in resolved_paths:
                path.unlink(missing_ok=True)
        except OSError as exc:
            logger.error("Failed to delete AI video file: %s", exc)
            return False
        return True

    try:
        from sqlalchemy import and_, or_, func
        from app.models.ai_video import VideoJob
        from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
        from app.services.fb_share.group_jobs import group_publish_job_ids, is_group_only, is_group_only_video, media_cleanup_allowed

        publish_candidates = (
            db.query(PublishJob)
            .filter(
                PublishJob.content_type == ContentType.ai_video,
                PublishJob.video_path.isnot(None),
                or_(
                    PublishJob.id.in_(group_publish_job_ids()),
                    and_(PublishJob.status == PublishJobStatus.published,
                         PublishJob.published_at.isnot(None), PublishJob.published_at <= published_cutoff),
                    and_(PublishJob.status == PublishJobStatus.published,
                         PublishJob.published_at.is_(None), PublishJob.updated_at <= cutoff),
                ),
            )
            .all()
        )

        video_candidates = db.query(VideoJob).filter(
            or_(VideoJob.video_path.isnot(None), VideoJob.thumbnail_path.isnot(None)),
        ).all()

        published_candidate_ids = [j.id for j in publish_candidates if j.status == PublishJobStatus.published and j.id is not None]
        for vj in video_candidates:
            if vj.status == "done" and vj.publish_job_id:
                published_candidate_ids.append(vj.publish_job_id)
        pending_ids = _job_go_live_pending(db, list(set(published_candidate_ids)), now)

        skipped_publish_ids = set()
        for job in publish_candidates:
            if not media_cleanup_allowed(db, job.id, now):
                continue
            if job.status == PublishJobStatus.published:
                if job.id in pending_ids:
                    kept_not_live += 1
                    skipped_publish_ids.add(job.id)
                    continue
                if job.scheduled_for:
                    sf = _to_naive_utc(job.scheduled_for)
                    if sf and sf + _KEEP_AFTER_GO_LIVE > now_naive:
                        kept_not_live += 1
                        skipped_publish_ids.add(job.id)
                        continue
                go_live = _job_go_live_time(job)
                if go_live is not None:
                    if go_live + _KEEP_AFTER_GO_LIVE > now_naive or go_live > published_cutoff:
                        kept_not_live += 1
                        skipped_publish_ids.add(job.id)
                        continue

            if not delete_paths((job.video_path, job.video_thumbnail_path)):
                continue
            job.video_path = job.video_url = None
            job.video_thumbnail_path = job.video_thumbnail_url = None
            cleaned += 1

        for job in video_candidates:
            eligible = False
            if is_group_only_video(db, job.id) or (job.publish_job_id and is_group_only(db, job.publish_job_id)):
                if job.publish_job_id and media_cleanup_allowed(db, job.publish_job_id, now):
                    eligible = True
            if job.status == "done" and job.publish_job_id:
                publish_job = db.get(PublishJob, job.publish_job_id)
                if publish_job and publish_job.status == PublishJobStatus.published:
                    if (
                        publish_job.id not in pending_ids
                        and not (publish_job.scheduled_for and _to_naive_utc(publish_job.scheduled_for) + _KEEP_AFTER_GO_LIVE > now_naive)
                    ):
                        go_live = _job_go_live_time(publish_job)
                        if go_live is not None:
                            eligible = (go_live + _KEEP_AFTER_GO_LIVE <= now_naive) and (go_live <= published_cutoff)
                        else:
                            age = publish_job.updated_at or job.updated_at
                            eligible = age is not None and age <= cutoff
                    if not eligible and publish_job.id not in skipped_publish_ids:
                        kept_not_live += 1
            if not eligible or not delete_paths((job.video_path, job.thumbnail_path, (job.narration or {}).get("audio_path"))):
                continue
            job.video_path = job.video_url = None
            job.thumbnail_path = job.thumbnail_url = None
            cleaned += 1

        db.commit()
        logger.info("AI video cleanup: removed %d file(s) (published > %d days, other > %d days)", cleaned, _PUBLISHED_AI_VIDEO_RETENTION_DAYS, _AI_VIDEO_RETENTION_DAYS)
        logger.info("AI video cleanup: kept %d file(s) not live yet", kept_not_live)
    except Exception as exc:
        db.rollback()
        logger.error("AI video cleanup task error: %s", exc, exc_info=True)
    finally:
        db.close()


@celery_app.task(name="app.tasks.cleanup.cleanup_old_thumbs")
def cleanup_old_thumbs() -> int:
    """Delete cached thumbnails older than 30 days from storage_base_path/thumbs/."""
    import time
    thumbs_dir = Path(settings.storage_base_path) / "thumbs"
    if not thumbs_dir.is_dir():
        return 0

    cutoff_ts = time.time() - (_THUMB_RETENTION_DAYS * 86400)
    cleaned = 0

    try:
        for file_path in thumbs_dir.rglob("*.webp"):
            if not file_path.is_file():
                continue
            try:
                if file_path.stat().st_mtime < cutoff_ts:
                    file_path.unlink(missing_ok=True)
                    cleaned += 1
            except OSError as exc:
                logger.warning("Failed to delete old thumbnail %s: %s", file_path, exc)

        logger.info("Thumb cleanup: removed %d cached thumbnail(s) older than %d days", cleaned, _THUMB_RETENTION_DAYS)
    except Exception as exc:
        logger.error("Thumbnail cleanup task error: %s", exc, exc_info=True)

    return cleaned


@celery_app.task(name="app.tasks.cleanup.cleanup_old_clip_qc_files")
def cleanup_old_clip_qc_files():
    """Delete QC attempt clips and contact sheets older than CLIP_QC_RETENTION_DAYS, except those of a video still being made or still waiting for review."""
    import re
    from app.services.ai_video_clip_qc import clip_qc_dir
    from app.models.ai_video import VideoJob
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    db = SessionLocal()
    deleted = 0
    kept = 0
    try:
        now = datetime.now(timezone.utc)
        cutoff_ts = (now - timedelta(days=CLIP_QC_RETENTION_DAYS)).timestamp()

        candidate_files: list[tuple[Path, int]] = []
        for file in clip_qc_dir().glob("job*_*"):
            if not file.is_file():
                continue
            try:
                if file.stat().st_mtime >= cutoff_ts:
                    continue
            except OSError:
                continue
            m = re.match(r"^job(\d+)_", file.name)
            if not m:
                continue
            candidate_files.append((file, int(m.group(1))))

        job_ids = list({jid for _, jid in candidate_files})
        jobs = db.query(VideoJob).filter(VideoJob.id.in_(job_ids)).all() if job_ids else []
        job_map = {j.id: j for j in jobs}

        publish_job_ids = list({j.publish_job_id for j in jobs if j.publish_job_id})
        pending_review_pj_ids = set()
        if publish_job_ids:
            pjs = (
                db.query(PublishJob.id)
                .filter(
                    PublishJob.id.in_(publish_job_ids),
                    PublishJob.status == PublishJobStatus.pending_review,
                )
                .all()
            )
            pending_review_pj_ids = {p[0] for p in pjs}

        for file, job_id in candidate_files:
            job = job_map.get(job_id)
            if job and (
                job.status in ("queued", "claimed", "generating", "uploaded")
                or (job.publish_job_id and job.publish_job_id in pending_review_pj_ids)
            ):
                kept += 1
                continue

            try:
                file.unlink(missing_ok=True)
                deleted += 1
            except OSError:
                logger.warning("Failed to delete clip QC file: %s", file, exc_info=True)

        logger.info(
            "Clip QC cleanup: deleted %d files, kept %d of videos in progress or review",
            deleted,
            kept,
        )
    except Exception as exc:
        logger.error("Clip QC cleanup task error: %s", exc, exc_info=True)
    finally:
        db.close()
