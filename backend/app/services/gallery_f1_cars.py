"""Block automated Formula 1 car-only photos during gallery ingestion and labeling."""

import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from app.models.gallery import GalleryKeyword
from app.models.pinterest_content_ideas import PinterestContentIdea
from app.models.publish_jobs import PublishJob

logger = logging.getLogger(__name__)

DOWNLOADER_ENGINES = ("9router", "flickr", "bing", "google")

_CAR_SHOT_TYPES = ("car_on_track", "car_static")

_VISIBLE_PERSON_CAPTION_RE = re.compile(
    r"\b(?:"
    r"cockpit|"
    r"wav(?:es|ing)|"
    r"parade|"
    r"smil(?:e|es|ing)|"
    r"face|"
    r"portrait|"
    r"celebrat\w*|"
    r"climb(?:s|ing)?\s+(?:in(?:to)?|out|from)|"
    r"stands|"
    r"standing\s+(?:by|beside|next|in|on)|"
    r"sits|seated|sitting|"
    r"steps|"
    r"poses|"
    r"podium|"
    r"fist|"
    r"thumbs|"
    r"road\s+car"
    r")\b",
    re.IGNORECASE,
)

_F1_SERIES_RE = re.compile(r"\b(?:formula\s+1|formula\s+one|f1)\b", re.IGNORECASE)
_NON_F1_SERIES_RE = re.compile(
    r"\b(?:motogp|moto2|moto3|superbike|f2|f3|f4|formula\s*(?:2|3|4))\b",
    re.IGNORECASE,
)
_OTHER_DISQUALIFYING_RE = re.compile(
    r"\b(?:f2|f3|f4|formula\s*(?:2|3|4|e|regional)|gt3|porsche|le\s+mans|indycar|nascar|motogp|moto2|moto3|superbike)\b",
    re.IGNORECASE,
)


def is_f1_car_photo(attributes: dict | None, label: str | None, niche: str | None) -> bool:
    """Return True only when a labeled photo clearly depicts an F1 car without a visible person.

    Fails open (returns False) whenever any required signal is missing or ambiguous.
    """
    if not isinstance(attributes, dict):
        return False

    shot_type = attributes.get("shot_type")
    if not isinstance(shot_type, str) or shot_type.strip().lower() not in _CAR_SHOT_TYPES:
        return False

    if isinstance(label, str) and label.strip().lower() == "face":
        return False

    expression = attributes.get("expression")
    if expression is not None:
        if not isinstance(expression, str):
            return False
        expr_norm = expression.strip().lower()
        if expr_norm and expr_norm != "not_visible":
            return False

    raw_caption = attributes.get("caption")
    if raw_caption is None:
        caption = ""
    elif isinstance(raw_caption, str):
        caption = raw_caption
    else:
        return False
    if _VISIBLE_PERSON_CAPTION_RE.search(caption):
        return False

    raw_event = attributes.get("event")
    if raw_event is None:
        series = ""
    elif isinstance(raw_event, dict):
        raw_series = raw_event.get("series")
        if raw_series is None:
            series = ""
        elif isinstance(raw_series, str):
            series = raw_series
        else:
            return False
    elif isinstance(raw_event, str):
        series = raw_event
    else:
        return False

    if _NON_F1_SERIES_RE.search(series):
        return False

    series_norm = series.strip().lower()
    series_empty = series_norm in ("", "unknown")

    if _F1_SERIES_RE.search(series):
        return True
    if series_empty and _F1_SERIES_RE.search(caption):
        return True
    if (
        series_empty
        and isinstance(niche, str)
        and niche.strip().upper() == "F1"
        and not _OTHER_DISQUALIFYING_RE.search(series)
        and not _OTHER_DISQUALIFYING_RE.search(caption)
    ):
        return True
    return False


def reject_f1_car(db, img, settings_row) -> bool:
    """Soft-delete and unlink an F1 car photo when blocking is enabled.

    Never commits; the caller owns the transaction. Returns True when rejected.
    """
    if settings_row is not None and not getattr(settings_row, "gallery_block_f1_cars", True):
        return False
    if getattr(img, "is_deleted", False):
        return False
    if getattr(img, "source_engine", None) not in DOWNLOADER_ENGINES:
        return False
    if (
        getattr(img, "is_favorite", False)
        or isinstance(getattr(img, "reviewed_at", None), datetime)
        or getattr(img, "is_used", False)
        or getattr(img, "last_used_at", None) is not None
    ):
        return False

    attrs = getattr(img, "attributes", None)
    if not isinstance(attrs, dict) or attrs.get("manual_fields"):
        return False

    label = getattr(img, "label", None)
    if not is_f1_car_photo(attrs, label, None):
        # The niche can only add a match, so look it up for possible cars only.
        if not is_f1_car_photo(attrs, label, "F1"):
            return False
        kw_row = db.query(GalleryKeyword.niche).filter(GalleryKeyword.keyword == img.keyword).first()
        if not is_f1_car_photo(attrs, label, kw_row[0] if kw_row else None):
            return False

    image_id = getattr(img, "id", None)
    if image_id is not None:
        if db.query(PinterestContentIdea.id).filter(PinterestContentIdea.gallery_image_id == image_id).first() is not None:
            return False
        if db.query(PublishJob.id).filter(PublishJob.source_gallery_image_id == image_id).first() is not None:
            return False

    if getattr(img, "local_path", None):
        Path(img.local_path).unlink(missing_ok=True)
    img.is_deleted = True
    img.deleted_at = datetime.now(timezone.utc).replace(tzinfo=None)
    img.label_pending = False
    img.label_error = "blocked: F1 car photo"
    img.deleted_by = None

    logger.info(
        "Gallery: blocked F1 car photo id=%s keyword=%r engine=%s",
        image_id,
        img.keyword,
        img.source_engine,
    )
    return True
