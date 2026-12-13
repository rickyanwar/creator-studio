"""News copywriter tasks — turn scraped articles into per-fanpage publish jobs.

Workflow (spec Fitur 2 §B): for each scraped article, find fanpages that are
subscribed to its news source with Mode 2 enabled, AI-rewrite title + caption
per fanpage, and create a PublishJob (content_type=news_content,
status=pending_design). The article becomes 'copywritten' once every
subscribed fanpage has a job; partial failures stay 'scraped' so the sweep
retries only the missing pairs (the (article, fanpage) unique constraint and
existing-job check make this idempotent).
"""

import logging
import random
from datetime import datetime, timezone, timedelta

from app.tasks.celery_app import celery_app
from app.database import SessionLocal

# Stagger auto-rendered fanpages sharing the same article (seconds) — 1 to 25
# minutes, same pattern as fan_out.py's IG-repost stagger. Each fanpage draws
# independently (not slot * range) so the gaps don't form a predictable,
# obviously-formulaic pattern — the same photo/story shouldn't go live on
# several fanpages within seconds of each other.
_FANPAGE_STAGGER_MIN = 60
_FANPAGE_STAGGER_MAX = 1500
# Breaking news (see NewsCopy.is_breaking): still stagger fanpages sharing
# the same story a little (so it doesn't look like one bot fired N posts in
# the same instant), but nowhere near the normal band — speed matters more
# than pattern-avoidance for a story fans are actively refreshing for.
_BREAKING_STAGGER_MIN = 5
_BREAKING_STAGGER_MAX = 90


def _fanpage_stagger(slot: int, breaking: bool = False) -> int:
    if slot == 0:
        return 0
    if breaking:
        return random.randint(_BREAKING_STAGGER_MIN, _BREAKING_STAGGER_MAX)
    return random.randint(_FANPAGE_STAGGER_MIN, _FANPAGE_STAGGER_MAX)


logger = logging.getLogger(__name__)


SWEEP_REDISPATCH_SECONDS = 1800


def _redis():
    import redis
    from app.config import get_settings

    return redis.from_url(get_settings().redis_url, decode_responses=True)


_ARTICLE_LOCK_TTL = 1800  # longer than one article's copywriting run


def _article_lock_key(article_id: int) -> str:
    return f"news_copywriter:article:{article_id}"


def _acquire_article_lock(article_id: int) -> bool:
    """SET NX EX. True when acquired or when Redis is unreachable (never block news on Redis)."""
    key = _article_lock_key(article_id)
    try:
        r = _redis()
        acquired = r.set(key, "1", nx=True, ex=_ARTICLE_LOCK_TTL)
        return bool(acquired)
    except Exception as exc:
        logger.warning("Redis unreachable while acquiring article lock for %s: %s", article_id, exc)
        return True


def _release_article_lock(article_id: int) -> None:
    """DELETE the key; log and ignore Redis errors."""
    if not article_id:
        return
    key = _article_lock_key(article_id)
    try:
        r = _redis()
        r.delete(key)
    except Exception as exc:
        logger.warning("Redis unreachable while releasing article lock for %s: %s", article_id, exc)


def _subscribed_fanpages(db, news_source_id: int):
    from app.models.target_fanpages import TargetFanpage
    from app.models.fanpage_news_sources import FanpageNewsSource
    from app.services.social_project_eligibility import project_can_generate

    return (
        db.query(TargetFanpage)
        .join(FanpageNewsSource, FanpageNewsSource.fanpage_id == TargetFanpage.id)
        .filter(
            FanpageNewsSource.news_source_id == news_source_id,
            FanpageNewsSource.is_active == True,
            TargetFanpage.mode2_news_content_enabled == True,
            TargetFanpage.is_active == True,
            project_can_generate(),
        )
        .all()
    )


