"""Tests for Mode 6 30-hour photo watch, re-check schedule, budgets, and queue interaction."""

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import DefaultClause

from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.facebook_photo_sources import FacebookPhotoSource
from app.models.facebook_photo_watches import FacebookPhotoWatch
from app.models.gallery import GalleryImage
from app.models.target_fanpages import TargetFanpage
from app.services import facebook_photo_engagement as engagement_svc
from app.services import facebook_photo_source as source_svc
from app.services.facebook_photo_engagement import FacebookPhotoEngagement
from app.services.facebook_photo_source import FacebookPhotoCandidate
from app.tasks import facebook_photo

sqlite3.register_adapter(list, json.dumps)


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _compile_pg_types(type_, compiler, **kw):
    return "TEXT"


def patch_server_default(column, default_sql: str):
    return patch.object(column, "server_default", DefaultClause(text(default_sql)))


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    with patch_server_default(GalleryImage.__table__.c.attributes, "'{}'"):
        for model in (
            TargetFanpage,
            FacebookPhotoSource,
            GalleryImage,
            FacebookPhotoIdea,
            FacebookPhotoWatch,
        ):
            model.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        monkeypatch.setattr(session, "close", lambda: None)
        yield session
    engine.dispose()


def _candidate(fbid: str) -> FacebookPhotoCandidate:
    return FacebookPhotoCandidate(
        fbid=fbid,
        image_url=f"https://scontent.example.fbcdn.net/{fbid}.jpg",
        alt_text=f"Alt {fbid}",
        viewer_size=(800, 800),
    )


def _eng(
    fbid: str,
    likes: int | None,
    *,
    comments: int | None = 5,
    reactions: int | None = None,
) -> FacebookPhotoEngagement:
    return FacebookPhotoEngagement(
        post_url=f"https://www.facebook.com/gpfansglobal/posts/900{fbid}",
        likes=likes,
        comments=comments,
        reactions=reactions if reactions is not None else likes,
    )


def _seed_source(db: Session, *, minimum_likes: int = 100) -> tuple[TargetFanpage, FacebookPhotoSource]:
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    src = FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=minimum_likes)
    db.add_all([fp, src])
    db.commit()
    return fp, src


def test_below_minimum_then_off_grid_builds_when_reaching_minimum_5h_later(db, monkeypatch):
    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])

    grid = [_candidate("101")]
    counts = {"101": 40}
    built = []

    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: list(grid))
    monkeypatch.setattr(
        engagement_svc,
        "fetch_photo_engagement",
        lambda page_url, fbid, **kwargs: _eng(fbid, counts[fbid]),
    )

    def fake_build(session, fanpage, candidate, source_id, engagement=None):
        built.append((candidate.fbid, source_id, engagement.reactions))
        return True

    monkeypatch.setattr(source_svc, "build_idea_from_candidate", fake_build)

    assert facebook_photo._topup_queue(db, fp) == 0
    assert built == []
    watch = db.query(FacebookPhotoWatch).one()
    assert (watch.fbid, watch.last_count, watch.first_checked_at, watch.last_checked_at) == ("101", 40, t0, t0)

    # Photo dropped off the grid 5 hours later and now meets minimum_likes.
    clock[0] = t0 + timedelta(hours=5)
    grid.clear()
    counts["101"] = 150

    assert facebook_photo._topup_queue(db, fp) == 1
    assert built == [("101", 1, 150)]


def test_check_schedule_hourly_until_6h_then_every_3h_skips_30m_ticks(db, monkeypatch):
    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: [_candidate("101")])

    checked_hours = []

    def fake_eng(page_url, fbid, **kwargs):
        checked_hours.append((clock[0] - t0).total_seconds() / 3600)
        return _eng(fbid, 25)

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        MagicMock(side_effect=AssertionError("below-minimum photo must not be built")),
    )

    # Simulate 30-minute ticks from 0 h through 29.5 h.
    for half_hours in range(60):
        clock[0] = t0 + timedelta(minutes=30 * half_hours)
        assert facebook_photo._topup_queue(db, fp) == 0

    assert checked_hours == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 8.0, 11.0, 14.0, 17.0, 20.0, 23.0, 26.0, 29.0]


