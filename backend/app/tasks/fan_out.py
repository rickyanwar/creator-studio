"""Fan-out task — creates one PublishJob per active fanpage for a stored post."""

import logging
import random
from datetime import datetime, timezone, timedelta

from app.tasks.celery_app import celery_app
from app.database import SessionLocal

# Stagger between fanpages sharing the same IG source (seconds) — 1 to 25
# minutes. Each fanpage draws independently (not slot * range) so the gaps
# themselves don't form a predictable, obviously-formulaic pattern.
_FANPAGE_STAGGER_MIN = 60
_FANPAGE_STAGGER_MAX = 1500
_RELEASE_LOCK_TTL_SECONDS = 26 * 3600
_RELEASE_MAX_POSTS_PER_LINK = 5
_RELEASE_LOOKBACK_HOURS = 24


def _redis():
    import redis
    from app.config import get_settings

    return redis.from_url(get_settings().redis_url, decode_responses=True, socket_connect_timeout=0.5, socket_timeout=0.5)


def _release_lock_key(post_id: int, fanpage_id: int) -> str:
    return f"fan_out:liked_release:{post_id}:{fanpage_id}"


def _claim_release_lock(r, post_id: int, fanpage_id: int) -> tuple[bool, bool]:
    """Claim per-(post, fanpage) dispatch lock. Returns (claimed, redis_ok)."""
    if r is None:
        return False, False
    key = _release_lock_key(post_id, fanpage_id)
    try:
        return bool(r.set(key, "1", nx=True, ex=_RELEASE_LOCK_TTL_SECONDS)), True
    except Exception as exc:
        logger.warning("Redis unavailable for release lock %s: %s", key, exc)
        return False, False


def _release_claim(r, post_id: int, fanpage_id: int) -> None:
    if r is not None:
        try:
            r.delete(_release_lock_key(post_id, fanpage_id))
        except Exception:
            pass


def _passes_minimum_likes(post, link) -> bool:
    min_likes = getattr(link, "minimum_likes", None)
    if min_likes is None:
        return True
    have_likes = getattr(post, "latest_like_count", None)
    if have_likes is None or have_likes < min_likes:
        logger.info(
            "Post %d: fanpage %d waiting for likes (have %s, need %d)",
            post.id,
            link.fanpage_id,
            "unknown" if have_likes is None else have_likes,
            min_likes,
        )
        return False
    return True


def _fanpage_stagger(slot: int) -> int:
    return 0 if slot == 0 else random.randint(_FANPAGE_STAGGER_MIN, _FANPAGE_STAGGER_MAX)


def fanout_link(db, post, link, countdown: int, radar_decision_id: int | None = None) -> bool:
    """Executes fan-out for a single source link (recreate or plain repost).
    
    Returns True if a job was created or recreating was scheduled.
    """
    from app.models.publish_jobs import PublishJob, PublishJobStatus

    # Mode 1 gate: skip fanpages that have disabled IG repost
    if not link.fanpage.mode1_ig_repost_enabled:
        logger.info(
            "Post %d: skipping fanpage %d — mode1_ig_repost_enabled is false",
            post.id, link.fanpage_id,
        )
        return False

    # Idempotency: skip if job already exists
    existing = db.query(PublishJob).filter_by(
        post_id=post.id, fanpage_id=link.fanpage_id
    ).first()
    if existing:
        return False

    if not _passes_minimum_likes(post, link):
        return False

    # Mode 3: classify the IG post image and rebuild it on a quote/news
    # template instead of reposting the original. Per-source override
    # (link.ig_recreate_enabled) wins when set; otherwise inherit the
    # fanpage's blanket setting — lets a fanpage recreate some sources'
    # posts while reposting others plain (caption-only).
    recreate = link.ig_recreate_enabled
    if recreate is None:
        recreate = link.fanpage.ig_recreate_enabled
    if recreate:
        from app.tasks.ig_recreate import recreate_post_for_fanpage
        from app.services.fb_share.group_jobs import reserve_lane_slot, release_lane_slot
        lane_slot = reserve_lane_slot(db, link.fanpage_id, "ig", datetime.now(timezone.utc)) if radar_decision_id is None else False
        if lane_slot is None:
            return False
        # Same stagger as the plain-repost path below — without it,
        # every fanpage recreating the same source's post would render
        # and (if auto-publish) go live within seconds of each other.
        try:
            recreate_post_for_fanpage.apply_async(args=[post.id, link.fanpage_id], kwargs={"radar_decision_id": radar_decision_id}, countdown=countdown)
        finally:
            # No job exists yet; the worker reserves before its AI work.
            release_lane_slot(lane_slot)
        return True

    from app.services.fb_share.group_jobs import reserve_lane_slot, release_lane_slot
    lane_slot = reserve_lane_slot(db, link.fanpage_id, "ig", datetime.now(timezone.utc)) if radar_decision_id is None else False
    if lane_slot is None:
        logger.info("Post %d: skipping group lane %d — daily IG cap reached", post.id, link.fanpage_id)
        return False
    try:
        job = PublishJob(
            post_id=post.id,
            fanpage_id=link.fanpage_id,
            status=PublishJobStatus.pending_caption,
        )
        db.add(job)
        db.flush()

        if radar_decision_id:
            from app.models.radar import RadarStoryDecision, DecisionStatus
            decision = db.query(RadarStoryDecision).filter_by(id=radar_decision_id).first()
            if decision:
                decision.publish_job_id = job.id
                decision.status = DecisionStatus.CREATED

        # Commit before queueing so the caption worker sees the job.
        db.commit()
    finally:
        # With or without a job: once committed, the job's group-job marker counts instead.
        release_lane_slot(lane_slot)

    # Stagger caption generation (and therefore publishing) so fanpages
    # sharing the same IG source don't all post at exactly the same time.
    from app.tasks.ai_generator import generate_caption_for_job
    generate_caption_for_job.apply_async(args=[job.id], countdown=countdown)

    if countdown:
        logger.info(
            "Job %d (fanpage=%d) delayed %ds to avoid simultaneous posting",
            job.id, link.fanpage_id, countdown,
        )
    return True


