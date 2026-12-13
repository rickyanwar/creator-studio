"""News scraper tasks — crawl configured news sources on their own intervals.

Beat ticks every minute; each source self-throttles using its
scrape_interval_minutes vs last_scraped_at, so interval changes in the UI
take effect immediately (same pattern as the IG crawler).
"""

import logging
import random
import time
from datetime import datetime, timezone, timedelta

from sqlalchemy.exc import IntegrityError

from app.tasks.celery_app import celery_app
from app.database import SessionLocal

# Polite delay between article fetches (seconds)
_ARTICLE_DELAY_MIN = 5
_ARTICLE_DELAY_MAX = 15
# Cap per run so one source can't monopolise the worker
_MAX_NEW_ARTICLES_PER_RUN = 10

logger = logging.getLogger(__name__)


def is_source_in_event_window(db, source, day) -> bool:
    """True if ANY subscribed active fanpage for this source is in an event window on `day`."""
    try:
        from app.models.fanpage_news_sources import FanpageNewsSource
        from app.models.target_fanpages import TargetFanpage
        from app.services.event_days import is_event_window

        fanpages = (
            db.query(TargetFanpage)
            .join(FanpageNewsSource, FanpageNewsSource.fanpage_id == TargetFanpage.id)
            .filter(
                FanpageNewsSource.news_source_id == source.id,
                FanpageNewsSource.is_active == True,
                TargetFanpage.is_active == True,
            )
            .all()
        )
        return any(is_event_window(db, fp, day) for fp in fanpages)
    except Exception as exc:
        logger.warning("is_source_in_event_window failed for source %s: %s", getattr(source, "id", None), exc)
        return False


def effective_scrape_interval_minutes(db, source, now: datetime | None = None) -> int:
    """Effective scrape interval in minutes: min(scrape_interval_minutes, 15) during event windows."""
    base = source.scrape_interval_minutes or 60
    today = (now or datetime.now(timezone.utc)).date()
    if is_source_in_event_window(db, source, today):
        return min(base, 15)
    return base


@celery_app.task(name="app.tasks.news_scraper.scrape_all_sources")
def scrape_all_sources():
    """Dispatch a scrape task for every active source whose interval has elapsed."""
    db = SessionLocal()
    try:
        from app.models.news_sources import NewsSource

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        sources = db.query(NewsSource).filter(NewsSource.is_active == True).all()

        for source in sources:
            eff_mins = effective_scrape_interval_minutes(db, source, datetime.now(timezone.utc))
            interval = timedelta(minutes=eff_mins)
            if source.last_scraped_at and now - source.last_scraped_at < interval:
                continue
            scrape_source.delay(source.id)
            logger.info("News scraper: dispatched source %d (%s) [interval %dm]", source.id, source.name, eff_mins)
    finally:
        db.close()


@celery_app.task(name="app.tasks.news_scraper.scrape_source", bind=True, max_retries=1)
def scrape_source(self, source_id: int):
    """Scrape one news source and store any new articles.

    render_mode="rss": category_url is a feed URL — one fetch returns every
    item's title/content/image/date already, no per-article fetch (see
    _collect_rss_items). Everything else: category page → article links →
    per-article CSS-selector fetch (see _collect_selector_articles)."""
    db = SessionLocal()
    try:
        from app.models.news_sources import NewsSource, RenderMode
        from app.services import news_scraper as engine

        source = db.query(NewsSource).filter_by(id=source_id).first()
        if not source or not source.is_active:
            return

        # Stamp immediately so a failing source still respects its interval
        source.last_scraped_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()

        if source.render_mode == RenderMode.rss:
            extracted_list, link_count, fetch_error = _collect_rss_items(engine, source)
        else:
            extracted_list, link_count, fetch_error = _collect_selector_articles(engine, source)

        if fetch_error:
            source.last_scrape_error = fetch_error[:512]
            db.commit()
            logger.error("News scraper: source %d fetch failed: %s", source_id, fetch_error)
            return

        if not extracted_list:
            # Not an error: the collectors only reach here after successfully
            # fetching the category page/feed and matching links/items — this
            # branch means every one of them is already in scraped_articles,
            # i.e. nothing NEW got published since the last check. For an
            # hourly-interval source that's routine, not a failure, and
            # shouldn't be surfaced as one — a source can otherwise flip
            # between "fine" and "error" every cycle purely based on whether
            # anything happened to publish that hour, which reads as a
            # persistent scraper problem when the scraper is actually healthy.
            source.last_scrape_error = None
            db.commit()
            logger.info("News scraper: source %d — no new articles since last check (%d links/items seen)", source_id, link_count)
            return

        saved, skipped_old, errors = _save_extracted_articles(db, source, extracted_list)

        source.last_scrape_error = ("; ".join(errors))[:512] if errors else None
        db.commit()

        logger.info(
            "News scraper: source %d (%s) — %d links, %d new, %d saved, %d skipped (>%dd old)",
            source_id, source.name, link_count, len(extracted_list), saved, skipped_old, source.max_age_days,
        )

    except Exception as exc:
        db.rollback()
        logger.error("News scraper: source %d failed: %s", source_id, exc, exc_info=True)
        raise self.retry(exc=exc, countdown=300)
    finally:
        db.close()