def test_at_30h_no_check_no_build_even_when_still_on_grid_and_first_checked_at_unchanged(db, monkeypatch):
    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: [_candidate("101")])

    eng_calls = []

    def fake_eng(page_url, fbid, **kwargs):
        eng_calls.append(clock[0])
        return _eng(fbid, 40 if clock[0] == t0 else 500)

    build_calls = []
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        lambda *a, **kw: build_calls.append(a) or True,
    )

    assert facebook_photo._topup_queue(db, fp) == 0
    assert eng_calls == [t0]

    eng_calls.clear()
    clock[0] = t0 + timedelta(hours=30)
    assert facebook_photo._topup_queue(db, fp) == 0
    assert eng_calls == []
    assert build_calls == []

    watch = db.query(FacebookPhotoWatch).one()
    assert watch.first_checked_at == t0
    assert watch.last_checked_at == t0
    assert watch.last_count == 40


def test_unreadable_count_none_and_runtime_error_keep_last_count_and_advance_last_checked_at(db, monkeypatch):
    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: [_candidate("101")])
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        MagicMock(side_effect=AssertionError("unreadable photo must not be built")),
    )

    mode = ["ok"]

    def fake_eng(page_url, fbid, **kwargs):
        if mode[0] == "ok":
            return _eng(fbid, 42)
        if mode[0] == "none":
            return None
        raise RuntimeError("transient scrape failure")

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)

    assert facebook_photo._topup_queue(db, fp) == 0
    watch = db.query(FacebookPhotoWatch).one()
    assert (watch.first_checked_at, watch.last_checked_at, watch.last_count) == (t0, t0, 42)

    clock[0] = t0 + timedelta(hours=1)
    mode[0] = "none"
    assert facebook_photo._topup_queue(db, fp) == 0
    db.refresh(watch)
    assert (watch.first_checked_at, watch.last_checked_at, watch.last_count) == (t0, clock[0], 42)

    clock[0] = t0 + timedelta(hours=2)
    mode[0] = "error"
    assert facebook_photo._topup_queue(db, fp) == 0
    db.refresh(watch)
    assert (watch.first_checked_at, watch.last_checked_at, watch.last_count) == (t0, clock[0], 42)


def test_twenty_grid_photos_cap_per_tick_and_prioritize_never_checked_next_tick(db, monkeypatch):
    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])

    candidates = [_candidate(str(i)) for i in range(1, 21)]
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: list(candidates))

    checked_this_tick = []

    def fake_eng(page_url, fbid, **kwargs):
        checked_this_tick.append(fbid)
        return _eng(fbid, 10)

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)
    monkeypatch.setattr(source_svc, "build_idea_from_candidate", MagicMock(return_value=True))

    assert facebook_photo._topup_queue(db, fp) == 0
    assert len(checked_this_tick) == facebook_photo._MAX_CHECKS_PER_SOURCE
    assert checked_this_tick == [str(i) for i in range(1, 9)]

    # Next tick at +1 h: 1..8 are due again, yet never-checked 9..16 must go first.
    checked_this_tick.clear()
    clock[0] = t0 + timedelta(hours=1)
    assert facebook_photo._topup_queue(db, fp) == 0
    assert checked_this_tick == [str(i) for i in range(9, 17)]

    # Third tick at +2 h: remaining never-checked 17..20 first, then longest-unchecked 1..4.
    checked_this_tick.clear()
    clock[0] = t0 + timedelta(hours=2)
    assert facebook_photo._topup_queue(db, fp) == 0
    assert checked_this_tick == ["17", "18", "19", "20", "1", "2", "3", "4"]


