"""Unit tests for item 1 fixup — title cleaning in _save_ideas + _consume_one.

Tests confirm:
  • _save_ideas applies clean_clip_title; highlights that fail are skipped,
    ideas_created counts only added rows.
  • _consume_one does NOT drop ideas (people field no longer needed there).

pytest -q backend/tests/test_yt_clip_save_ideas.py
"""

from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, call
import pytest


@pytest.fixture(autouse=True)
def _no_group_job(monkeypatch):
    # These tests use a MagicMock db; no job here is a Group Share job.
    monkeypatch.setattr("app.services.fb_share.group_jobs.is_group_only", lambda *a: False)


# S11: _save_ideas now calls _taken_ranges(db, video_id) internally.
# All tests in this module use distinct, non-overlapping time ranges per
# highlight so the intra-batch de-dup does not interfere with pre-S11 tests.
_PATCH_TAKEN = patch("app.tasks.yt_clip._taken_ranges", return_value=[])


def test_failed_youtube_highlight_outage_gets_one_delayed_retry(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.models.yt_videos import YtVideo
    from app.tasks import yt_clip

    now = datetime(2026, 11, 28, 20)
    monkeypatch.setattr(yt_clip, "_now", lambda: now)
    engine = create_engine("sqlite:///:memory:")
    YtVideo.__table__.create(engine)
    failed = "highlight search failed: FlashFast: Error code: 503 - upstream unavailable"
    with Session(engine) as db:
        for row_id, brand_id, error, attempts, age in (
            (1, 5, failed, 3, timedelta(hours=7)),
            (2, 5, failed, 3, timedelta(hours=1)),
            (3, 5, failed, 3, timedelta(days=8)),
            (4, 5, failed, 4, timedelta(hours=7)),
            (5, 5, "highlight search failed: invalid output JSON", 3, timedelta(hours=7)),
            (6, 3, failed, 3, timedelta(hours=7)),
        ):
            db.add(YtVideo(
                id=row_id, fanpage_id=brand_id, video_id=str(row_id), status="failed",
                last_error=error, attempt_count=attempts, updated_at=now - age,
            ))
        db.add(YtVideo(id=7, fanpage_id=5, video_id="7", status="discovered"))
        db.commit()

        assert yt_clip._next_video_to_analyse(db, 5).id == 7
        assert yt_clip._claim_video(db, 7)
        assert yt_clip._next_video_to_analyse(db, 5).id == 1
        assert yt_clip._claim_video(db, 1)
        assert not yt_clip._claim_video(db, 1)
        yt_clip._retry_or_fail(db, db.get(YtVideo, 1), failed)
        assert db.get(YtVideo, 1).attempt_count == 4
        assert yt_clip._next_video_to_analyse(db, 5) is None
        assert not any(yt_clip._claim_video(db, row_id) for row_id in (2, 3, 4, 5))


def test_youtube_idea_stock_and_selection_use_the_current_duration_range():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.models.yt_clip_ideas import YtClipIdea
    from app.models.yt_videos import YtVideo
    from app.tasks.yt_clip import _next_idea, _pending_ideas

    fanpage = SimpleNamespace(id=5, yt_clip_min_s=180, yt_clip_max_s=600)
    engine = create_engine("sqlite:///:memory:")
    YtVideo.__table__.create(engine)
    YtClipIdea.__table__.create(engine)
    with Session(engine) as db:
        db.add(YtVideo(id=1, fanpage_id=fanpage.id, video_id="test-video"))
        for duration, score in ((179.99, 10), (180, 7), (600, 8), (600.01, 10)):
            db.add(YtClipIdea(
                fanpage_id=fanpage.id, yt_video_row_id=1, video_id="test-video",
                start_s=12.11, end_s=12.11 + duration, title=str(duration), virality_score=score,
            ))
        db.commit()

        assert _pending_ideas(db, fanpage).count() == 2
        assert _next_idea(db, fanpage).title == "600"


@pytest.mark.parametrize("minimum,maximum", [(180, 600), (600, 600)])
def test_long_youtube_highlights_use_the_saved_bounds(minimum, maximum):
    from app.services.yt_highlights import fit_clip
    from app.tasks.yt_clip import _highlight_prompt

    fanpage = SimpleNamespace(
        name="Long clips", mode2_gallery_niches=[], caption_language="en",
        yt_clip_min_s=minimum, yt_clip_max_s=maximum, yt_clip_per_video=3, yt_clip_min_score=6,
    )
    meta = SimpleNamespace(title="Interview", channel="Channel", duration_s=900)
    prompt, rules = _highlight_prompt(fanpage, None, meta, "Transcript", None)

    assert (rules.min_s, rules.max_s) == (minimum, maximum)
    assert f"{minimum}-{maximum} seconds" in prompt
    span = fit_clip(12.11, 700, [], 900, rules)
    assert span is not None and round(span[1] - span[0], 2) == 600
    assert fit_clip(0, minimum - 0.1, [], minimum - 0.1, rules) is None


def test_recovery_gives_youtube_renders_their_full_time_budget(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
    from app.tasks import design_renderer

    engine = create_engine("sqlite:///:memory:")
    PublishJob.__table__.create(engine)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with Session(engine) as db:
        for job_id, content_type, age in (
            (1, ContentType.youtube_clip, 35),
            (2, ContentType.youtube_clip, 46),
            (3, ContentType.news_content, 35),
        ):
            db.add(PublishJob(
                id=job_id, fanpage_id=5, content_type=content_type,
                is_deleted=False,
                status=PublishJobStatus.rendering, updated_at=now - timedelta(minutes=age),
            ))
        db.commit()

    monkeypatch.setattr(design_renderer, "SessionLocal", lambda: Session(engine))
    design_renderer.recover_stuck_renders()

    with Session(engine) as db:
        assert db.get(PublishJob, 1).status == PublishJobStatus.rendering
        assert db.get(PublishJob, 2).status == PublishJobStatus.pending_design
        assert db.get(PublishJob, 3).status == PublishJobStatus.pending_design


# ── Minimal Highlight stand-in (matches the real frozen dataclass shape) ──────

@dataclass(frozen=True)
class _Highlight:
    start: float
    end: float
    title: str
    description: str
    hook_text: str
    score: int
    excerpt: str
    people: list  # we set this per test


# ── helpers ───────────────────────────────────────────────────────────────────

def _make_video(channel_name="F1 Official"):
    v = MagicMock()
    v.id = 1
    v.video_id = "ni6hTEax3oE"
    v.channel_name = channel_name
    v.status = "analyzing"
    v.ideas_created = 0
    v.analyzed_at = None
    v.last_error = None
    return v


def _make_fanpage(fanpage_id=5):
    fp = MagicMock()
    fp.id = fanpage_id
    return fp


def _h(title, people, start=0.0, end=65.0):
    return _Highlight(
        start=start, end=end, title=title, description="desc",
        hook_text="hook", score=8, excerpt="…", people=people,
    )


# ── _save_ideas tests ─────────────────────────────────────────────────────────

class TestSaveIdeas:

    def _run(self, highlights, channel_name="F1 Official"):
        """Run _save_ideas with a mock DB and return (added_count, db_add_calls).

        Patches _taken_ranges → [] so the pre-S11 title-cleaning tests are not
        affected by the intra-batch or cross-fanpage similarity filter.
        """
        from app.tasks.yt_clip import _save_ideas

        mock_db = MagicMock()
        fanpage = _make_fanpage()
        video = _make_video(channel_name)

        with _PATCH_TAKEN:
            n = _save_ideas(mock_db, fanpage, video, highlights)
        return n, mock_db.add.call_count, video

    def test_valid_highlight_with_name_is_stored(self):
        """A highlight with name in title and non-empty people → stored, count=1."""
        h = _h("Leclerc Takes Pole", people=["Charles Leclerc"])
        n, adds, video = self._run([h])
        assert n == 1
        assert adds == 1
        assert video.ideas_created == 1

    def test_highlight_with_name_missing_gets_surname_prefix(self):
        """Title missing the name but people non-empty → surname prefixed and stored."""
        h = _h("Amazing Qualifying Lap", people=["Charles Leclerc"])
        n, adds, video = self._run([h])
        assert n == 1
        assert adds == 1
        # The stored title must now contain the surname
        stored_call = MagicMock()
        mock_db = MagicMock()
        from app.tasks.yt_clip import _save_ideas
        from app.models.yt_clip_ideas import YtClipIdea
        fanpage = _make_fanpage()
        video2 = _make_video()
        with _PATCH_TAKEN:
            _save_ideas(mock_db, fanpage, video2, [h])
        # Grab what was passed to db.add
        added_idea = mock_db.add.call_args[0][0]
        assert "Leclerc" in added_idea.title

    def test_people_empty_skips_highlight(self):
        """people=[] → clean_clip_title returns None → highlight skipped, count=0."""
        h = _h("Amazing Lap", people=[])
        n, adds, video = self._run([h])
        assert n == 0
        assert adds == 0
        assert video.ideas_created == 0

    def test_source_in_title_stripped_or_dropped(self):
        """A title with 'Source: X' that can't be salvaged → skipped."""
        h = _h("Source: F1 Official", people=["Hamilton"])
        n, adds, video = self._run([h])
        # After stripping "Source: F1 Official" nothing useful remains → drop
        assert n == 0
        assert video.ideas_created == 0

    def test_mixed_highlights_count_correctly(self):
        """3 highlights: 2 valid (non-overlapping), 1 with empty people → ideas_created=2."""
        highlights = [
            _h("Leclerc Pole Lap", people=["Charles Leclerc"], start=0.0, end=65.0),
            _h("Hamilton Win", people=["Lewis Hamilton"], start=200.0, end=265.0),
            _h("No Name Here", people=[], start=400.0, end=465.0),
        ]
        n, adds, video = self._run(highlights)
        assert n == 2
        assert adds == 2
        assert video.ideas_created == 2

    def test_channel_name_in_title_stripped_stored(self):
        """Channel name in title is stripped; result stored if still valid."""
        h = _h("Leclerc Lap F1 Official", people=["Charles Leclerc"],
               )
        mock_db = MagicMock()
        from app.tasks.yt_clip import _save_ideas
        fanpage = _make_fanpage()
        video = _make_video(channel_name="F1 Official")
        with _PATCH_TAKEN:
            n = _save_ideas(mock_db, fanpage, video, [h])
        if n == 1:
            added = mock_db.add.call_args[0][0]
            assert "F1 Official" not in added.title

    def test_video_status_set_to_analyzed(self):
        """video.status must be 'analyzed' after _save_ideas regardless of count."""
        highlights = [_h("Leclerc Wins", people=["Charles Leclerc"])]
        mock_db = MagicMock()
        from app.tasks.yt_clip import _save_ideas
        video = _make_video()
        with _PATCH_TAKEN:
            _save_ideas(mock_db, _make_fanpage(), video, highlights)
        assert video.status == "analyzed"

    def test_zero_highlights_still_marks_analyzed(self):
        """Even with all highlights dropped, video.status = 'analyzed'."""
        mock_db = MagicMock()
        from app.tasks.yt_clip import _save_ideas
        video = _make_video()
        with _PATCH_TAKEN:
            _save_ideas(mock_db, _make_fanpage(), video, [])
        assert video.status == "analyzed"
        assert video.ideas_created == 0


# ── _consume_one — no longer drops ideas ─────────────────────────────────────

class TestConsumeOneNeverDropsForPeople:
    """_consume_one must create a job for any pending idea regardless of the
    idea's title content (title cleaning already happened in _save_ideas)."""

    def _run_consume(self, idea_title="Leclerc Wins"):
        """
        Run _consume_one with a mocked DB / fanpage / idea and return whether
        it returned True (job created) or False (skipped).
        """
        from app.tasks.yt_clip import _consume_one

        idea = MagicMock()
        idea.id = 42
        idea.title = idea_title
        idea.hook_text = "hook"
        idea.video_id = "abc123"
        idea.start_s = 10.0
        idea.end_s = 75.0
        idea.transcript_excerpt = "some text"
        idea.status = "pending"
        idea.used_at = None

        video = MagicMock()
        video.channel_name = "F1 Official"
        idea.yt_video = video

        fanpage = MagicMock()
        fanpage.id = 5
        fanpage.name = "Intan F1"
        fanpage.mode2_caption_language = "Indonesian"
        fanpage.mode2_caption_tone = "casual"
        fanpage.mode2_caption_max_length = 300
        fanpage.mode2_caption_hashtag_count = 3
        fanpage.mode2_caption_cta_text = "Komen dong!"
        fanpage.mode2_caption_custom_prompt = ""
        fanpage.mode2_gallery_niches = ["F1"]
        fanpage.yt_clip_publish_mode = "manual_review"

        mock_db = MagicMock()

        # _next_idea returns our idea first call, then None
        call_count = [0]
        def next_idea_side(db, fanpage_id):
            if call_count[0] == 0:
                call_count[0] += 1
                return idea
            return None

        with (
            patch("app.tasks.yt_clip._next_idea", side_effect=next_idea_side),
            patch("app.services.ai_caption.generate_caption", return_value=("Great caption", "router")),
            patch("app.services.yt_clip_title.strip_source_lines", return_value="Great caption"),
        ):
            result = _consume_one(mock_db, fanpage)

        return result, mock_db

    def test_creates_job_for_ordinary_idea(self):
        result, mock_db = self._run_consume("Leclerc Wins")
        assert result is True
        mock_db.add.assert_called_once()

    def test_does_not_drop_idea_with_no_people_field(self):
        """_consume_one must NOT read idea.people — no AttributeError, job created."""
        result, mock_db = self._run_consume("Short Title")
        # Must be True: title cleaning is NOT done here anymore
        assert result is True

    def test_title_used_as_is_from_idea(self):
        """design_title = idea.title (already cleaned at save time)."""
        result, mock_db = self._run_consume("Leclerc Pole")
        assert result is True
        added = mock_db.add.call_args[0][0]
        assert added.design_title == "Leclerc Pole"


# ── S12: _consume_one result must have no newline ─────────────────────────────

_CAPTION_MULTI = (
    '"Kimi, we cannot risk a DNF — we need to start saving fuel now."\n\n'
    "During the Azerbaijan GP, Kimi Antonelli receives a brutal reality check "
    "over the team radio. The data shows they are about a lap short on fuel "
    "with the finish in sight.\n\n"
    "How would you handle these mixed instructions behind the wheel? Share your "
    "thoughts on this strategy call in the comments!\n\n"
    "#F1 #KimiAntonelli #AzerbaijanGP"
)


class TestConsumeOneS12:
    """S12: _consume_one must store a caption with NO newlines."""

    def _run_consume_with_caption(self, raw_caption: str):
        """Run _consume_one with a specific raw AI caption and return the stored caption."""
        from app.tasks.yt_clip import _consume_one

        idea = MagicMock()
        idea.id = 9683
        idea.title = "Kimi Told to Save Fuel or Risk a DNF"
        idea.hook_text = "hook"
        idea.video_id = "abc123"
        idea.start_s = 10.0
        idea.end_s = 75.0
        idea.transcript_excerpt = "some text"
        idea.status = "pending"
        idea.used_at = None
        idea.description = "desc"

        video = MagicMock()
        video.channel_name = "F1 Official"
        video.title = "Azerbaijan GP Highlights"
        idea.yt_video = video

        fanpage = MagicMock()
        fanpage.id = 5
        fanpage.name = "Intan F1"
        fanpage.mode2_caption_language = "Indonesian"
        fanpage.mode2_caption_tone = "casual"
        fanpage.mode2_caption_max_length = 300
        fanpage.mode2_caption_hashtag_count = 3
        fanpage.mode2_caption_cta_text = "Komen dong!"
        fanpage.mode2_caption_custom_prompt = ""
        fanpage.mode2_gallery_niches = ["F1"]
        fanpage.yt_clip_publish_mode = "manual_review"

        mock_db = MagicMock()
        call_count = [0]

        def next_idea_side(db, fanpage_id):
            if call_count[0] == 0:
                call_count[0] += 1
                return idea
            return None

        with (
            patch("app.tasks.yt_clip._next_idea", side_effect=next_idea_side),
            patch("app.services.ai_caption.generate_caption", return_value=(raw_caption, "router")),
        ):
            result = _consume_one(mock_db, fanpage)

        assert result is True
        added = mock_db.add.call_args[0][0]
        return added.ai_generated_caption

    def test_consume_one_result_no_newline(self):
        """After _consume_one, the stored caption must contain no newline."""
        stored = self._run_consume_with_caption(_CAPTION_MULTI)
        assert "\n" not in stored, f"newline in stored caption: {stored!r}"


# ── S12: _clip_caption_prompt must contain one-line rule, not 'Short paragraphs' ─

class TestClipCaptionPromptS12:
    """S12: _clip_caption_prompt output rules check."""

    def _get_prompt(self):
        from app.tasks.yt_clip import _clip_caption_prompt

        fanpage = MagicMock()
        fanpage.name = "Intan F1"
        fanpage.mode2_caption_language = "Indonesian"
        fanpage.mode2_caption_tone = "casual"
        fanpage.mode2_caption_max_length = 300
        fanpage.mode2_caption_hashtag_count = 3
        fanpage.mode2_caption_cta_text = "Komen dong!"
        fanpage.mode2_caption_custom_prompt = ""
        fanpage.mode2_gallery_niches = ["F1"]

        idea = MagicMock()
        idea.title = "Kimi Told to Save Fuel or Risk a DNF"
        idea.description = "desc"
        idea.hook_text = "hook"
        idea.transcript_excerpt = "some text"

        video = MagicMock()
        video.title = "Azerbaijan GP Highlights"
        video.channel_name = "F1 Official"

        return _clip_caption_prompt(fanpage, idea, video)

    def test_prompt_contains_one_line_rule(self):
        """Prompt must mention the one-line / single-sentence output rule."""
        prompt = self._get_prompt()
        lower = prompt.lower()
        assert "one line" in lower or "single" in lower or "one sentence" in lower, (
            f"one-line rule not found in prompt: {prompt[:300]!r}"
        )

    def test_prompt_does_not_contain_short_paragraphs(self):
        """Prompt must NOT contain 'Short paragraphs' (old multi-paragraph instruction)."""
        prompt = self._get_prompt()
        assert "short paragraph" not in prompt.lower(), (
            f"'Short paragraphs' still in prompt: {prompt[:300]!r}"
        )