def _collect_selector_articles(engine, source):
    """CSS-selector path: category page -> links -> per-article fetch+extract.
    Returns (extracted_list, link_count, fetch_error)."""
    try:
        html = engine.fetch_html(source.category_url, source.render_mode.value)
        links = engine.extract_article_links(
            html, source.category_url,
            source.article_list_selector, source.article_link_attribute,
        )
    except Exception as exc:
        return [], 0, str(exc)

    if not links:
        return [], 0, "article_list_selector matched no links"

    return _fetch_selector_articles(engine, source, links), len(links), None


def _fetch_selector_articles(engine, source, links):
    from app.models.scraped_articles import ScrapedArticle

    db = SessionLocal()
    try:
        existing = {
            url for (url,) in
            db.query(ScrapedArticle.article_url).filter(ScrapedArticle.article_url.in_(links)).all()
        }
    finally:
        db.close()

    new_links = [u for u in links if u not in existing][:_MAX_NEW_ARTICLES_PER_RUN]

    extracted_list = []
    for url in new_links:
        time.sleep(random.randint(_ARTICLE_DELAY_MIN, _ARTICLE_DELAY_MAX))
        try:
            article_html = engine.fetch_html(url, source.render_mode.value)
            extracted = engine.extract_article(
                article_html, url,
                source.title_selector, source.content_selector,
                source.image_selector, source.date_selector,
            )
        except Exception as exc:
            logger.warning("News scraper: article fetch failed %s: %s", url, exc)
            extracted = engine.ExtractedArticle(url=url, errors=[str(exc)])
        extracted_list.append(extracted)
    return extracted_list


def _collect_rss_items(engine, source):
    """RSS path: one feed fetch returns every item fully populated already.
    Returns (extracted_list, link_count, fetch_error)."""
    try:
        xml = engine.fetch_rss(source.category_url)
        items = engine.extract_rss_items(xml)
    except Exception as exc:
        return [], 0, str(exc)

    if not items:
        return [], 0, "feed had no <item> entries"

    from app.models.scraped_articles import ScrapedArticle

    urls = [it.url for it in items]
    db = SessionLocal()
    try:
        existing = {
            url for (url,) in
            db.query(ScrapedArticle.article_url).filter(ScrapedArticle.article_url.in_(urls)).all()
        }
    finally:
        db.close()

    new_items = [it for it in items if it.url not in existing][:_MAX_NEW_ARTICLES_PER_RUN]
    return new_items, len(items), None


