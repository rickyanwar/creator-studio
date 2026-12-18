"""Removing gallery files from disk without breaking posts that still need them.

Pinterest posts publish the gallery file itself, and Repliz fetches it only when the post goes live. Deleting such a
file made three scheduled posts fail with "Missing or invalid image file" (2026-12-18).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from sqlalchemy import or_

logger = logging.getLogger(__name__)

# The job still has to be made or checked, so it needs the photo whatever its age.
_UNFINISHED_STATUSES = frozenset({"pending_caption", "pending_watermark", "pending_design", "rendering", "pending_review"})


def is_file_needed(db: Any, image: Any) -> bool:
    """True while a post that uses this photo is unfinished or not live yet."""
    from app.models.publish_jobs import PublishJob
    from app.tasks.cleanup import _post_media_still_needed

    jobs = (
        db.query(PublishJob)
        .filter(
            PublishJob.is_deleted.is_(False),
            or_(PublishJob.source_gallery_image_id == image.id, PublishJob.design_image_path == image.local_path),
        )
        .all()
    )
    if any(getattr(job.status, "value", job.status) in _UNFINISHED_STATUSES for job in jobs):
        return True
    return _post_media_still_needed(db, jobs, datetime.now(timezone.utc))


def remove_files(db: Any, images: Sequence[Any]) -> list[int]:
    """Delete the files of `images`; returns the ids whose file was kept for a post that still needs it."""
    kept: list[int] = []
    for image in images:
        if not image.local_path:
            continue
        if is_file_needed(db, image):
            kept.append(image.id)
            continue
        Path(image.local_path).unlink(missing_ok=True)
    if kept:
        logger.info("Gallery: kept the files of %s, a scheduled post still needs them", kept)
    return kept
