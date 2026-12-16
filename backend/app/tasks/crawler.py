"""IG crawler — beat checks interval, then runs one source per wave step.

Anti-ban rules:
- Sleep window 01:00-06:00 WIB: skip entirely.
- Delay 30-90s random between wave steps.
- Jitter ±5 min built in via Celery countdown randomisation.

Scraper backend:
- Login-free web viewers (GramSnap → AnonyIG → IGStoryViewer).
  Redis lock ig_viewer:browser_lock prevents concurrent browser sessions.
  ViewerBusyError retries single-source tasks or defers wave steps.

Legacy "auto", "instagrapi", and "flashapi" values (per-source enum or global
scraper_mode) are treated as viewer at runtime; the DB column / enum values are
kept for backward-compat.
"""

import logging
import random
import uuid
from datetime import datetime, timezone, timedelta

import pytz
import redis

from app.tasks.celery_app import celery_app
from app.database import SessionLocal, release_read_tx
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()
WIB = pytz.timezone("Asia/Jakarta")
WAVE_KEY = "ig_crawl:wave"
WAVE_END_KEY = "ig_crawl:last_wave_end"
WAVE_TTL = 1800
WAVE_DEADLINE = 90 * 60

# Only the owner can extend or finish a wave; a delayed old step cannot alter a newer wave.
_REFRESH_WAVE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) end return 0"
_FINISH_WAVE = "if redis.call('get', KEYS[1]) == ARGV[1] then redis.call('del', KEYS[1]); redis.call('set', KEYS[2], ARGV[2]); return 1 end return 0"
_RELEASE_WAVE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"


def _wave_redis():
    return redis.from_url(settings.redis_url, decode_responses=True)


def _in_sleep_window() -> bool:
    """Return True if current WIB time is inside the no-crawl window."""
    now_wib = datetime.now(WIB)
    hour = now_wib.hour
    return settings.crawl_sleep_start_wib <= hour < settings.crawl_sleep_end_wib


def _eligible_consumer_exists(ig_source_id):
    """Return SQL EXISTS predicate for an active Mode 1/3 consumer of ig_source_id."""
    from sqlalchemy import and_, exists, or_
    from app.models.fanpage_sources import FanpageSource
    from app.models.target_fanpages import TargetFanpage
    from app.services.social_project_eligibility import project_can_generate

    return exists().where(
        FanpageSource.ig_source_id == ig_source_id,
        FanpageSource.is_active == True,
        FanpageSource.fanpage_id == TargetFanpage.id,
        TargetFanpage.is_active == True,
        TargetFanpage.mode1_ig_repost_enabled == True,
        or_(
            and_(
                or_(
                    FanpageSource.trigger.is_(None),
                    FanpageSource.trigger != "viral_only",
                ),
                project_can_generate(),
            ),
            and_(
                FanpageSource.trigger == "viral_only",
                TargetFanpage.radar_enabled == True,
            ),
        ),
    )