@celery_app.task(name="app.tasks.news_copywriter.copywrite_article", bind=True, max_retries=3)
def copywrite_article(self, article_id: int):
    if not _acquire_article_lock(article_id):
        logger.info("Copywriter: article %d is already being processed — skipping this dispatch", article_id)
        return

    db = SessionLocal()
    try:
        from app.models.scraped_articles import ScrapedArticle, ArticleStatus
        from app.models.publish_jobs import PublishJob, PublishJobStatus, ContentType
        from app.services.ai_caption import GroqRateLimitError
        from app.services.news_copywriter import generate_news_copy

        article = db.query(ScrapedArticle).filter_by(id=article_id).first()
        if not article or article.status != ArticleStatus.scraped:
            return

        from app.services.news_article_policy import mode2_article_skip_reason

        title = article.scraped_title if isinstance(article.scraped_title, str) else ""
        content = article.scraped_content if isinstance(article.scraped_content, str) else ""
        url = article.article_url if isinstance(article.article_url, str) else None
        policy_skip_reason = mode2_article_skip_reason(title, content, url)
        if policy_skip_reason:
            article.status = ArticleStatus.skipped
            article.is_processed = True
            db.commit()
            logger.info(
                "Copywriter: policy-skipped article %s (source %s, reason=%s)",
                article.id, article.news_source_id, policy_skip_reason,
            )
            return

        fanpages = _subscribed_fanpages(db, article.news_source_id)
        if not fanpages:
            # no subscriber yet — leave as 'scraped'; the sweep only dispatches
            # articles that have subscribers, so this is not re-queued hot
            return

        created = 0
        failed = 0
        slot = 0  # stagger slot index for fanpages sharing this article
        for fp in fanpages:
            existing = db.query(PublishJob).filter_by(
                source_article_id=article_id, fanpage_id=fp.id
            ).first()
            if existing:
                continue

            # Group lane: news posts per day come from the brand's Group Share settings.
            from app.services.fb_share.group_jobs import reserve_lane_slot, release_lane_slot
            lane_slot = reserve_lane_slot(db, fp.id, "news", datetime.now(timezone.utc))
            if lane_slot is None:
                logger.info("Copywriter: article %d skipped for group lane %d — daily news cap reached", article_id, fp.id)
                continue

            try:
                if fp.mode2_editorial_gate_enabled:
                    from app.services.editorial_gate import evaluate_article

                    niche = (fp.mode2_gallery_niches or [None])[0] or fp.name
                    try:
                        verdict = evaluate_article(article, niche)
                        logger.info(
                            "Copywriter: editorial gate article %d fanpage %d — "
                            "post_worthy=%s engagement=%s fact_check=%s (%s) reason=%s",
                            article_id, fp.id, verdict.post_worthy, verdict.engagement,
                            verdict.fact_check, verdict.fact_check_note, verdict.reason,
                        )
                        if not verdict.post_worthy:
                            continue
                    except Exception as exc:
                        # Keep the normal copy/design fallback on an editorial AI error.
                        logger.warning(
                            "Copywriter: editorial gate failed for article %d fanpage %d — letting it through: %s",
                            article_id, fp.id, exc,
                        )

                from app.services.news_dedup import find_duplicate_job
                try:
                    duplicate = find_duplicate_job(db, fp, article)
                except Exception as exc:
                    # A flaky AI call must not block news; same policy as the editorial gate.
                    logger.warning("Copywriter: same-story check failed for article %d fanpage %d — letting it through: %s",
                                   article_id, fp.id, exc)
                    duplicate = None
                if duplicate is not None:
                    logger.info("Copywriter: article %d fanpage %d skipped — same story as job %d", article_id, fp.id, duplicate.id)
                    continue

                try:
                    copy = generate_news_copy(fp, article)
                except GroqRateLimitError:
                    logger.warning("Copywriter: rate limited on article %d fanpage %d — retrying later", article_id, fp.id)
                    raise self.retry(countdown=120)
                except Exception as exc:
                    failed += 1
                    logger.error("Copywriter: article %d fanpage %d failed: %s", article_id, fp.id, exc)
                    continue

                from app.services.design_images import resolve_template

                template = resolve_template(db, copy.category, fanpage=fp)
                logger.info(
                    "Copywriter: article %d fanpage %d classified '%s' → template %s",
                    article_id, fp.id, copy.category, template.id if template else None,
                )
                job = PublishJob(
                    fanpage_id=fp.id,
                    post_id=None,
                    content_type=ContentType.news_content,
                    source_article_id=article_id,
                    design_title=copy.title,
                    design_subtitle=copy.subtitle,
                    ai_generated_caption=copy.caption,
                    ai_provider_used=copy.provider,
                    design_template_id=template.id if template else None,
                    status=PublishJobStatus.pending_design,
                    is_breaking=copy.is_breaking,
                )
                db.add(job)
                db.commit()
            finally:
                # With or without a job: once committed, the job's group-job marker counts instead.
                release_lane_slot(lane_slot)
            created += 1
            from app.services.event_days import is_event_window
            today = datetime.now(timezone.utc).date()
            is_live_event = is_event_window(db, fp, today)
            breaking_or_event = bool(copy.is_breaking or is_live_event)

            if breaking_or_event:
                logger.info("Copywriter: article %d fanpage %d flagged BREAKING/EVENT — will skip normal publish pacing", article_id, fp.id)

            # Auto mode: render (staggered so fanpages sharing this article
            # don't all publish within seconds of each other); review mode
            # waits for the designer. Breaking news gets a much shorter
            # stagger — speed matters more than pattern-avoidance here, see
            # _fanpage_stagger.
            from app.models.target_fanpages import PublishMode
            if fp.mode2_publish_mode == PublishMode.auto:
                from app.tasks.design_renderer import render_design
                from app.services.engine_router import render_queue_for
                stagger = _fanpage_stagger(slot, breaking=breaking_or_event)
                q = render_queue_for(db, fp, "news")
                if q == "visual":
                    pass  # Fair visual dispatcher picks it up one at a time
                elif q:
                    render_design.apply_async(args=[job.id], countdown=stagger, queue=q)
                else:
                    render_design.apply_async(args=[job.id], countdown=stagger)
                slot += 1

        if not failed:
            article.status = ArticleStatus.copywritten
            article.is_processed = True
            db.commit()

        logger.info(
            "Copywriter: article %d — %d fanpages, %d jobs created, %d failed",
            article_id, len(fanpages), created, failed,
        )

    except Exception as exc:
        from celery.exceptions import Retry, MaxRetriesExceededError
        if isinstance(exc, (Retry, MaxRetriesExceededError)):
            raise
        db.rollback()
        logger.error("Copywriter: article %d error: %s", article_id, exc, exc_info=True)
        raise self.retry(exc=exc, countdown=300)
    finally:
        db.close()
        _release_article_lock(article_id)


