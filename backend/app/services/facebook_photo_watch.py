"""Which Facebook photos of a source with ``minimum_likes`` are checked when.

Owner 2026-12-19: a photo is checked again until 30 hours after its first check, then it expires. The page grid shows
only about 8 photos, so a photo is remembered here and stays on the list after newer ones pushed it off the grid.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.exc import IntegrityError

from app.models.facebook_photo_watches import FacebookPhotoWatch
from app.services.facebook_photo_source import FacebookPhotoCandidate

logger = logging.getLogger(__name__)

WATCH_PERIOD = timedelta(hours=30)
# Reactions grow fastest in the first hours; one check takes 10 to 40 seconds.
EARLY_PERIOD = timedelta(hours=6)
EARLY_INTERVAL = timedelta(hours=1)
LATE_INTERVAL = timedelta(hours=3)
# The sweep runs every 30 minutes and takes minutes itself: without slack an hourly check would slip to 1.5 hours.
INTERVAL_SLACK = timedelta(minutes=10)


def is_expired(watch: FacebookPhotoWatch, now: datetime) -> bool:
    return watch.first_checked_at is not None and now - watch.first_checked_at >= WATCH_PERIOD


def is_due(watch: FacebookPhotoWatch, now: datetime) -> bool:
    if watch.first_checked_at is None or watch.last_checked_at is None:
        return True
    if is_expired(watch, now):
        return False
    interval = EARLY_INTERVAL if now - watch.first_checked_at < EARLY_PERIOD else LATE_INTERVAL
    return now - watch.last_checked_at >= interval - INTERVAL_SLACK


def remember(db, source_id: int, candidates: list[FacebookPhotoCandidate]) -> None:
    """Store the grid's photos; a known one only gets its fresh signed image URL."""
    if not candidates:
        return
    known = {
        watch.fbid: watch
        for watch in db.query(FacebookPhotoWatch).filter(
            FacebookPhotoWatch.source_id == source_id, FacebookPhotoWatch.fbid.in_([c.fbid for c in candidates]),
        )
    }
    for candidate in candidates:
        watch = known.get(candidate.fbid)
        if watch is None:
            watch = FacebookPhotoWatch(source_id=source_id, fbid=candidate.fbid)
            db.add(watch)
        watch.image_url, watch.alt_text = candidate.image_url, candidate.alt_text or ""
        watch.viewer_width, watch.viewer_height = candidate.viewer_size or (None, None)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # a concurrent sweep stored the same photo; the next sweep sees it
        logger.info("Facebook photo: source %d photos were stored by another sweep", source_id)


def watched(db, source_id: int, skip_fbids: set[str], now: datetime) -> list[FacebookPhotoWatch]:
    """This source's photos that are neither used nor expired, in the order they were found."""
    rows = (
        db.query(FacebookPhotoWatch)
        .filter(
            FacebookPhotoWatch.source_id == source_id,
            (FacebookPhotoWatch.first_checked_at.is_(None)) | (FacebookPhotoWatch.first_checked_at > now - WATCH_PERIOD),
        )
        .order_by(FacebookPhotoWatch.id.asc())
        .all()
    )
    return [watch for watch in rows if watch.fbid not in skip_fbids]


def due_for_check(watches: list[FacebookPhotoWatch], minimum: int, now: datetime) -> list[FacebookPhotoWatch]:
    """Photos that need a new count: never checked first, then the longest unchecked."""
    due = [w for w in watches if (w.last_count is None or w.last_count < minimum) and is_due(w, now)]
    return sorted(due, key=lambda w: (w.last_checked_at is not None, w.last_checked_at or now, w.id))


def record_check(db, watch_id: int, count: int | None, now: datetime) -> None:
    """Every attempt counts as a check; an unreadable count keeps the older number."""
    watch = db.get(FacebookPhotoWatch, watch_id)
    if watch is None:  # the source was deleted meanwhile
        return
    watch.first_checked_at = watch.first_checked_at or now
    watch.last_checked_at = now
    if count is not None:
        watch.last_count = count
    db.commit()


def to_candidate(watch: FacebookPhotoWatch) -> FacebookPhotoCandidate:
    size = (watch.viewer_width, watch.viewer_height)
    return FacebookPhotoCandidate(
        fbid=watch.fbid, image_url=watch.image_url, alt_text=watch.alt_text or "", viewer_size=size if all(size) else None,
    )