logger = logging.getLogger(__name__)


def _dispatch_thresholded_link(db, post, link, stagger: int, redis_state: dict) -> bool:
    if not _passes_minimum_likes(post, link) or redis_state["down"]:
        return False
    if redis_state["client"] is None:
        try:
            redis_state["client"] = _redis()
        except Exception as exc:
            logger.warning("Redis unavailable for fan_out post %d: %s", post.id, exc)
            redis_state["down"] = True
            return False
    r = redis_state["client"]
    claimed, redis_ok = _claim_release_lock(r, post.id, link.fanpage_id)
    if not redis_ok:
        redis_state["down"] = True
        return False
    if not claimed:
        logger.info("Post %d: skipping fanpage %d — release lock already claimed", post.id, link.fanpage_id)
        return False
    dispatched = False
    try:
        dispatched = fanout_link(db, post, link, countdown=stagger)
        if dispatched:
            db.commit()
        return dispatched
    finally:
        if not dispatched:
            _release_claim(r, post.id, link.fanpage_id)


@celery_app.task(name="app.tasks.fan_out.create_fanout_jobs", bind=True, max_retries=2)
def create_fanout_jobs(self, post_id: int):
    """Find all active fanpages sourcing this post's IG account and create PublishJobs."""
    db = SessionLocal()
    try:
        from app.models.posts import Post, PostStatus
        from app.models.fanpage_sources import FanpageSource
        from app.models.target_fanpages import TargetFanpage
        from app.services.social_project_eligibility import project_can_generate

        post = db.query(Post).filter_by(id=post_id).first()
        if not post:
            return
        fanpage_links = (
            db.query(FanpageSource)
            .join(TargetFanpage, TargetFanpage.id == FanpageSource.fanpage_id)
            .filter(
                FanpageSource.ig_source_id == post.ig_source_id,
                FanpageSource.is_active == True,
                TargetFanpage.is_active == True,
                project_can_generate(),
            )
            .all()
        )
        created = 0
        slot = 0
        redis_state: dict = {"client": None, "down": False}
        for link in fanpage_links:
            if getattr(link, "trigger", "every_post") == "viral_only":
                logger.info("Post %d: skipping fanpage %d — link trigger is viral_only", post_id, link.fanpage_id)
                continue
            stagger = _fanpage_stagger(slot)
            if getattr(link, "minimum_likes", None) is None:
                if fanout_link(db, post, link, countdown=stagger):
                    db.commit()
                    created += 1
                    slot += 1
            elif _dispatch_thresholded_link(db, post, link, stagger, redis_state):
                created += 1
                slot += 1

        post.status = PostStatus.pending_fanout
        db.commit()
        logger.info("Post %d: created %d publish jobs for %d fanpages", post_id, created, len(fanpage_links))
    except Exception as exc:
        db.rollback()
        logger.error("Fan-out error for post %d: %s", post_id, exc, exc_info=True)
        raise self.retry(exc=exc, countdown=60)
    finally:
        db.close()