def _save_skipped_article(db, source, extracted, *, policy_exclusion: bool = False):
    """Persist a ScrapedArticle(status=skipped) dedup record with IntegrityError safety.

    Policy exclusions have completed Mode 2 processing. Keep their title,
    content, image URL, and publish timestamp for Mode 4 (which ignores status).
    """
    from app.models.scraped_articles import ScrapedArticle, ArticleStatus

    row = ScrapedArticle(
        news_source_id=source.id,
        article_url=extracted.url,
        scraped_title=extracted.title or "(extraction failed)",
        scraped_content=extracted.content or "",
        scraped_image_url=getattr(extracted, "image_url", None) if policy_exclusion else None,
        article_published_at=getattr(extracted, "published_at", None) if policy_exclusion else None,
        is_processed=policy_exclusion,
        status=ArticleStatus.skipped,
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # already saved by a concurrent run — fine, same outcome
        return None
    return row


def _save_failed_article(db, source, extracted, reason: str) -> None:
    """Persist a stub row (status=skipped) for a URL that was genuinely
    fetched and attempted but couldn't be extracted (e.g. a duplicate/thin
    page with no real article body — confirmed live on a RacingNews365 URL
    that renders as a bare "Most read" grid, no content-fields container at
    all). Without this, a permanently-broken URL is never saved, so it keeps
    matching the category page's link list and gets retried — and re-logged
    as a scrape error — on every single future cycle forever. Saving it
    (even with empty title/content, which the NOT NULL columns tolerate)
    makes it match the same existing-URL dedup check a successful scrape
    uses, so it naturally stops being retried after this one attempt."""
    _save_skipped_article(db, source, extracted)


def _save_extracted_articles(db, source, extracted_list):
    """Shared save path for both scrape modes: dedup already done by the
    collectors above (against ALL matched links); max_age filtering, Mode 2
    editorial policy filtering, and the actual ScrapedArticle insert +
    copywriter dispatch happen here."""
    from app.models.scraped_articles import ScrapedArticle
    from app.services.news_article_policy import mode2_article_skip_reason

    saved = 0
    skipped_old = 0
    errors: list[str] = []
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    max_age = timedelta(days=source.max_age_days)

    for extracted in extracted_list:
        if extracted.skip_reason:
            # Video content etc. — never had an article to extract, so this
            # isn't a scrape failure and shouldn't show up as one. Not saved
            # as a ScrapedArticle either (title/content are NOT NULL and
            # there's genuinely nothing to put there), so a video URL still
            # already-scraped this cycle will naturally stop being re-matched
            # once it rotates off the category page's own recent-items list.
            logger.info("News scraper: skipping %s — %s", extracted.url, extracted.skip_reason)
            continue
        if extracted.errors and (not extracted.title or not extracted.content):
            errors.append(f"{extracted.url}: {'; '.join(extracted.errors)}")
            if extracted.permanent_failure:
                _save_failed_article(db, source, extracted, "; ".join(extracted.errors))
            continue
        if not extracted.title or not extracted.content:
            errors.append(f"{extracted.url}: missing {'title' if not extracted.title else 'content'}")
            if extracted.permanent_failure:
                _save_failed_article(db, source, extracted, "missing title/content")
            continue

        # Unknown publish date (selector/meta missing or unparseable) fails
        # open — we'd rather copywrite an occasional old article than
        # silently drop fresh ones because date extraction is unreliable.
        if extracted.published_at is not None and now - extracted.published_at > max_age:
            skipped_old += 1
            logger.info(
                "News scraper: skipping article older than %dd (published %s): %s",
                source.max_age_days, extracted.published_at.date(), extracted.url,
            )
            continue

        title = extracted.title if isinstance(extracted.title, str) else ""
        content = extracted.content if isinstance(extracted.content, str) else ""
        url = extracted.url if isinstance(extracted.url, str) else None
        policy_skip_reason = mode2_article_skip_reason(title, content, url)
        if policy_skip_reason:
            skipped_article = _save_skipped_article(db, source, extracted, policy_exclusion=True)
            article_id = skipped_article.id if skipped_article is not None else None
            logger.info(
                "News scraper: policy-skipped article %s (source %s, reason=%s)",
                article_id, source.id, policy_skip_reason,
            )
            continue

        article = ScrapedArticle(
            news_source_id=source.id,
            article_url=extracted.url,
            scraped_title=extracted.title,
            scraped_content=extracted.content,
            scraped_image_url=extracted.image_url,
            article_published_at=extracted.published_at,
        )
        db.add(article)
        try:
            db.commit()
        except IntegrityError:
            # a concurrent run of this source saved the URL first
            db.rollback()
            continue
        saved += 1

        # Push to the News Copywriter queue (Phase 2C)
        from app.tasks.news_copywriter import copywrite_article
        copywrite_article.delay(article.id)

    return saved, skipped_old, errors