def test_zero_check_budget_remembers_photos_without_checking(db, monkeypatch):
    fp, _ = _seed_source(db, minimum_likes=100)
    monkeypatch.setattr(facebook_photo, "_CHECK_BUDGET_SECONDS", 0)
    monkeypatch.setattr(
        source_svc,
        "fetch_photo_candidates",
        lambda *a, **kw: [_candidate("101"), _candidate("102"), _candidate("103")],
    )

    eng_mock = MagicMock(side_effect=AssertionError("fetch_photo_engagement must not be called"))
    build_mock = MagicMock(side_effect=AssertionError("build_idea_from_candidate must not be called"))
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", eng_mock)
    monkeypatch.setattr(source_svc, "build_idea_from_candidate", build_mock)

    assert facebook_photo._topup_queue(db, fp) == 0
    eng_mock.assert_not_called()
    build_mock.assert_not_called()

    rows = db.query(FacebookPhotoWatch).order_by(FacebookPhotoWatch.id.asc()).all()
    assert [r.fbid for r in rows] == ["101", "102", "103"]
    assert all(r.first_checked_at is None and r.last_checked_at is None and r.last_count is None for r in rows)


def test_full_queue_still_checks_photos_and_builds_them_once_there_is_room(db, monkeypatch):
    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])

    for i in range(facebook_photo._MIN_QUEUE_SIZE):
        gi = GalleryImage(
            keyword=f"seed:{i}",
            source_image_url=f"https://cdn.example.com/seed-{i}.jpg",
            local_path=f"/tmp/seed-{i}.jpg",
            public_url=f"https://example.test/seed-{i}.jpg",
            width=800,
            height=800,
            source_engine="seed",
        )
        db.add(gi)
        db.flush()
        db.add(
            FacebookPhotoIdea(
                fanpage_id=1,
                source_id=1,
                gallery_image_id=gi.id,
                category="news",
                design_title=f"Pending {i}",
                status="pending",
            )
        )
    db.commit()

    grid = [_candidate("101"), _candidate("102")]
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: list(grid))

    eng_calls = []
    counts = {"101": 200, "102": 20}

    def fake_eng(page_url, fbid, **kwargs):
        eng_calls.append(fbid)
        return _eng(fbid, counts[fbid])

    built = []
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        lambda session, fanpage, candidate, source_id, engagement=None: built.append((candidate.fbid, engagement.reactions)) or True,
    )

    assert facebook_photo._topup_queue(db, fp) == 0
    assert eng_calls == ["101", "102"]
    assert built == []

    for idea in db.query(FacebookPhotoIdea).all():
        idea.status = "used"
    db.commit()
    clock[0] = t0 + timedelta(minutes=30)
    grid.clear()

    assert facebook_photo._topup_queue(db, fp) == 1
    assert eng_calls == ["101", "102", "101"]  # only the counters for the idea row
    assert built == [("101", 200)]


def _two_sources(db, monkeypatch, counts, pending=0):
    """Sources 1 and 2, one grid photo each way: fbid "1x" belongs to source 1. Returns (fanpage, built, reads)."""
    fp, _ = _seed_source(db, minimum_likes=100)
    db.add(FacebookPhotoSource(id=2, fanpage_id=1, page_url="page_two", is_active=True, minimum_likes=100))
    for i in range(pending):
        db.add(FacebookPhotoIdea(fanpage_id=1, gallery_image_id=i + 1, category="news", design_title=f"Old {i}"))
    db.commit()
    monkeypatch.setattr(
        source_svc, "fetch_photo_candidates",
        lambda page_url, **kw: [_candidate(f) for f in counts if f[0] == ("2" if page_url == "page_two" else "1")],
    )
    built, reads = [], []

    def fake_eng(page_url, fbid, **kwargs):
        reads.append(fbid)
        return _eng(fbid, counts[fbid])

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)
    monkeypatch.setattr(
        source_svc, "build_idea_from_candidate",
        lambda session, fanpage, candidate, source_id, engagement=None: built.append((source_id, candidate.fbid)) or True,
    )
    return fp, built, reads