@celery_app.task(name="app.tasks.fan_out.recover_stuck_posts")
def recover_stuck_posts():
    """Re-trigger fan-out for posts stuck in 'stored' status with no publish jobs.

    Runs every 15 minutes to catch cases where fan-out was never triggered
    (e.g., worker crashed mid-chain or fan-out task was dropped from Redis).
    """
    db = SessionLocal()
    try:
        from app.models.posts import Post, PostStatus
        from app.models.publish_jobs import PublishJob
        from sqlalchemy import exists

        cutoff = datetime.now(timezone.utc) - timedelta(minutes=15)

        stuck_ids = (
            db.query(Post.id)
            .filter(
                Post.status == PostStatus.stored,
                Post.updated_at < cutoff,
                ~exists().where(PublishJob.post_id == Post.id),
            )
            .all()
        )

        for (post_id,) in stuck_ids:
            create_fanout_jobs.delay(post_id)
            logger.info("Recovery: re-triggering fan-out for stuck post %d", post_id)

        if stuck_ids:
            logger.warning("Recovery: found %d stuck stored posts — fan-out re-queued", len(stuck_ids))

    finally:
        db.close()


def _eligible_liked_links(db):
    from sqlalchemy import or_
    from app.models.fanpage_sources import FanpageSource
    from app.models.target_fanpages import TargetFanpage
    from app.services.social_project_eligibility import project_can_generate

    return db.query(FanpageSource).join(TargetFanpage, TargetFanpage.id == FanpageSource.fanpage_id).filter(
        FanpageSource.is_active == True,
        FanpageSource.minimum_likes.isnot(None),
        or_(FanpageSource.trigger.is_(None), FanpageSource.trigger != "viral_only"),
        TargetFanpage.is_active == True,
        TargetFanpage.mode1_ig_repost_enabled == True,
        project_can_generate(),
    ).all()


def _candidate_liked_posts(db, link, cutoff):
    from sqlalchemy import exists, func
    from app.models.posts import Post, PostStatus
    from app.models.publish_jobs import PublishJob

    post_time = func.coalesce(Post.taken_at, Post.crawled_at)
    has_job = exists().where(
        PublishJob.post_id == Post.id,
        PublishJob.fanpage_id == link.fanpage_id,
    )
    return db.query(Post).filter(
        Post.ig_source_id == link.ig_source_id,
        Post.latest_like_count.isnot(None),
        Post.latest_like_count >= link.minimum_likes,
        post_time >= cutoff,
        Post.status.in_([PostStatus.stored, PostStatus.pending_fanout, PostStatus.done]),
        Post.image_local_paths != "{}",
        ~has_job,
    ).order_by(post_time.desc(), Post.id.desc()).limit(_RELEASE_MAX_POSTS_PER_LINK * 10).all()


def _release_link_posts(db, r, link, cutoff, slot: int) -> tuple[int, int, bool]:
    released = 0
    attempts = 0
    for post in _candidate_liked_posts(db, link, cutoff):
        if not post.image_local_paths:
            continue
        key = _release_lock_key(post.id, link.fanpage_id)
        try:
            acquired = bool(r.set(key, "1", nx=True, ex=_RELEASE_LOCK_TTL_SECONDS))
        except Exception as exc:
            logger.warning("Redis unavailable for release lock %s: %s", key, exc)
            return released, slot, False
        if not acquired:
            continue

        attempts += 1
        dispatched = False
        try:
            dispatched = fanout_link(db, post, link, countdown=_fanpage_stagger(slot))
            if dispatched:
                db.commit()
                released += 1
                slot += 1
        except Exception:
            db.rollback()
            logger.error(
                "Error releasing liked post %d for fanpage %d",
                post.id, link.fanpage_id, exc_info=True,
            )
        finally:
            if not dispatched:
                _release_claim(r, post.id, link.fanpage_id)

        if attempts >= _RELEASE_MAX_POSTS_PER_LINK:
            break
    return released, slot, True


@celery_app.task(name="app.tasks.fan_out.release_liked_posts")
def release_liked_posts():
    """Release Mode 1/3 posts once their latest_like_count reaches minimum_likes."""
    db = SessionLocal()
    try:
        links = _eligible_liked_links(db)
        if not links:
            return
        try:
            r = _redis()
        except Exception as exc:
            logger.warning("Redis unavailable for release_liked_posts: %s", exc)
            return
        if r is None:
            logger.warning("Redis unavailable for release_liked_posts")
            return

        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=_RELEASE_LOOKBACK_HOURS)
        released = 0
        slot = 0
        for link in links:
            link_released, slot, redis_ok = _release_link_posts(db, r, link, cutoff, slot)
            released += link_released
            if not redis_ok:
                return

        if released:
            logger.info("Released %d liked posts across %d thresholded links", released, len(links))
    finally:
        db.close()
