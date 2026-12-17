"""Keep the same gallery photo from showing up on many cards within a few days."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import update

from app.models.gallery import GalleryImage

logger = logging.getLogger(__name__)

RECENT_USE_DAYS = 7


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def recent_use(row: Any, now: datetime | None = None) -> datetime:
    """When the photo was last on a card; datetime.min when that is longer ago than the window."""
    used = getattr(row, "last_used_at", None)
    if not isinstance(used, datetime):
        return datetime.min
    used = used.astimezone(timezone.utc).replace(tzinfo=None) if used.tzinfo else used
    return used if used >= (now or _utcnow()) - timedelta(days=RECENT_USE_DAYS) else datetime.min


def fresh_first(rows: Iterable[Any]) -> list[Any]:
    """Stable order: rows without a recent use keep their order, then the recently used ones, oldest use first."""
    now = _utcnow()
    return sorted(rows, key=lambda row: recent_use(row, now))


def fresh_photos_first(db: Any, photos: Sequence[Any]) -> tuple[Any, ...]:
    """`fresh_first` for SourcePhoto objects. A photo without a gallery id counts as fresh."""
    ids = sorted({p.gallery_image_id for p in photos if isinstance(p.gallery_image_id, int)})
    if len(photos) < 2 or not ids or not callable(getattr(db, "query", None)):
        return tuple(photos)
    try:
        used = dict(db.query(GalleryImage.id, GalleryImage.last_used_at).filter(GalleryImage.id.in_(ids)).all())
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("photo usage lookup failed: %s", exc)
        return tuple(photos)
    now, oldest = _utcnow(), datetime.min

    def _used_at(photo: Any) -> datetime:
        value = used.get(photo.gallery_image_id)
        return value if isinstance(value, datetime) and value >= now - timedelta(days=RECENT_USE_DAYS) else oldest

    return tuple(sorted(photos, key=_used_at))


def mark_used(db: Any, photos: Iterable[Any]) -> None:
    """Record the photos a card is built from, so the next card of any brand prefers another one."""
    ids = sorted({p.gallery_image_id for p in photos if p is not None and isinstance(p.gallery_image_id, int)})
    if not ids or not callable(getattr(db, "execute", None)):
        return
    try:
        db.execute(
            update(GalleryImage).where(GalleryImage.id.in_(ids)).values(is_used=True, last_used_at=_utcnow())
            .execution_options(synchronize_session=False)
        )
        db.commit()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("photo usage could not be saved: %s", exc)
        db.rollback()