def test_last_free_place_goes_to_the_photo_with_the_most_reactions_of_all_sources(db, monkeypatch):
    fp, built, reads = _two_sources(db, monkeypatch, {"11": 150, "12": 120, "21": 900}, pending=4)
    assert facebook_photo._topup_queue(db, fp) == 1
    assert built == [(2, "21")]
    assert sorted(reads) == ["11", "12", "21"]  # both sources checked, nothing read again after the place was filled


def test_source_deleted_during_the_fetch_does_not_stop_the_others(db, monkeypatch):
    fp, built, _reads = _two_sources(db, monkeypatch, {"11": 150, "21": 900})
    fetch = source_svc.fetch_photo_candidates

    def fetch_and_delete(page_url, **kwargs):
        if page_url != "page_two":
            db.query(FacebookPhotoSource).filter_by(id=1).delete()
            db.commit()
        return fetch(page_url, **kwargs)

    monkeypatch.setattr(source_svc, "fetch_photo_candidates", fetch_and_delete)
    assert facebook_photo._topup_queue(db, fp) == 1
    assert built == [(2, "21")]


def test_no_check_starts_after_the_sweep_deadline(db, monkeypatch):
    fp, built, reads = _two_sources(db, monkeypatch, {"11": 150, "21": 900})
    assert facebook_photo._topup_queue(db, fp, deadline=1e-9) == 0
    assert (built, reads) == ([], [])
    assert db.query(FacebookPhotoWatch).count() == 2


def test_payment_required_defers_watch_without_advancing_check_times(db, monkeypatch):
    from app.services.image_downloader import WebFetchBalanceUnavailable

    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: [_candidate("101"), _candidate("102")])
    fetch_eng = MagicMock(side_effect=WebFetchBalanceUnavailable("HTTP 402 Payment Required"))
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fetch_eng)
    build = MagicMock(return_value=True)
    monkeypatch.setattr(source_svc, "build_idea_from_candidate", build)

    assert facebook_photo._topup_queue(db, fp) == 0
    assert fetch_eng.call_count == 1
    for watch in db.query(FacebookPhotoWatch).all():
        assert watch.first_checked_at is None and watch.last_checked_at is None
    build.assert_not_called()

    clock[0] = t0 + timedelta(minutes=30)
    fetch_eng.side_effect = lambda page_url, fbid, **kw: _eng(fbid, 120 if fbid == "101" else 20)
    assert facebook_photo._topup_queue(db, fp) == 1
    assert fetch_eng.call_count == 3
    for watch in db.query(FacebookPhotoWatch).all():
        assert watch.first_checked_at == clock[0] and watch.last_checked_at == clock[0]
    build.assert_called_once()

    clock[0] += timedelta(hours=1)
    fetch_eng.side_effect = WebFetchBalanceUnavailable("HTTP 402 Payment Required")
    build.reset_mock()
    # Ready photo 101 needs a live refetch and 102 hits 402 -> defer 101 until next successful sweep.
    assert facebook_photo._topup_queue(db, fp) == 0
    watch = db.query(FacebookPhotoWatch).filter_by(fbid="102").one()
    assert watch.last_checked_at == t0 + timedelta(minutes=30)
    build.assert_not_called()

    # Next successful sweep checks 102 cleanly and stages ready photo 101 with its metrics.
    clock[0] += timedelta(minutes=30)
    fetch_eng.side_effect = lambda page_url, fbid, **kw: _eng(fbid, 120 if fbid == "101" else 20)
    assert facebook_photo._topup_queue(db, fp) == 1
    build.assert_called_once()
    assert build.call_args.args[2].fbid == "101"
    assert build.call_args.kwargs["engagement"] == _eng("101", 120)
    db.refresh(watch)
    assert watch.last_checked_at == clock[0]


