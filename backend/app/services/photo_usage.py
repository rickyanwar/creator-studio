"""Keep the same gallery photo from showing up on many cards within a few days."""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Iterable, Sequence

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import and_, case, func, or_, update

from app.models.gallery import GalleryImage

logger = logging.getLogger(__name__)

RECENT_USE_DAYS = 7
FAVORITE_MAX_AGE_DAYS = 365


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _as_naive_utc(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    return datetime.min


def recent_use(row: Any, now: datetime | None = None) -> datetime:
    """When the photo was last on a card; datetime.min when that is longer ago than the window."""
    used = getattr(row, "last_used_at", None)
    if not isinstance(used, datetime):
        return datetime.min
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    used = used.astimezone(timezone.utc).replace(tzinfo=None) if used.tzinfo else used
    return used if used >= ref_now - timedelta(days=RECENT_USE_DAYS) else datetime.min


def is_preferred(row: Any, now: datetime | None = None) -> bool:
    """True when a favorite photo is non-archival, recent enough, and not from an earlier season."""
    if getattr(row, "is_favorite", False) is not True:
        return False
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    attrs = getattr(row, "attributes", None)
    if isinstance(attrs, dict):
        if attrs.get("archival_photo") is True:
            return False
        event = attrs.get("event")
        if isinstance(event, dict):
            raw_year = event.get("year")
            if raw_year is not None and not isinstance(raw_year, bool):
                try:
                    if int(raw_year) < ref_now.year - 1:
                        return False
                except (TypeError, ValueError):
                    pass
    photo_date = getattr(row, "captured_at", None)
    if photo_date is None:
        photo_date = getattr(row, "downloaded_at", None)
    when = _as_naive_utc(photo_date)
    if when == datetime.min:
        return False
    return when >= ref_now - timedelta(days=FAVORITE_MAX_AGE_DAYS)


def favorite_first_clause(now: datetime | None = None):
    """SQL ORDER BY clause:
    0 = eligible favorite not used within RECENT_USE_DAYS
    1 = any other photo not used within RECENT_USE_DAYS
    2 = any photo used within RECENT_USE_DAYS
    """
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    fav_cutoff = ref_now - timedelta(days=FAVORITE_MAX_AGE_DAYS)
    recent_cutoff = ref_now - timedelta(days=RECENT_USE_DAYS)
    not_recent = or_(
        GalleryImage.last_used_at.is_(None),
        GalleryImage.last_used_at < recent_cutoff,
    )
    return case(
        (
            and_(
                GalleryImage.is_favorite.is_(True),
                func.coalesce(GalleryImage.captured_at, GalleryImage.downloaded_at) >= fav_cutoff,
                not_recent,
            ),
            0,
        ),
        (not_recent, 1),
        else_=2,
    )


def fresh_first(rows: Iterable[Any]) -> list[Any]:
    """Stable order: unused preferred favorites first, then other unused photos, then recent uses oldest-first."""
    now = _utcnow()

    def _key(row: Any) -> tuple[datetime, int]:
        used = recent_use(row, now)
        pref = 0 if (used == datetime.min and is_preferred(row, now)) else 1
        return (used, pref)

    return sorted(rows, key=_key)


def fresh_photos_first(db: Any, photos: Sequence[Any]) -> tuple[Any, ...]:
    """`fresh_first` for SourcePhoto objects. A photo without a gallery id counts as fresh."""
    ids = sorted({
        p.gallery_image_id for p in photos
        if isinstance(p.gallery_image_id, int) and not isinstance(p.gallery_image_id, bool)
    })
    if len(photos) < 2 or not ids or not callable(getattr(db, "query", None)):
        return tuple(photos)
    try:
        rows = (
            db.query(
                GalleryImage.id,
                GalleryImage.last_used_at,
                GalleryImage.is_favorite,
                GalleryImage.captured_at,
                GalleryImage.downloaded_at,
                GalleryImage.attributes,
            )
            .filter(GalleryImage.id.in_(ids))
            .all()
        )
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("photo usage lookup failed: %s", exc)
        return tuple(photos)
    by_id: dict[int, Any] = {}
    for r in rows:
        if hasattr(r, "id"):
            by_id[r.id] = r
        elif isinstance(r, (tuple, list)) and len(r) >= 6:
            by_id[r[0]] = SimpleNamespace(
                id=r[0],
                last_used_at=r[1],
                is_favorite=r[2],
                captured_at=r[3],
                downloaded_at=r[4],
                attributes=r[5],
            )
        elif isinstance(r, (tuple, list)) and len(r) >= 2:
            by_id[r[0]] = SimpleNamespace(id=r[0], last_used_at=r[1], is_favorite=False)
    now = _utcnow()

    def _key(photo: Any) -> tuple[datetime, int]:
        row = by_id.get(photo.gallery_image_id)
        used = recent_use(row, now)
        pref = 0 if (used == datetime.min and is_preferred(row, now)) else 1
        return (used, pref)

    return tuple(sorted(photos, key=_key))


def mark_used(db: Any, photos: Iterable[Any]) -> None:
    """Record the photos a card is built from, so the next card of any brand prefers another one."""
    ids = sorted({
        p.gallery_image_id for p in photos
        if p is not None and isinstance(p.gallery_image_id, int) and not isinstance(p.gallery_image_id, bool)
    })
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
