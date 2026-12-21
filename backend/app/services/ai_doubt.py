"""Track transient AI failures within a single candidate evaluation."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class DoubtTracker:
    """Mutable flag toggled when any AI helper fails without a usable reply."""

    failed: bool = False


_current: ContextVar[DoubtTracker | None] = ContextVar("ai_doubt_tracker", default=None)


@contextmanager
def track():
    """Bind a fresh DoubtTracker for the enclosed block and restore on exit."""
    tracker = DoubtTracker()
    token = _current.set(tracker)
    try:
        yield tracker
    finally:
        _current.reset(token)


def note_failure() -> None:
    """Mark the active tracker as having seen an unusable AI failure."""
    try:
        tracker = _current.get()
        if tracker is not None:
            tracker.failed = True
    except Exception:
        pass