@pytest.mark.parametrize(
    "outage_msg",
    ["HTTP 400 web_fetch_no_credentials", "HTTP 503 web_fetch_upstream_unavailable"],
)
def test_provider_outage_stops_later_sources_and_preserves_prior_recorded_watches(db, monkeypatch, outage_msg):
    from app.services.image_downloader import WebFetchUnavailable

    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0)
    clock = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: clock[0])

    db.add_all([
        FacebookPhotoSource(id=2, fanpage_id=1, page_url="page_two", is_active=True, minimum_likes=100),
        FacebookPhotoSource(id=3, fanpage_id=1, page_url="page_direct", is_active=True, minimum_likes=None),
    ])
    db.add_all([
        FacebookPhotoWatch(
            source_id=1, fbid="100", image_url="https://cdn.test/100.jpg",
            first_checked_at=t0 - timedelta(hours=2), last_checked_at=t0 - timedelta(hours=1), last_count=200,
        ),
        FacebookPhotoWatch(source_id=1, fbid="101", image_url="https://cdn.test/101.jpg"),
        FacebookPhotoWatch(source_id=1, fbid="102", image_url="https://cdn.test/102.jpg"),
        FacebookPhotoWatch(source_id=1, fbid="103", image_url="https://cdn.test/103.jpg"),
    ])
    db.commit()

    grid_calls = []

    def fake_grid(page_url, **kw):
        grid_calls.append(page_url)
        return []

    monkeypatch.setattr(source_svc, "fetch_photo_candidates", fake_grid)

    eng_calls = []

    def fake_eng(page_url, fbid, **kw):
        eng_calls.append(fbid)
        if fbid == "101":
            return _eng(fbid, 45)
        raise WebFetchUnavailable(outage_msg)

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)
    build = MagicMock(return_value=True)
    monkeypatch.setattr(source_svc, "build_idea_from_candidate", build)

    assert facebook_photo._topup_queue(db, fp) == 0
    # Stopped right on 102: did not check 103, did not refetch ready 100, did not fetch source 2 or source 3.
    assert grid_calls == ["gpfansglobal"]
    assert eng_calls == ["101", "102"]
    build.assert_not_called()

    w101 = db.query(FacebookPhotoWatch).filter_by(fbid="101").one()
    w102 = db.query(FacebookPhotoWatch).filter_by(fbid="102").one()
    w103 = db.query(FacebookPhotoWatch).filter_by(fbid="103").one()
    assert (w101.first_checked_at, w101.last_checked_at, w101.last_count) == (t0, t0, 45)
    assert (w102.first_checked_at, w102.last_checked_at, w102.last_count) == (None, None, None)
    assert (w103.first_checked_at, w103.last_checked_at, w103.last_count) == (None, None, None)

    # Next successful sweep checks remaining watches cleanly and stages ready 100.
    clock[0] = t0 + timedelta(minutes=30)
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", lambda page_url, fbid, **kw: _eng(fbid, 200 if fbid == "100" else 50))
    assert facebook_photo._topup_queue(db, fp) == 1
    db.refresh(w102)
    db.refresh(w103)
    assert (w102.first_checked_at, w102.last_checked_at, w102.last_count) == (clock[0], clock[0], 50)
    assert (w103.first_checked_at, w103.last_checked_at, w103.last_count) == (clock[0], clock[0], 50)
    assert build.call_count == 1
    assert build.call_args.args[2].fbid == "100"