@celery_app.task(name="app.tasks.crawler.crawl_all_sources", bind=True, max_retries=0)
def crawl_all_sources(self, manual: bool = False):
    """Start one sequential crawl wave if due."""
    if not manual and _in_sleep_window():
        logger.info("Crawler skipped: sleep window active (WIB %02d:00-%02d:00)",
                    settings.crawl_sleep_start_wib, settings.crawl_sleep_end_wib)
        return

    r = _wave_redis()
    if r.get(WAVE_KEY):
        logger.info("wave already running")
        return

    db = SessionLocal()
    try:
        from app.models.ig_sources import IGSource
        from app.models.settings import Settings as DBSettings
        from sqlalchemy import func

        # Read interval from DB so UI changes take effect without a restart.
        if not manual:
            db_settings = db.query(DBSettings).filter_by(id=1).first()
            interval_minutes = (
                db_settings.crawl_interval_minutes
                if db_settings and db_settings.crawl_interval_minutes
                else settings.crawl_interval_minutes
            )
            last_wave_end = r.get(WAVE_END_KEY)
            last_crawl = (
                datetime.fromisoformat(last_wave_end)
                if last_wave_end else db.query(func.max(IGSource.last_checked_at)).scalar()
            )
            if last_crawl:
                if last_crawl.tzinfo is None:
                    last_crawl = last_crawl.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - last_crawl).total_seconds() / 60
                if elapsed < interval_minutes:
                    logger.debug(
                        "Crawl skipped — %.1f min elapsed, interval is %d min",
                        elapsed, interval_minutes,
                    )
                    return

        # Only crawl sources that have at least one active eligible fanpage link
        # (active fanpage with Mode 1 enabled; viral_only links also require Radar).
        # Use EXISTS to avoid join-multiplied rows (a source with N fanpages
        # would otherwise be dispatched N times even with .distinct()).
        wave_id = uuid.uuid4().hex
        if not r.set(WAVE_KEY, wave_id, nx=True, ex=WAVE_TTL):
            logger.info("wave already running")
            return
        try:
            sources = (
                db.query(IGSource)
                .filter(
                    IGSource.is_active == True,
                    _eligible_consumer_exists(IGSource.id),
                )
                .order_by(IGSource.last_checked_at.asc().nullsfirst(), IGSource.id.asc())
                .all()
            )
            ids = [source.id for source in sources]
            logger.info("Starting crawl wave %s: %d sources (manual=%s)", wave_id, len(ids), manual)
            crawl_wave_step.apply_async(
                args=[wave_id, ids, 0, manual],
                kwargs={"started_at": datetime.now(timezone.utc).timestamp()},
            )
        except Exception:
            r.eval(_RELEASE_WAVE, 1, WAVE_KEY, wave_id)
            raise

    finally:
        db.close()


@celery_app.task(name="app.tasks.crawler.crawl_single_source", bind=True, max_retries=2, soft_time_limit=420, time_limit=480)
def crawl_single_source(self, source_id: int):
    """Crawl one IG source and enqueue image-save for any new posts."""
    db = SessionLocal()
    try:
        _crawl_source(db, source_id)
    except Exception as exc:
        from app.services.ig_viewer_scraper import ViewerBusyError
        if isinstance(exc, ViewerBusyError):
            db.rollback()
            raise self.retry(exc=exc, countdown=random.randint(120, 300), max_retries=8)

        _record_crawl_error(db, source_id, exc)
        raise self.retry(exc=exc, countdown=300)
    finally:
        db.close()


def _format_crawl_error(exc: Exception) -> str:
    from app.services.ig_viewer_sanitize import sanitize_error
    from app.services.ig_viewer_scraper import ViewerScrapeError

    if isinstance(exc, ViewerScrapeError):
        tier_errors = getattr(exc, "tier_errors", None)
        if isinstance(tier_errors, dict) and tier_errors:
            details = "; ".join(
                f"{sanitize_error(str(k), limit=64)}: {sanitize_error(str(v), limit=300)}"
                for k, v in tier_errors.items()
            )
            return f"Viewer: all tiers failed ({details})"[:512]
        return sanitize_error(str(exc) or "Viewer: all tiers failed", limit=512)
    return str(exc)[:512]


def _record_crawl_error(db, source_id: int, exc: Exception) -> None:
    from app.models.ig_sources import IGSource
    from app.services.ig_viewer_scraper import ViewerScrapeError

    db.rollback()
    msg = _format_crawl_error(exc)
    if isinstance(exc, ViewerScrapeError):
        logger.warning("Viewer all tiers failed for source %s: %s", source_id, msg)
    else:
        logger.error("Error crawling @%s: %s", source_id, msg, exc_info=True)
    try:
        source = db.query(IGSource).filter_by(id=source_id).first()
        if source:
            source.last_checked_at = datetime.now(timezone.utc)
            source.last_crawl_error = msg
            db.commit()
    except Exception:
        db.rollback()


