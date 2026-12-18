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
MIN_CHECKED_POOL = 3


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


def _is_fresh_non_archival(row: Any, ref_now: datetime) -> bool:
    attrs = getattr(row, "attributes", None)
    if isinstance(attrs, dict) and attrs.get("archival_photo") is True:
        return False
    photo_date = getattr(row, "captured_at", None)
    if photo_date is None:
        photo_date = getattr(row, "downloaded_at", None)
    when = _as_naive_utc(photo_date)
    if when == datetime.min:
        return False
    return when >= ref_now - timedelta(days=FAVORITE_MAX_AGE_DAYS)


def is_preferred(row: Any, now: datetime | None = None) -> bool:
    """True when a favorite photo is non-archival, recent enough, and not from an earlier season."""
    if getattr(row, "is_favorite", False) is not True:
        return False
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    attrs = getattr(row, "attributes", None)
    if isinstance(attrs, dict):
        event = attrs.get("event")
        if isinstance(event, dict):
            raw_year = event.get("year")
            if raw_year is not None and not isinstance(raw_year, bool):
                try:
                    if int(raw_year) < ref_now.year - 1:
                        return False
                except (TypeError, ValueError):
                    pass
    return _is_fresh_non_archival(row, ref_now)


def is_checked(row: Any, now: datetime | None = None) -> bool:
    """True when a human reviewed the photo and it is non-archival and within FAVORITE_MAX_AGE_DAYS."""
    if not isinstance(getattr(row, "reviewed_at", None), datetime):
        return False
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    return _is_fresh_non_archival(row, ref_now)


def is_human_approved(row: Any) -> bool:
    """True when a person marked the photo as checked or favorite, whatever its age."""
    return getattr(row, "is_favorite", False) is True or isinstance(getattr(row, "reviewed_at", None), datetime)


def pool_order(*order_cols: Any, now: datetime | None = None) -> tuple[Any, ...]:
    """SQL ORDER BY expressions for one query (Postgres and SQLite):
    1. Non-recent before recent (last_used_at IS NULL or older than RECENT_USE_DAYS)
    2. Window rank within (recent, favorite), placing checked non-favorites before unchecked
       and ordering each partition by `order_cols`
    3. Preferred favorites before others, so favorites and others alternate (F, O, F, O ...)

    The SQL ignores `attributes.archival_photo` (and `attributes.event.year`); Python helpers
    enforce them when building final candidate pools.
    """
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    fav_cutoff = ref_now - timedelta(days=FAVORITE_MAX_AGE_DAYS)
    recent_cutoff = ref_now - timedelta(days=RECENT_USE_DAYS)
    not_recent = or_(
        GalleryImage.last_used_at.is_(None),
        GalleryImage.last_used_at < recent_cutoff,
    )
    fresh_date = func.coalesce(GalleryImage.captured_at, GalleryImage.downloaded_at) >= fav_cutoff
    recent_bucket = case((not_recent, 0), else_=1)
    fav_bucket = case(
        (and_(not_recent, GalleryImage.is_favorite.is_(True), fresh_date), 0),
        else_=1,
    )
    checked_last = case(
        (and_(GalleryImage.reviewed_at.is_not(None), fresh_date), 0),
        else_=1,
    )
    rank_in_group = func.row_number().over(
        partition_by=[recent_bucket, fav_bucket],
        order_by=[checked_last, *order_cols],
    )
    return (recent_bucket, rank_in_group, fav_bucket)


def fresh_first(rows: Iterable[Any], now: datetime | None = None) -> list[Any]:
    """Alternate preferred favorites with other unused photos (checked before rest), then recent uses oldest-first."""
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    fav: list[Any] = []
    checked: list[Any] = []
    rest: list[Any] = []
    recent: list[tuple[datetime, Any]] = []

    for row in rows:
        used = recent_use(row, ref_now)
        if used != datetime.min:
            recent.append((used, row))
        elif is_preferred(row, ref_now):
            fav.append(row)
        elif is_checked(row, ref_now):
            checked.append(row)
        else:
            rest.append(row)

    others = [*checked, *rest]
    mixed: list[Any] = []
    for fav_row, other_row in zip(fav, others):
        mixed.append(fav_row)
        mixed.append(other_row)
    if len(fav) > len(others):
        mixed.extend(fav[len(others):])
    elif len(others) > len(fav):
        mixed.extend(others[len(fav):])

    recent.sort(key=lambda item: item[0])
    mixed.extend(row for _, row in recent)
    return mixed


def keep_checked(rows: Iterable[Any], now: datetime | None = None) -> list[Any]:
    """Drop non-recent unchecked/non-favorite (REST) rows when at least MIN_CHECKED_POOL CHECKED rows exist."""
    ref_now = _as_naive_utc(now) if now is not None else _utcnow()
    rows_list = list(rows)

    checked_count = 0
    is_rest_flags: list[bool] = []
    for row in rows_list:
        if recent_use(row, ref_now) != datetime.min or is_preferred(row, ref_now):
            is_rest_flags.append(False)
        elif is_checked(row, ref_now):
            checked_count += 1
            is_rest_flags.append(False)
        else:
            is_rest_flags.append(True)

    if checked_count < MIN_CHECKED_POOL:
        return rows_list
    return [row for row, is_rest in zip(rows_list, is_rest_flags) if not is_rest]


def approved_photos_first(db: Any, photos: Sequence[Any]) -> list[Any]:
    """Photos a person checked or liked before the others, both in the caller's order.

    The photo plan only looks at upright photos, so its pick must not shut out a checked landscape photo.
    """
    ids = {p.gallery_image_id for p in photos if isinstance(p.gallery_image_id, int) and not isinstance(p.gallery_image_id, bool)}
    if len(photos) < 2 or not ids or not callable(getattr(db, "query", None)):
        return list(photos)
    try:
        approved = {
            row[0] for row in db.query(GalleryImage.id)
            .filter(GalleryImage.id.in_(ids), or_(GalleryImage.is_favorite.is_(True), GalleryImage.reviewed_at.is_not(None)))
            .all()
        }
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        logger.warning("photo approval lookup failed: %s", exc)
        return list(photos)
    return sorted(photos, key=lambda photo: photo.gallery_image_id not in approved)


def fresh_photos_first(db: Any, photos: Sequence[Any]) -> tuple[Any, ...]:
    """Keep the caller's quality order, moving photos used within RECENT_USE_DAYS to the end (oldest use first)."""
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
        elif isinstance(r, (tuple, list)) and len(r) >= 2:
            by_id[r[0]] = SimpleNamespace(id=r[0], last_used_at=r[1])
    now = _utcnow()

    def _key(photo: Any) -> datetime:
        return recent_use(by_id.get(photo.gallery_image_id), now)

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