def test_ready_cached_photo_staged_while_subsequent_ready_outage_defers_and_stops_sources(db, monkeypatch):
    from app.services.image_downloader import WebFetchUnavailable

    fp, _ = _seed_source(db, minimum_likes=100)
    db.add(FacebookPhotoSource(id=2, fanpage_id=1, page_url="page_direct", is_active=True, minimum_likes=None))
    t0 = datetime(2026, 12, 19, 0, 0)
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: t0)
    db.add_all([
        FacebookPhotoWatch(
            source_id=1, fbid="101", image_url="https://cdn.test/101.jpg",
            first_checked_at=t0 - timedelta(hours=2), last_checked_at=t0 - timedelta(hours=1), last_count=300,
        ),
        FacebookPhotoWatch(
            source_id=1, fbid="102", image_url="https://cdn.test/102.jpg",
            first_checked_at=t0 - timedelta(hours=2), last_checked_at=t0 - timedelta(hours=1), last_count=150,
        ),
    ])
    db.commit()

    grid_calls = []
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda page_url, **kw: grid_calls.append(page_url) or [])

    def fake_eng(page_url, fbid, **kw):
        if fbid == "101":
            return _eng("101", 300)  # e.g. already cached in Redis
        raise WebFetchUnavailable("HTTP 503 web_fetch_upstream_unavailable")

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_eng)
    built = []
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        lambda session, fanpage, candidate, source_id, engagement=None: built.append((candidate.fbid, engagement)) or True,
    )

    assert facebook_photo._topup_queue(db, fp) == 1
    assert built == [("101", _eng("101", 300))]
    # Direct source 2 must not be fetched after outage while staging ready 102.
    assert grid_calls == ["gpfansglobal"]


def test_outage_with_redis_down_prevents_repeated_calls_across_sources(db, monkeypatch):
    from types import SimpleNamespace
    import httpx
    from redis.exceptions import RedisError
    from app.services import image_downloader

    fp, _ = _seed_source(db, minimum_likes=100)
    db.add_all([
        FacebookPhotoSource(id=2, fanpage_id=1, page_url="page_two", is_active=True, minimum_likes=100),
        FacebookPhotoSource(id=3, fanpage_id=1, page_url="page_direct", is_active=True, minimum_likes=None),
    ])
    t0 = datetime(2026, 12, 19, 0, 0)
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: t0)
    db.add_all([
        FacebookPhotoWatch(source_id=1, fbid="101", image_url="https://cdn.test/101.jpg"),
        FacebookPhotoWatch(source_id=1, fbid="102", image_url="https://cdn.test/102.jpg"),
        FacebookPhotoWatch(source_id=2, fbid="201", image_url="https://cdn.test/201.jpg"),
    ])
    db.commit()

    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="k"),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())
    monkeypatch.setattr(engagement_svc, "_redis_client", MagicMock(side_effect=RedisError("redis down")))

    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    post_mock = MagicMock(return_value=httpx.Response(402, json={"error": "Payment Required"}, request=req))
    monkeypatch.setattr(image_downloader.httpx, "post", post_mock)

    assert facebook_photo._topup_queue(db, fp) == 0
    # Stopped after the very first 402 even with Redis down (no 3-attempt grid retry or 19-account repeat calls).
    assert post_mock.call_count == 1


def test_422_per_photo_miss_advances_check_timestamp_and_continues(db, monkeypatch):
    from types import SimpleNamespace
    import httpx
    from app.services import image_downloader

    fp, _ = _seed_source(db, minimum_likes=100)
    t0 = datetime(2026, 12, 19, 0, 0)
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: t0)
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *a, **kw: [_candidate("101"), _candidate("102")])

    monkeypatch.setattr(
        "app.services.nine_router.get_nine_router_config",
        lambda: SimpleNamespace(base_url="https://router.example/v1", api_key="k"),
    )
    monkeypatch.setattr(image_downloader, "_redis", lambda: None)
    monkeypatch.setattr(image_downloader, "_log_fetch_event", MagicMock())
    monkeypatch.setattr(engagement_svc, "_redis_client", lambda: None)

    req = httpx.Request("POST", "https://router.example/v1/web/fetch")
    resp_422 = httpx.Response(422, json={"error": "Compact Facebook response unusable"}, request=req)
    bad_html = '<html><body><pre id="studio-compact-reader-result">{"error":"not public"}</pre></body></html>'
    resp_ok_miss = httpx.Response(200, json={"content": {"text": bad_html}, "usage": {"tokens": 500}}, request=req)
    # Every read is walled (422 or an error envelope): each photo uses all retry attempts, then the sweep moves on.
    replies = iter([resp_422, resp_ok_miss] * engagement_svc._FETCH_ATTEMPTS)
    post_mock = MagicMock(side_effect=lambda *a, **kw: next(replies))
    monkeypatch.setattr(image_downloader.httpx, "post", post_mock)

    assert facebook_photo._topup_queue(db, fp) == 0
    assert post_mock.call_count == 2 * engagement_svc._FETCH_ATTEMPTS
    for watch in db.query(FacebookPhotoWatch).order_by(FacebookPhotoWatch.fbid.asc()).all():
        assert watch.first_checked_at == t0
        assert watch.last_checked_at == t0
        assert watch.last_count is None