@celery_app.task(name="app.tasks.crawler.crawl_wave_step", soft_time_limit=420, time_limit=480)
def crawl_wave_step(wave_id: str, ids: list[int], index: int, manual: bool,
                    started_at: float, failed: int = 0, busy_attempts: int = 0):
    """Crawl one source, then enqueue the next step without occupying a worker."""
    r = _wave_redis()
    if not r.eval(_REFRESH_WAVE, 1, WAVE_KEY, wave_id, WAVE_TTL):
        logger.info("Crawl wave %s superseded at index %d", wave_id, index)
        return

    if index >= len(ids):
        elapsed = datetime.now(timezone.utc).timestamp() - started_at
        if r.eval(_FINISH_WAVE, 2, WAVE_KEY, WAVE_END_KEY, wave_id, datetime.now(timezone.utc).isoformat()):
            logger.info("Crawl wave %s complete: sources crawled=%d failed=%d seconds=%.1f",
                        wave_id, len(ids) - failed, failed, elapsed)
        return

    from app.services.ig_viewer_scraper import ViewerBusyError
    db = SessionLocal()
    try:
        _crawl_source(db, ids[index])
    except ViewerBusyError:
        db.rollback()
        if datetime.now(timezone.utc).timestamp() - started_at < WAVE_DEADLINE:
            logger.warning("Crawl wave %s: viewer busy for source %s (attempt %d); retrying",
                           wave_id, ids[index], busy_attempts + 1)
            crawl_wave_step.apply_async(
                args=[wave_id, ids, index, manual],
                kwargs={"started_at": started_at, "failed": failed, "busy_attempts": busy_attempts + 1},
                countdown=60,
            )
            return
        logger.warning("Crawl wave %s: 90-minute deadline reached; skipping source %s after %d busy attempts",
                       wave_id, ids[index], busy_attempts + 1)
        failed += 1
    except Exception as exc:
        _record_crawl_error(db, ids[index], exc)
        failed += 1
    finally:
        db.close()

    crawl_wave_step.apply_async(
        args=[wave_id, ids, index + 1, manual],
        kwargs={"started_at": started_at, "failed": failed},
        countdown=0 if manual else random.randint(30, 90),
    )


def _crawl_source(db, source_id: int) -> None:
    """Fetch, dedupe, save and mark one source; caller owns DB and failures."""
    from app.models.ig_sources import IGSource, ScraperBackend
    from app.models.posts import Post, MediaType, PostStatus

    source = db.query(IGSource).filter_by(id=source_id).first()
    if not source or not source.is_active:
        return

    if not db.query(_eligible_consumer_exists(source.id)).scalar():
        logger.info("Skipping crawl for @%s: no active eligible consumer", source.ig_username)
        return

    backend = source.scraper_backend or ScraperBackend.auto
    fetch_amount = random.randint(9, 15)
    medias = _fetch_medias(source, backend, db, fetch_amount)

    _ingest_mode1_medias(db, source, medias)

    # Scrape once, feed both: Also ingest into Radar if tracked
    _try_radar_ingest(db, source, medias)


def _try_radar_ingest(db, source, medias):
    from app.models.radar import RadarAccount
    from app.services.radar_ingest import ingest_medias, default_thumb_fetcher
    try:
        ig_username_lower = source.ig_username.lower()
        radar_acc = db.query(RadarAccount).filter(
            RadarAccount.ig_username.ilike(ig_username_lower),
            RadarAccount.is_active == True
        ).first()
        
        # Check if source is viral_only tracked
        from app.models.fanpage_sources import FanpageSource
        from app.models.target_fanpages import TargetFanpage
        from sqlalchemy import exists
        
        is_radar_tracked = radar_acc is not None
        if not is_radar_tracked:
            is_radar_tracked = db.query(
                exists().where(
                    FanpageSource.ig_source_id == source.id,
                    FanpageSource.is_active == True,
                    FanpageSource.trigger == 'viral_only',
                    FanpageSource.fanpage_id == TargetFanpage.id,
                    TargetFanpage.is_active == True
                )
            ).scalar()

        if is_radar_tracked:
            ingest_medias(
                db, 
                username=source.ig_username, 
                radar_account_id=radar_acc.id if radar_acc else None,
                ig_source_id=source.id,
                medias=medias,
                now=datetime.now(timezone.utc),
                thumb_fetcher=default_thumb_fetcher
            )
    except Exception as exc:
        db.rollback()
        logger.error("Error cross-ingesting to Radar for @%s: %s", source.ig_username, exc, exc_info=True)


def _extract_like_count(media) -> int | None:
    raw = getattr(media, "like_count", None)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if raw >= 0 else None