@celery_app.task(name="app.tasks.news_copywriter.copywrite_pending_articles")
def copywrite_pending_articles():
    """Sweep: dispatch copywriting for scraped articles that have subscribers.

    Catches articles scraped before a fanpage subscribed, dropped tasks, and
    partial failures. Runs every 5 minutes; only articles older than 2 minutes
    are picked up so the direct scraper-dispatched task usually wins.
    """
    db = SessionLocal()
    try:
        from app.models.scraped_articles import ScrapedArticle, ArticleStatus
        from app.models.news_sources import NewsSource
        from app.models.fanpage_news_sources import FanpageNewsSource
        from app.models.target_fanpages import TargetFanpage
        from app.services.social_project_eligibility import project_can_generate

        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)

        articles = (
            db.query(ScrapedArticle.id)
            .join(NewsSource, NewsSource.id == ScrapedArticle.news_source_id)
            .join(FanpageNewsSource, FanpageNewsSource.news_source_id == NewsSource.id)
            .join(TargetFanpage, TargetFanpage.id == FanpageNewsSource.fanpage_id)
            .filter(
                ScrapedArticle.status == ArticleStatus.scraped,
                ScrapedArticle.scraped_at < cutoff,
                FanpageNewsSource.is_active == True,
                TargetFanpage.mode2_news_content_enabled == True,
                TargetFanpage.is_active == True,
                project_can_generate(),
            )
            .distinct()
            .limit(20)
            .all()
        )

        # A slow 9Router left one article queued 11 times (2026-11-06): re-dispatch an article
        # at most once per SWEEP_REDISPATCH_SECONDS; a dropped task is still retried after that.
        try:
            r = _redis()
        except Exception:
            r = None
        dispatched = 0
        for (article_id,) in articles:
            if r is not None:
                try:
                    if not r.set(f"copywriter:sweep:{article_id}", 1, nx=True, ex=SWEEP_REDISPATCH_SECONDS):
                        continue
                except Exception:
                    pass  # Redis hiccup: dispatch anyway, duplicates are no-ops
            copywrite_article.delay(article_id)
            dispatched += 1

        if dispatched:
            logger.info("Copywriter sweep: dispatched %d pending articles", dispatched)
    finally:
        db.close()
