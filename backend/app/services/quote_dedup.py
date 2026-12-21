"""Per-fanpage deduplication for repeated quote cards across Mode 2, 3, and 6."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.publish_jobs import PublishJob, PublishJobStatus
from app.services.radar_clustering import normalize_text

QUOTE_REPEAT_DAYS = 3
SAME_QUOTE_RUN_WORDS = 8
MIN_QUOTE_WORDS = 5


def _words(text: str | None) -> list[str]:
    """Return normalized whole words with highlight markers removed."""
    cleaned = (text or "").replace("**", "")
    return normalize_text(cleaned).split()


def is_same_quote(a: str | None, b: str | None) -> bool:
    """True when both quotes have enough words and share an 8-word run or containment."""
    words_a = _words(a)
    words_b = _words(b)
    if len(words_a) < MIN_QUOTE_WORDS or len(words_b) < MIN_QUOTE_WORDS:
        return False
    shorter, longer = (words_a, words_b) if len(words_a) <= len(words_b) else (words_b, words_a)
    run_len = min(SAME_QUOTE_RUN_WORDS, len(shorter))
    shorter_runs = {tuple(shorter[i : i + run_len]) for i in range(len(shorter) - run_len + 1)}
    return any(tuple(longer[i : i + run_len]) in shorter_runs for i in range(len(longer) - run_len + 1))


def _naive_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if now.tzinfo is not None:
        return now.astimezone(timezone.utc).replace(tzinfo=None)
    return now


def find_repeated_quote(
    db,
    fanpage_id: int,
    texts: Sequence[str | None],
    *,
    now: datetime | None = None,
    exclude_idea_id: int | None = None,
    include_ideas: bool = True,
) -> str | None:
    """Return 'job <id>' or 'idea <id>' when any text matches a recent quote for fanpage_id."""
    candidates = [t for t in texts if t and t.strip() and len(_words(t)) >= MIN_QUOTE_WORDS]
    if not candidates:
        return None

    cutoff = _naive_utc(now) - timedelta(days=QUOTE_REPEAT_DAYS)
    jobs = (
        db.query(PublishJob.id, PublishJob.design_title)
        .filter(
            PublishJob.fanpage_id == fanpage_id,
            PublishJob.created_at >= cutoff,
            PublishJob.is_deleted.is_(False),
            PublishJob.status.notin_((PublishJobStatus.failed, PublishJobStatus.skipped)),
            PublishJob.design_title.isnot(None),
        )
        .order_by(PublishJob.created_at.desc(), PublishJob.id.desc())
        .all()
    )
    for job_id, title in jobs:
        if title and any(is_same_quote(text, title) for text in candidates):
            return f"job {job_id}"

    if not include_ideas:
        return None

    ideas_query = db.query(FacebookPhotoIdea.id, FacebookPhotoIdea.design_title).filter(
        FacebookPhotoIdea.fanpage_id == fanpage_id,
        FacebookPhotoIdea.status == "pending",
        FacebookPhotoIdea.category == "quote",
        FacebookPhotoIdea.design_title.isnot(None),
    )
    if exclude_idea_id is not None:
        ideas_query = ideas_query.filter(FacebookPhotoIdea.id != exclude_idea_id)
    for idea_id, title in ideas_query.order_by(FacebookPhotoIdea.created_at.asc(), FacebookPhotoIdea.id.asc()).all():
        if title and any(is_same_quote(text, title) for text in candidates):
            return f"idea {idea_id}"

    return None