def _ingest_mode1_medias(db, source, medias) -> None:
    from app.models.posts import Post, MediaType, PostStatus

    new_count = 0
    from app.models.settings import Settings as DBSettings
    db_settings = db.query(DBSettings).filter_by(id=1).first()
    max_age_days = db_settings.max_post_age_days if db_settings and db_settings.max_post_age_days else settings.max_post_age_days
    now_utc = datetime.now(timezone.utc)
    now_naive = now_utc.replace(tzinfo=None)
    cutoff = now_utc - timedelta(days=max_age_days)
    for media in medias:
        ig_media_id = str(media.pk)
        like_count = _extract_like_count(media)

        # Refresh like counts on already-seen posts; None never overwrites a known count.
        existing = db.query(Post).filter_by(ig_media_id=ig_media_id).first()
        if existing:
            if like_count is not None:
                existing.latest_like_count = like_count
                existing.likes_checked_at = now_naive
            continue

        # Skip posts older than max_post_age_days
        taken_at = getattr(media, "taken_at", None)
        if taken_at:
            if taken_at.tzinfo is None:
                taken_at = taken_at.replace(tzinfo=timezone.utc)
            if taken_at < cutoff:
                logger.debug("Skipping old post %s from @%s (taken %s)", ig_media_id, source.ig_username, taken_at.date())
                continue

        # Smart adaptive carousel logic
        resources = getattr(media, "resources", []) or []
        images_in_post = [r for r in resources if getattr(r, "media_type", None) == 1]  # 1 = IMAGE

        if media.media_type == 8:  # ALBUM
            image_count = len(images_in_post) if images_in_post else len(resources)
            if image_count == 0:
                logger.debug("Skipping video-only album from @%s", source.ig_username)
                continue
            media_type_enum = MediaType.album if image_count >= 2 else MediaType.image
        elif media.media_type == 1:  # IMAGE
            media_type_enum = MediaType.image
        else:
            # VIDEO or REEL — skip
            continue

        caption_raw = getattr(media, "caption_text", None) or ""
        if isinstance(caption_raw, dict):
            caption_raw = caption_raw.get("text", "") or ""
        post = Post(
            ig_source_id=source.id,
            ig_media_id=ig_media_id,
            ig_post_url=f"https://www.instagram.com/p/{media.code}/",
            media_type=media_type_enum,
            original_caption=str(caption_raw),
            taken_at=media.taken_at,
            latest_like_count=like_count,
            likes_checked_at=now_naive if like_count is not None else None,
            status=PostStatus.crawled,
        )
        db.add(post)
        db.flush()  # get post.id before commit
        new_count += 1

        # Update last_seen_post_id to most recent
        if not source.last_seen_post_id:
            source.last_seen_post_id = ig_media_id

        # Enqueue image download, filtering by per-source album_image_indices
        from app.tasks.image_saver import save_post_images
        all_urls = _extract_image_urls(media)
        if media_type_enum == MediaType.album:
            indices = source.album_image_indices or [1]
            image_urls = [all_urls[i - 1] for i in indices if 1 <= i <= len(all_urls)]
            if not image_urls:
                image_urls = all_urls[:1]
        else:
            image_urls = all_urls
        post.image_source_urls = image_urls
        db.commit()
        save_post_images.delay(post.id, image_urls)

    source.last_checked_at = datetime.now(timezone.utc)
    source.last_crawl_error = None
    db.commit()

    logger.info("@%s: found %d new posts", source.ig_username, new_count)


def _resolve_effective_backend(source_backend, db):
    """Return ScraperBackend.viewer.

    All scraper modes ("auto", "instagrapi", "flashapi", "viewer") resolve to
    the login-free web viewer path.
    """
    from app.models.ig_sources import ScraperBackend
    return ScraperBackend.viewer


def _fetch_medias(source, backend, db, amount: int) -> list:
    """Fetch recent posts using the login-free web viewer path."""
    from app.services.ig_viewer_scraper import fetch_recent_posts
    ig_username = source.ig_username
    release_read_tx(db)
    return fetch_recent_posts(ig_username, amount=amount)


def _extract_image_urls(media) -> list[str]:
    """Extract all image URLs from a media object."""
    resources = getattr(media, "resources", []) or []
    if resources:
        urls = []
        for r in resources:
            url = getattr(r, "thumbnail_url", None) or getattr(r, "url", None)
            if url:
                urls.append(str(url))
        if urls:
            return urls

    # Single image
    url = getattr(media, "thumbnail_url", None) or getattr(media, "url", None)
    return [str(url)] if url else []