def test_generate_task_consumes_pending_ideas_even_when_provider_unavailable(db, monkeypatch):
    from sqlalchemy import event
    from app.models.fb_group_share import FbShareBrandSettings, FbShareLane
    from app.models.publish_jobs import PublishJob
    from app.models.social_publishing import SocialDestination
    from app.models.target_fanpages import PublishMode
    from app.services.image_downloader import WebFetchUnavailable

    with patch_server_default(SocialDestination.__table__.c.supported_media, "'[]'"):
        for model in (SocialDestination, FbShareBrandSettings, FbShareLane, PublishJob):
            model.__table__.create(db.bind, checkfirst=True)

    @event.listens_for(db, "before_flush")
    def _job_defaults(sess, context, instances):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for obj in sess.new:
            if isinstance(obj, PublishJob):
                if obj.created_at is None:
                    obj.created_at = now
                if obj.is_deleted is None:
                    obj.is_deleted = False

    fp = TargetFanpage(
        id=1, name="Brand", is_active=True, is_connected=True, repliz_account_id="rep-1",
        facebook_photo_enabled=True, facebook_photo_daily_count=2,
        facebook_photo_publish_mode=PublishMode.manual_review,
    )
    db.add(fp)
    db.add(FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=100))
    gi = GalleryImage(
        keyword="facebook_photo:1:901",
        source_image_url="https://cdn.test/901.jpg#facebook_photo:1:901",
        local_path="/tmp/901.jpg",
        public_url="https://example.test/901.jpg",
        width=800,
        height=800,
        source_engine="facebook_photo",
        is_used=True,
        is_deleted=True,
    )
    db.add(gi)
    db.flush()
    idea = FacebookPhotoIdea(
        fanpage_id=1,
        source_id=1,
        gallery_image_id=gi.id,
        category="news",
        design_title="Pending ready headline",
        status="pending",
    )
    db.add(idea)
    db.commit()

    fixed_now = datetime(2026, 12, 19, 8, 0, 0)  # 15:00 WIB

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.replace(tzinfo=timezone.utc) if tz else fixed_now

    monkeypatch.setattr(facebook_photo, "SessionLocal", lambda: db)
    monkeypatch.setattr(facebook_photo, "datetime", FixedClock)
    monkeypatch.setattr(
        source_svc,
        "fetch_photo_candidates",
        MagicMock(side_effect=WebFetchUnavailable("HTTP 503 web_fetch_upstream_unavailable")),
    )
    monkeypatch.setattr("app.services.ai_caption.build_caption_prompt", lambda *a, **kw: "Prompt")
    monkeypatch.setattr("app.services.ai_caption.generate_caption", lambda *a, **kw: ("Generated caption", "gemini"))
    monkeypatch.setattr("app.services.design_images.resolve_template", lambda *a, **kw: None)

    facebook_photo.generate_facebook_photo_content.run()

    db.refresh(idea)
    assert idea.status == "used"
    jobs = db.query(PublishJob).all()
    assert len(jobs) == 1
    assert jobs[0].design_title == "Pending ready headline"
