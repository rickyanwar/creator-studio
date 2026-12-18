"""Tests for gallery favorites ordering, eviction protection, usage recording, and Router wording."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker

from app.models.gallery import GalleryImage
from app.services import design_images, photo_usage, speaker_design
from app.services.pro_poster import photos as pro_photos
from app.services.pro_poster.types import EventContext, PosterBrief, Subject
from app.tasks import gallery_downloader


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _compile_array_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def db_session():
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def _sqlite_compat(dbapi_conn, _record):
        # Match design_images.py / Postgres ARRAY->text helper if any SQLite test touches it.
        dbapi_conn.create_function("array_to_string", 2, lambda arr, sep: "" if arr is None else str(arr))

    GalleryImage.__table__.create(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _make_gallery_row(
    idx: int,
    *,
    keyword: str = "marc marquez",
    is_favorite: bool = False,
    captured_at: date | None = None,
    downloaded_at: datetime | None = None,
    last_used_at: datetime | None = None,
    label: str = "face",
    attributes: dict | None = None,
    is_deleted: bool = False,
    extra_keywords: list[str] | None = None,
    local_path: str | None = None,
    reviewed_at: datetime | None = None,
    reviewed_by: str | None = None,
) -> GalleryImage:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return GalleryImage(
        id=idx,
        keyword=keyword,
        extra_keywords=extra_keywords or [],
        source_image_url=f"https://example.com/{keyword.replace(' ', '_')}_{idx}.jpg",
        local_path=local_path or f"/tmp/gal_{idx}.jpg",
        public_url=f"https://media.example.com/{idx}.jpg",
        width=1200,
        height=800,
        source_engine="9router",
        label=label,
        captured_at=captured_at,
        downloaded_at=downloaded_at or now,
        last_used_at=last_used_at,
        is_used=last_used_at is not None,
        is_deleted=is_deleted,
        is_favorite=is_favorite,
        reviewed_at=reviewed_at,
        reviewed_by=reviewed_by,
        attributes=attributes,
    )


# ── is_preferred & fresh_first & fresh_photos_first ───────────────────────────


def test_is_preferred_rules():
    now = datetime(2026, 12, 18, 12, 0, 0)
    assert photo_usage.FAVORITE_MAX_AGE_DAYS == 365

    fresh_fav = SimpleNamespace(
        is_favorite=True,
        captured_at=date(2026, 11, 1),
        downloaded_at=now,
        attributes={"archival_photo": False, "event": {"year": 2026}},
    )
    assert photo_usage.is_preferred(fresh_fav, now=now) is True

    # attributes=None and event as string must not fail
    assert photo_usage.is_preferred(
        SimpleNamespace(is_favorite=True, captured_at=date(2026, 10, 1), downloaded_at=now, attributes=None),
        now=now,
    ) is True
    assert photo_usage.is_preferred(
        SimpleNamespace(is_favorite=True, captured_at=date(2026, 10, 1), downloaded_at=now, attributes={"event": "Valencia GP"}),
        now=now,
    ) is True

    # Not a favorite
    assert photo_usage.is_preferred(
        SimpleNamespace(is_favorite=False, captured_at=date(2026, 11, 1), downloaded_at=now, attributes=None),
        now=now,
    ) is False

    # Archival favorite
    assert photo_usage.is_preferred(
        SimpleNamespace(is_favorite=True, captured_at=date(2026, 11, 1), downloaded_at=now, attributes={"archival_photo": True}),
        now=now,
    ) is False

    # Older than 365 days
    assert photo_usage.is_preferred(
        SimpleNamespace(is_favorite=True, captured_at=date(2025, 12, 1), downloaded_at=now, attributes=None),
        now=now,
    ) is False

    # Event year lower than last year (2024 < 2025)
    assert photo_usage.is_preferred(
        SimpleNamespace(is_favorite=True, captured_at=date(2026, 10, 1), downloaded_at=now, attributes={"event": {"year": 2024}}),
        now=now,
    ) is False
    # Last year itself (2025) is allowed if within 365 days
    assert photo_usage.is_preferred(
        SimpleNamespace(is_favorite=True, captured_at=date(2026, 1, 10), downloaded_at=now, attributes={"event": {"year": 2025}}),
        now=now,
    ) is True


def test_is_checked_rules():
    now = datetime(2026, 12, 18, 12, 0, 0)
    assert photo_usage.MIN_CHECKED_POOL == 3

    # Checked, non-archival, within 365 days -> True (even when event.year is older)
    assert photo_usage.is_checked(
        SimpleNamespace(
            reviewed_at=now - timedelta(days=1),
            captured_at=date(2026, 11, 1),
            downloaded_at=now,
            attributes={"archival_photo": False, "event": {"year": 2020}},
        ),
        now=now,
    ) is True

    # Fallback to downloaded_at when captured_at is None
    assert photo_usage.is_checked(
        SimpleNamespace(reviewed_at=now, captured_at=None, downloaded_at=now - timedelta(days=10), attributes=None),
        now=now,
    ) is True

    # Missing, None, or MagicMock reviewed_at -> False
    assert photo_usage.is_checked(SimpleNamespace(captured_at=date(2026, 11, 1), downloaded_at=now), now=now) is False
    assert photo_usage.is_checked(SimpleNamespace(reviewed_at=None, captured_at=date(2026, 11, 1), downloaded_at=now), now=now) is False
    assert photo_usage.is_checked(MagicMock(), now=now) is False

    # Archival or older than 365 days -> False
    assert photo_usage.is_checked(
        SimpleNamespace(reviewed_at=now, captured_at=date(2026, 11, 1), downloaded_at=now, attributes={"archival_photo": True}),
        now=now,
    ) is False
    assert photo_usage.is_checked(
        SimpleNamespace(reviewed_at=now, captured_at=date(2024, 12, 1), downloaded_at=now, attributes=None),
        now=now,
    ) is False


def test_fresh_first_ordering_and_cooldown_rules():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    unused_plain_a = SimpleNamespace(id="plain_a", is_favorite=False, last_used_at=None, captured_at=date.today(), attributes=None)
    unused_plain_b = SimpleNamespace(id="plain_b", is_favorite=False, last_used_at=None, captured_at=date.today(), attributes=None)
    fresh_fav = SimpleNamespace(id="fresh_fav", is_favorite=True, last_used_at=None, captured_at=date.today(), attributes=None)
    archival_fav = SimpleNamespace(id="archival_fav", is_favorite=True, last_used_at=None, captured_at=date.today(), attributes={"archival_photo": True})
    old_fav = SimpleNamespace(id="old_fav", is_favorite=True, last_used_at=None, captured_at=date.today() - timedelta(days=400), attributes=None)
    used_8d_fav = SimpleNamespace(id="used_8d_fav", is_favorite=True, last_used_at=now - timedelta(days=8), captured_at=date.today(), attributes=None)
    used_3d_fav = SimpleNamespace(id="used_3d_fav", is_favorite=True, last_used_at=now - timedelta(days=3), captured_at=date.today(), attributes=None)
    used_3d_plain = SimpleNamespace(id="used_3d_plain", is_favorite=False, last_used_at=now - timedelta(days=3), captured_at=date.today(), attributes=None)
    used_5d_plain = SimpleNamespace(id="used_5d_plain", is_favorite=False, last_used_at=now - timedelta(days=5), captured_at=date.today(), attributes=None)

    ordered = photo_usage.fresh_first([
        used_3d_plain,
        used_3d_fav,
        unused_plain_a,
        archival_fav,
        old_fav,
        used_5d_plain,
        unused_plain_b,
        fresh_fav,
        used_8d_fav,
    ])
    ids = [r.id for r in ordered]
    # Unused / >7d preferred favorites alternate with other unused photos (keeping relative order within each group)
    assert ids[:6] == ["fresh_fav", "plain_a", "used_8d_fav", "archival_fav", "old_fav", "plain_b"]
    # Recently used (<7d) come last, oldest use first, and favorite gives no advantage on equal timestamps
    assert ids[6:] == ["used_5d_plain", "used_3d_plain", "used_3d_fav"]


def test_fresh_first_favorite_used_3d_ago_loses_and_8d_ago_leads_again():
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    unused_plain = SimpleNamespace(id="plain", is_favorite=False, last_used_at=None, captured_at=date.today(), attributes=None)
    fav_3d = SimpleNamespace(id="fav_3d", is_favorite=True, last_used_at=now - timedelta(days=3), captured_at=date.today(), attributes=None)
    assert [r.id for r in photo_usage.fresh_first([fav_3d, unused_plain])] == ["plain", "fav_3d"]

    fav_8d = SimpleNamespace(id="fav_8d", is_favorite=True, last_used_at=now - timedelta(days=8), captured_at=date.today(), attributes=None)
    assert [r.id for r in photo_usage.fresh_first([unused_plain, fav_8d])] == ["fav_8d", "plain"]


def test_fresh_photos_first_single_query_and_rules(db_session):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date.today()
    db_session.add_all([
        _make_gallery_row(1, is_favorite=False, captured_at=today, last_used_at=None),
        _make_gallery_row(2, is_favorite=True, captured_at=today, last_used_at=None),
        _make_gallery_row(3, is_favorite=True, captured_at=today, last_used_at=now - timedelta(days=3)),
        _make_gallery_row(4, is_favorite=True, captured_at=today, last_used_at=now - timedelta(days=8)),
        _make_gallery_row(5, is_favorite=True, captured_at=today, attributes={"archival_photo": True}),
    ])
    db_session.commit()

    story_photo = SimpleNamespace(path="/tmp/story.jpg", gallery_image_id=None)
    p1 = SimpleNamespace(path="/tmp/1.jpg", gallery_image_id=1)
    p2 = SimpleNamespace(path="/tmp/2.jpg", gallery_image_id=2)
    p3 = SimpleNamespace(path="/tmp/3.jpg", gallery_image_id=3)
    p4 = SimpleNamespace(path="/tmp/4.jpg", gallery_image_id=4)
    p5 = SimpleNamespace(path="/tmp/5.jpg", gallery_image_id=5)

    res = photo_usage.fresh_photos_first(db_session, [p3, p1, story_photo, p5, p2, p4])
    # Quality order is preserved; only recently used p3 moves to the end (favorites do not jump ahead)
    assert [p.gallery_image_id for p in res] == [1, None, 5, 2, 4, 3]


def test_fresh_photos_first_does_not_move_favorite_forward_and_orders_recent_oldest_first(db_session):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date.today()
    db_session.add_all([
        _make_gallery_row(1, is_favorite=False, captured_at=today, last_used_at=None),
        _make_gallery_row(2, is_favorite=True, captured_at=today, last_used_at=None, reviewed_at=now),
        _make_gallery_row(3, is_favorite=True, captured_at=today, last_used_at=now - timedelta(days=2)),
        _make_gallery_row(4, is_favorite=False, captured_at=today, last_used_at=now - timedelta(days=5), reviewed_at=now),
    ])
    db_session.commit()

    p1 = SimpleNamespace(path="/tmp/1.jpg", gallery_image_id=1)
    p2 = SimpleNamespace(path="/tmp/2.jpg", gallery_image_id=2)
    p3 = SimpleNamespace(path="/tmp/3.jpg", gallery_image_id=3)
    p4 = SimpleNamespace(path="/tmp/4.jpg", gallery_image_id=4)

    res = photo_usage.fresh_photos_first(db_session, [p3, p1, p4, p2])
    assert [p.gallery_image_id for p in res] == [1, 2, 4, 3]


def test_fresh_first_alternating_checked_and_edge_cases():
    now = datetime(2026, 12, 18, 12, 0, 0)
    today = now.date()

    favs = [
        SimpleNamespace(id=f"f{i}", is_favorite=True, reviewed_at=now, last_used_at=None, captured_at=today, attributes=None)
        for i in range(20)
    ]
    checked = [
        SimpleNamespace(id=f"c{i}", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today, attributes=None)
        for i in range(20)
    ]
    rest = [
        SimpleNamespace(id=f"r{i}", is_favorite=False, reviewed_at=None, last_used_at=None, captured_at=today, attributes=None)
        for i in range(20)
    ]

    # 20 fav + 20 checked + 20 rest -> first 8 are 4 fav + 4 checked alternating
    ordered = photo_usage.fresh_first([*rest, *checked, *favs], now=now)
    assert [r.id for r in ordered[:8]] == ["f0", "c0", "f1", "c1", "f2", "c2", "f3", "c3"]
    assert all(r.id.startswith("c") for r in ordered[39:40])
    assert [r.id for r in ordered[40:]] == [f"r{i}" for i in range(20)]

    # 20 fav + 20 unchecked -> 4 + 4 alternating
    ordered_unchecked = photo_usage.fresh_first([*rest, *favs], now=now)
    assert [r.id for r in ordered_unchecked[:8]] == ["f0", "r0", "f1", "r1", "f2", "r2", "f3", "r3"]

    # Only favorites -> all favorites in order
    assert [r.id for r in photo_usage.fresh_first(favs, now=now)[:8]] == [f"f{i}" for i in range(8)]

    # Recent ones only when nothing else is left, oldest use first
    recents = [
        SimpleNamespace(id="rec_1d", is_favorite=True, reviewed_at=now, last_used_at=now - timedelta(days=1), captured_at=today, attributes=None),
        SimpleNamespace(id="rec_5d", is_favorite=False, reviewed_at=None, last_used_at=now - timedelta(days=5), captured_at=today, attributes=None),
        SimpleNamespace(id="rec_3d", is_favorite=False, reviewed_at=now, last_used_at=now - timedelta(days=3), captured_at=today, attributes=None),
    ]
    assert [r.id for r in photo_usage.fresh_first(recents, now=now)] == ["rec_5d", "rec_3d", "rec_1d"]

    # Checked photo used 3 days ago loses to unchecked unused one
    checked_3d = SimpleNamespace(id="c_3d", is_favorite=False, reviewed_at=now, last_used_at=now - timedelta(days=3), captured_at=today, attributes=None)
    unchecked_unused = SimpleNamespace(id="u_0", is_favorite=False, reviewed_at=None, last_used_at=None, captured_at=today, attributes=None)
    assert [r.id for r in photo_usage.fresh_first([checked_3d, unchecked_unused], now=now)] == ["u_0", "c_3d"]

    # Checked 2 years old or archival counts as REST (loses to fresh checked)
    old_checked = SimpleNamespace(id="c_old", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today - timedelta(days=730), attributes=None)
    arch_checked = SimpleNamespace(id="c_arch", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today, attributes={"archival_photo": True})
    fresh_checked = SimpleNamespace(id="c_ok", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today, attributes=None)
    assert [r.id for r in photo_usage.fresh_first([old_checked, arch_checked, fresh_checked], now=now)] == ["c_ok", "c_old", "c_arch"]

    # No favorites and no checked -> incoming order preserved
    assert [r.id for r in photo_usage.fresh_first(rest, now=now)] == [f"r{i}" for i in range(20)]


def test_keep_checked_rules():
    now = datetime(2026, 12, 18, 12, 0, 0)
    today = now.date()

    c1 = SimpleNamespace(id="c1", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today, attributes=None)
    c2 = SimpleNamespace(id="c2", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today, attributes=None)
    c3 = SimpleNamespace(id="c3", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today, attributes=None)
    f1 = SimpleNamespace(id="f1", is_favorite=True, reviewed_at=now, last_used_at=None, captured_at=today, attributes=None)
    r1 = SimpleNamespace(id="r1", is_favorite=False, reviewed_at=None, last_used_at=None, captured_at=today, attributes=None)
    old_c = SimpleNamespace(id="old_c", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today - timedelta(days=730), attributes=None)
    arch_c = SimpleNamespace(id="arch_c", is_favorite=False, reviewed_at=now, last_used_at=None, captured_at=today, attributes={"archival_photo": True})
    recent_c = SimpleNamespace(id="recent_c", is_favorite=False, reviewed_at=now, last_used_at=now - timedelta(days=3), captured_at=today, attributes=None)

    # 2 CHECKED photos (plus fav, old_c, arch_c, recent_c) -> returns unchanged
    under_threshold = [f1, c1, c2, r1, old_c, arch_c, recent_c]
    assert [r.id for r in photo_usage.keep_checked(under_threshold, now=now)] == [r.id for r in under_threshold]

    # 3 CHECKED photos -> drops REST (r1, old_c, arch_c), keeps FAV, CHECKED, RECENT in order
    at_threshold = [f1, c1, r1, c2, old_c, c3, arch_c, recent_c]
    assert [r.id for r in photo_usage.keep_checked(at_threshold, now=now)] == ["f1", "c1", "c2", "c3", "recent_c"]


def test_pool_order_on_sqlite_cases(db_session):
    now = datetime(2026, 12, 18, 12, 0, 0)
    today = now.date()

    def _run_pool(kw: str, limit: int = 8):
        return (
            db_session.query(GalleryImage)
            .filter(GalleryImage.keyword == kw, GalleryImage.is_deleted == False)
            .order_by(*photo_usage.pool_order(GalleryImage.captured_at.desc().nullslast(), now=now))
            .limit(limit)
            .all()
        )

    # Case 1: 20 favorites + 20 checked + 20 others -> limit 8 gives 4 favorites + 4 checked, alternating
    idx = 1
    for d in range(20):
        db_session.add(_make_gallery_row(idx, keyword="kw_all", is_favorite=True, reviewed_at=now, captured_at=today - timedelta(days=d)))
        idx += 1
        db_session.add(_make_gallery_row(idx, keyword="kw_all", is_favorite=False, reviewed_at=now, captured_at=today - timedelta(days=d)))
        idx += 1
        db_session.add(_make_gallery_row(idx, keyword="kw_all", is_favorite=False, reviewed_at=None, captured_at=today - timedelta(days=d)))
        idx += 1
    db_session.commit()

    top8 = _run_pool("kw_all", 8)
    assert len(top8) == 8
    assert [r.is_favorite for r in top8] == [True, False, True, False, True, False, True, False]
    assert all(r.reviewed_at is not None for r in top8 if not r.is_favorite)

    # Case 2: 20 favorites + 20 unchecked -> 4 + 4 alternating
    for d in range(20):
        db_session.add(_make_gallery_row(idx, keyword="kw_fav_rest", is_favorite=True, reviewed_at=now, captured_at=today - timedelta(days=d)))
        idx += 1
        db_session.add(_make_gallery_row(idx, keyword="kw_fav_rest", is_favorite=False, reviewed_at=None, captured_at=today - timedelta(days=d)))
        idx += 1
    db_session.commit()

    top8_fr = _run_pool("kw_fav_rest", 8)
    assert [r.is_favorite for r in top8_fr] == [True, False, True, False, True, False, True, False]

    # Case 3: only favorites -> 8 favorites
    for d in range(20):
        db_session.add(_make_gallery_row(idx, keyword="kw_fav_only", is_favorite=True, reviewed_at=now, captured_at=today - timedelta(days=d)))
        idx += 1
    db_session.commit()

    top8_fo = _run_pool("kw_fav_only", 8)
    assert len(top8_fo) == 8
    assert all(r.is_favorite for r in top8_fo)

    # Case 4: recent ones only when nothing else is left
    for d in range(5):
        db_session.add(_make_gallery_row(idx, keyword="kw_recent", is_favorite=True, reviewed_at=now, captured_at=today, last_used_at=now - timedelta(days=2)))
        idx += 1
    db_session.commit()
    assert len(_run_pool("kw_recent", 8)) == 5

    # Checked photo used 3 days ago loses to unchecked unused one; checked 2yo counts as REST
    old_checked = _make_gallery_row(idx, keyword="kw_edge", is_favorite=False, reviewed_at=now, captured_at=today - timedelta(days=730))
    idx += 1
    checked_3d = _make_gallery_row(idx, keyword="kw_edge", is_favorite=False, reviewed_at=now, captured_at=today, last_used_at=now - timedelta(days=3))
    idx += 1
    unchecked_fresh = _make_gallery_row(idx, keyword="kw_edge", is_favorite=False, reviewed_at=None, captured_at=today - timedelta(days=5))
    idx += 1
    checked_fresh = _make_gallery_row(idx, keyword="kw_edge", is_favorite=False, reviewed_at=now, captured_at=today - timedelta(days=10))
    idx += 1
    db_session.add_all([old_checked, checked_3d, unchecked_fresh, checked_fresh])
    db_session.commit()
    assert [r.id for r in _run_pool("kw_edge", 8)] == [
        checked_fresh.id,
        unchecked_fresh.id,
        old_checked.id,
        checked_3d.id,
    ]

    # No favorites and no checked -> newest first
    r_old = _make_gallery_row(idx, keyword="kw_plain", captured_at=today - timedelta(days=10))
    r_new = _make_gallery_row(idx + 1, keyword="kw_plain", captured_at=today - timedelta(days=1))
    r_none = _make_gallery_row(idx + 2, keyword="kw_plain", captured_at=None)
    db_session.add_all([r_old, r_new, r_none])
    db_session.commit()
    assert [r.id for r in _run_pool("kw_plain", 8)] == [r_new.id, r_old.id, r_none.id]


# ── SQL pool_order & callers ───────────────────────────────────────


def test_sql_pool_order_100_plus_recent_favorites_do_not_hide_unused(db_session):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date.today()

    # 105 favorites used 3 days ago
    for i in range(1, 106):
        db_session.add(_make_gallery_row(
            i,
            keyword="max verstappen",
            is_favorite=True,
            captured_at=today,
            last_used_at=now - timedelta(days=3),
        ))
    # 1 unused non-favorite
    db_session.add(_make_gallery_row(
        200,
        keyword="max verstappen",
        is_favorite=False,
        captured_at=today - timedelta(days=10),
        last_used_at=None,
    ))
    db_session.commit()

    # _eligible_rows (limit 8) returns the unused non-favorite first
    eligible = design_images._eligible_rows(
        db_session.query(GalleryImage).filter(GalleryImage.keyword == "max verstappen"),
        limit=8,
        allow_stale_reuse=False,
    )
    assert [r.id for r in eligible] == [200]

    # Direct SQL order_by with limit=5 still surfaces id=200 ahead of the 105 recently used favorites
    top5 = (
        db_session.query(GalleryImage)
        .filter(GalleryImage.keyword == "max verstappen")
        .order_by(*photo_usage.pool_order(GalleryImage.captured_at.desc()))
        .limit(5)
        .all()
    )
    assert top5[0].id == 200

    # Caller with LIMIT 100 (_query_person_rows) still returns the unused photo first
    pp_rows = pro_photos._query_person_rows(db_session, ["Max Verstappen"])
    assert pp_rows[0].id == 200


def test_callers_order_fresh_favorite_first_and_recent_favorite_last(db_session):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date.today()

    db_session.add_all([
        _make_gallery_row(
            1,
            keyword="charles leclerc",
            is_favorite=False,
            captured_at=today,
            last_used_at=None,
            attributes={"event": {"series": "Formula 1", "year": today.year}},
        ),
        _make_gallery_row(
            2,
            keyword="charles leclerc",
            is_favorite=True,
            captured_at=today - timedelta(days=2),
            last_used_at=None,
            attributes={"event": {"series": "Formula 1", "year": today.year}},
        ),
        _make_gallery_row(
            3,
            keyword="charles leclerc",
            is_favorite=True,
            captured_at=today,
            last_used_at=now - timedelta(days=3),
            attributes={"event": {"series": "Formula 1", "year": today.year}},
        ),
    ])
    db_session.commit()

    # design_images._eligible_rows
    elig = design_images._eligible_rows(
        db_session.query(GalleryImage).filter(GalleryImage.keyword == "charles leclerc"),
        limit=2,
        allow_stale_reuse=False,
    )
    assert elig[0].id == 2
    assert elig[1].id == 1

    # speaker_design._rows
    sp_rows = speaker_design._rows(db_session, ["charles leclerc"])
    assert [r.id for r in sp_rows[:2]] == [2, 1]

    # pro_poster/photos._query_person_rows and _query_context_rows
    pp_person = pro_photos._query_person_rows(db_session, ["Charles Leclerc"])
    assert [r.id for r in pp_person[:2]] == [2, 1]

    pp_ctx = pro_photos._query_context_rows(db_session, "")
    assert [r.id for r in pp_ctx[:2]] == [2, 1]


def test_evict_oldest_images_never_evicts_favorite(db_session):
    today = date.today()
    db_session.add_all([
        _make_gallery_row(1, keyword="lando norris", is_favorite=True, captured_at=today - timedelta(days=500)),
        _make_gallery_row(2, keyword="lando norris", is_favorite=False, captured_at=today - timedelta(days=100)),
        _make_gallery_row(3, keyword="lando norris", is_favorite=False, captured_at=today - timedelta(days=10)),
    ])
    db_session.commit()

    evicted = gallery_downloader._evict_oldest_images(db_session, "lando norris", count=2)
    assert evicted == 2

    rows = {r.id: r for r in db_session.query(GalleryImage).all()}
    assert rows[1].is_deleted is False  # favorite spared even though oldest
    assert rows[2].is_deleted is True
    assert rows[3].is_deleted is True


def test_evict_oldest_images_never_evicts_checked(db_session):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date.today()
    db_session.add_all([
        _make_gallery_row(1, keyword="oscar piastri", is_favorite=False, reviewed_at=now, captured_at=today - timedelta(days=500)),
        _make_gallery_row(2, keyword="oscar piastri", is_favorite=False, reviewed_at=None, captured_at=today - timedelta(days=100)),
        _make_gallery_row(3, keyword="oscar piastri", is_favorite=False, reviewed_at=None, captured_at=today - timedelta(days=10)),
    ])
    db_session.commit()

    evicted = gallery_downloader._evict_oldest_images(db_session, "oscar piastri", count=2)
    assert evicted == 2

    rows = {r.id: r for r in db_session.query(GalleryImage).all()}
    assert rows[1].is_deleted is False  # checked spared even though oldest
    assert rows[2].is_deleted is True
    assert rows[3].is_deleted is True


def test_reject_f1_car_never_removes_checked(db_session, tmp_path):
    from app.models.pinterest_content_ideas import PinterestContentIdea
    from app.models.publish_jobs import PublishJob
    from app.services.gallery_f1_cars import reject_f1_car

    bind = db_session.get_bind()
    PinterestContentIdea.__table__.create(bind=bind)
    PublishJob.__table__.create(bind=bind)

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    checked_file = tmp_path / "f1_checked.jpg"
    unchecked_file = tmp_path / "f1_unchecked.jpg"
    checked_file.write_bytes(b"img")
    unchecked_file.write_bytes(b"img")

    checked_car = _make_gallery_row(
        1,
        keyword="lando norris",
        label="action",
        local_path=str(checked_file),
        reviewed_at=now,
        attributes={"shot_type": "car_on_track", "event": {"series": "Formula 1"}},
    )
    unchecked_car = _make_gallery_row(
        2,
        keyword="lando norris",
        label="action",
        local_path=str(unchecked_file),
        reviewed_at=None,
        attributes={"shot_type": "car_on_track", "event": {"series": "Formula 1"}},
    )
    db_session.add_all([checked_car, unchecked_car])
    db_session.commit()

    settings_row = SimpleNamespace(gallery_block_f1_cars=True)
    assert reject_f1_car(db_session, checked_car, settings_row) is False
    assert checked_car.is_deleted is False
    assert checked_file.is_file() is True

    assert reject_f1_car(db_session, unchecked_car, settings_row) is True
    assert unchecked_car.is_deleted is True


def test_pick_speaker_photos_quality_beats_favorite_and_fallback_to_removed(db_session, monkeypatch):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date.today()
    monkeypatch.setattr(speaker_design, "_usable_face", lambda row, names: True)
    monkeypatch.setattr(speaker_design, "_is_half_body_source", lambda row: False)

    # 1. Non-favorite with better expression beats favorite; equal quality favors favorite
    db_session.add_all([
        _make_gallery_row(
            1, keyword="george russell", is_favorite=True, reviewed_at=now,
            captured_at=today, downloaded_at=now,
            attributes={"expression": "surprised"},
        ),
        _make_gallery_row(
            2, keyword="george russell", is_favorite=False, reviewed_at=now,
            captured_at=today - timedelta(days=5), downloaded_at=now - timedelta(days=5),
            attributes={"expression": "serious"},
        ),
        _make_gallery_row(
            3, keyword="george russell", is_favorite=True, reviewed_at=now,
            captured_at=today - timedelta(days=10), downloaded_at=now - timedelta(days=10),
            attributes={"expression": "serious"},
        ),
    ])
    db_session.commit()

    picks = speaker_design.pick_speaker_photos(db_session, "George Russell", mood="serious", limit=3)
    # 2 and 3 both have serious expression (rank 2); 3 wins tie-break because favorite; both beat 1 (surprised)
    assert [p.id for p in picks] == [3, 2, 1]

    # 2. When keep_checked removes REST and checked pool has fewer than `limit` usable candidates,
    # pick_speaker_photos continues with the photos keep_checked removed.
    db_session.add_all([
        _make_gallery_row(10, keyword="carlos sainz", is_favorite=False, reviewed_at=now, captured_at=today, attributes={"sunglasses": True}),
        _make_gallery_row(11, keyword="carlos sainz", is_favorite=False, reviewed_at=now, captured_at=today, attributes={"sunglasses": True}),
        _make_gallery_row(12, keyword="carlos sainz", is_favorite=False, reviewed_at=now, captured_at=today, attributes={"sunglasses": False}),
        _make_gallery_row(13, keyword="carlos sainz", is_favorite=False, reviewed_at=None, captured_at=today, attributes={"sunglasses": False}),
    ])
    db_session.commit()
    monkeypatch.setattr(speaker_design, "_usable_face", lambda row, names: not (row.attributes or {}).get("sunglasses"))

    sainz_picks = speaker_design.pick_speaker_photos(db_session, "Carlos Sainz", mood="any", limit=2)
    assert {p.id for p in sainz_picks} == {12, 13}


def test_a_free_favorite_is_offered_before_unchecked_half_body_photos(db_session, monkeypatch):
    """Max Verstappen 60077 (2026-12-19): the favorite portrait lost all 4 places to unchecked half-body photos."""
    now, today = datetime.now(timezone.utc).replace(tzinfo=None), date.today()
    monkeypatch.setattr(speaker_design, "_usable_face", lambda row, names: True)
    monkeypatch.setattr(speaker_design, "_is_half_body_source", lambda row: (row.attributes or {}).get("shot_type") == "half_body")
    half, portrait = {"shot_type": "half_body"}, {"shot_type": "portrait"}
    db_session.add_all([
        *[_make_gallery_row(i, keyword="max verstappen", captured_at=today, downloaded_at=now, attributes=half) for i in range(1, 6)],
        _make_gallery_row(20, keyword="max verstappen", reviewed_at=now, captured_at=today, downloaded_at=now, attributes=portrait),
        _make_gallery_row(21, keyword="max verstappen", is_favorite=True, reviewed_at=now, captured_at=today, downloaded_at=now, attributes=portrait),
        _make_gallery_row(22, keyword="max verstappen", is_favorite=True, reviewed_at=now, captured_at=today, downloaded_at=now,
                          attributes=half, last_used_at=now - timedelta(days=1)),
    ])
    db_session.commit()

    picks = [p.id for p in speaker_design.pick_speaker_photos(db_session, "Max Verstappen", limit=4)]
    assert picks[:2] == [21, 20]           # favorite, then checked
    assert set(picks[2:]) <= {1, 2, 3, 4, 5}  # other photos still get a place
    assert 22 not in picks                 # used yesterday: the 7-day rule still holds


def test_a_human_check_overrules_the_automatic_quality_labels(monkeypatch):
    monkeypatch.setattr(speaker_design, "_read_photo", lambda row: b"x")
    monkeypatch.setattr(speaker_design, "face_info", lambda data: {"box": (0, 0, 300, 300)})
    flagged = {"shot_type": "portrait", "people_count": 2, "quality": {"obstructed": True}}
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    def usable(attributes=flagged, **kw):
        return speaker_design._usable_face(_make_gallery_row(1, attributes=attributes, **kw), ["x"])

    assert usable() is False
    assert usable(reviewed_at=now) is True
    assert usable(is_favorite=True) is True
    assert usable({**flagged, "archival_photo": True}, reviewed_at=now) is False
    assert usable({**flagged, "caption": "rider in a helmet"}, reviewed_at=now) is False
    monkeypatch.setattr(speaker_design, "face_info", lambda data: None)
    assert usable(reviewed_at=now) is False  # no face found


def test_checked_photos_go_before_the_pick_of_the_photo_plan(db_session):
    """The plan only looks at upright photos, so a checked landscape photo must still win (job 28289)."""
    from app.services.local_layout.types import SourcePhoto
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    db_session.add_all([_make_gallery_row(1), _make_gallery_row(2, reviewed_at=now), _make_gallery_row(3), _make_gallery_row(4, is_favorite=True)])
    db_session.commit()
    photos = [SourcePhoto(f"/g/{i}.jpg", subject="x", gallery_image_id=i) for i in (1, 2, 3, 4)] + [SourcePhoto("/web.jpg", subject="x")]
    assert [p.gallery_image_id for p in photo_usage.approved_photos_first(db_session, photos)] == [2, 4, 1, 3, None]
    assert photo_usage.approved_photos_first(None, photos) == photos


# ── Addendum c & d: usage recording across all card paths ─────────────────────


def test_render_discussion_sets_last_used_at(monkeypatch, tmp_path):
    from app.tasks import design_renderer
    from app.models.publish_jobs import PublishJob, PublishJobStatus
    from app.models.target_fanpages import PublishMode, TargetFanpage

    img_file = tmp_path / "disc.jpg"
    img_file.write_bytes(b"fakejpeg")
    gi = _make_gallery_row(10, local_path=str(img_file))
    gi.is_used = False
    gi.last_used_at = None

    job = SimpleNamespace(
        id=101, fanpage_id=1, design_template_id=None, design_title="Who wins?",
        design_subtitle="DISCUSSION", design_caption="Marc Marquez",
        design_image_path=None, design_image_url=None, last_image_marker=None,
        design_engine=None, design_engine_note=None, status=PublishJobStatus.pending_design,
        last_error=None,
    )
    fanpage = SimpleNamespace(
        id=1, name="MotoGP Page", mode2_gallery_niches=["MotoGP"],
        design_expand=False, watermark_text="", accent_color=None,
        badge_discussion_enabled=True, discussion_publish_mode=PublishMode.manual_review,
    )
    tpl = SimpleNamespace(id=7, canvas_width=1080, canvas_height=1350, template_json={"objects": []})

    fake_db = MagicMock()
    def _query(model):
        q = MagicMock()
        if model is PublishJob:
            q.filter.return_value.update.return_value = 1
            q.filter_by.return_value.first.return_value = job
        elif model is TargetFanpage:
            q.filter_by.return_value.first.return_value = fanpage
        return q
    fake_db.query.side_effect = _query

    monkeypatch.setattr(design_renderer, "SessionLocal", lambda: fake_db)
    monkeypatch.setattr(design_renderer, "settings", SimpleNamespace(
        storage_base_path=str(tmp_path), storage_base_url="https://media.example.com",
        renderer_url="http://renderer:3001", design_render_scale=2,
    ))
    monkeypatch.setattr(design_images, "resolve_template", lambda *a, **kw: tpl)
    monkeypatch.setattr(design_images, "find_gallery_datauri", lambda *a, **kw: ("data:image/jpeg;base64,ZmFrZQ==", gi))
    monkeypatch.setattr(design_images, "prepare_design_images", lambda *a, **kw: (tpl.template_json, ["data:image/jpeg;base64,ZmFrZQ=="]))
    monkeypatch.setattr(design_images, "fix_unsafe_single_photo_face", lambda *a, **kw: None)
    monkeypatch.setattr(design_images, "focus_points_for", lambda *a, **kw: [[0.5, 0.4]])
    monkeypatch.setattr(design_images, "watermark_datauri", lambda *a, **kw: None)
    monkeypatch.setattr(design_renderer, "brand_look", lambda *a, **kw: None)
    monkeypatch.setattr(design_renderer, "fit_text", lambda tj, *a, **kw: tj)
    monkeypatch.setattr(design_renderer, "_release_queued_lock", lambda *a: None)
    monkeypatch.setattr(design_renderer.httpx, "post", lambda *a, **kw: SimpleNamespace(content=b"PNGDATA", raise_for_status=lambda: None))
    monkeypatch.setattr("app.services.fb_share.group_jobs.is_group_only", lambda *a, **kw: False)

    design_renderer.render_discussion.run(101)
    assert gi.is_used is True
    assert gi.last_used_at is not None


@pytest.mark.parametrize("post_direct", [True, False])
def test_render_pinterest_sets_last_used_at_both_branches(monkeypatch, tmp_path, post_direct):
    from app.tasks import design_renderer
    from app.models.publish_jobs import PublishJob, PublishJobStatus
    from app.models.target_fanpages import PublishMode, TargetFanpage

    img_file = tmp_path / "pin.jpg"
    img_file.write_bytes(b"fakejpeg")
    gi = _make_gallery_row(20, local_path=str(img_file))
    gi.is_used = False
    gi.last_used_at = None

    job = SimpleNamespace(
        id=202, fanpage_id=2, source_gallery_image_id=20, design_template_id=None,
        design_title="Classic Rossi", design_subtitle="", design_caption="",
        design_image_path=None, design_image_url=None, last_image_marker=None,
        design_engine=None, design_engine_note=None, status=PublishJobStatus.pending_design,
        last_error=None,
    )
    fanpage = SimpleNamespace(
        id=2, name="MotoGP Page", mode2_gallery_niches=["MotoGP"],
        design_expand=False, watermark_text="", accent_color=None,
        pinterest_post_direct=post_direct, pinterest_publish_mode=PublishMode.manual_review,
    )
    tpl = SimpleNamespace(id=8, canvas_width=1080, canvas_height=1350, template_json={"objects": []})

    fake_db = MagicMock()
    def _query(model):
        q = MagicMock()
        if model is PublishJob:
            q.filter.return_value.update.return_value = 1
            q.filter_by.return_value.first.return_value = job
        elif model is TargetFanpage:
            q.filter_by.return_value.first.return_value = fanpage
        elif model is GalleryImage:
            q.filter_by.return_value.first.return_value = gi
        return q
    fake_db.query.side_effect = _query

    monkeypatch.setattr(design_renderer, "SessionLocal", lambda: fake_db)
    monkeypatch.setattr(design_renderer, "settings", SimpleNamespace(
        storage_base_path=str(tmp_path), storage_base_url="https://media.example.com",
        renderer_url="http://renderer:3001", design_render_scale=2,
    ))
    monkeypatch.setattr("app.services.pinterest_classifier.classify_pinterest_content", lambda *a, **kw: "news")
    monkeypatch.setattr(design_images, "resolve_template", lambda *a, **kw: tpl)
    monkeypatch.setattr(design_images, "photo_crops_well", lambda *a, **kw: True)
    monkeypatch.setattr(design_images, "prepare_design_images", lambda *a, **kw: (tpl.template_json, ["data:image/jpeg;base64,ZmFrZQ=="]))
    monkeypatch.setattr(design_images, "fix_unsafe_single_photo_face", lambda *a, **kw: None)
    monkeypatch.setattr(design_images, "focus_points_for", lambda *a, **kw: [[0.5, 0.4]])
    monkeypatch.setattr(design_images, "watermark_datauri", lambda *a, **kw: None)
    monkeypatch.setattr(design_renderer, "brand_look", lambda *a, **kw: None)
    monkeypatch.setattr(design_renderer, "fit_text", lambda tj, *a, **kw: tj)
    monkeypatch.setattr(design_renderer, "_release_queued_lock", lambda *a: None)
    monkeypatch.setattr(design_renderer.httpx, "post", lambda *a, **kw: SimpleNamespace(content=b"PNGDATA", raise_for_status=lambda: None))
    monkeypatch.setattr("app.services.fb_share.group_jobs.is_group_only", lambda *a, **kw: False)

    design_renderer.render_pinterest.run(202)
    assert gi.is_used is True
    assert gi.last_used_at is not None


def test_pro_poster_marks_used_gallery_photos(db_session, monkeypatch, tmp_path):
    from app.services.pro_poster import pipeline
    from app.services.pro_poster.types import (
        ArtDirection, EventContext, PhotoCandidate, PhotoCheck, PhotoSelection, PosterBrief, Subject,
    )

    hero_file = tmp_path / "hero.jpg"
    hero_file.write_bytes(b"img")
    gi = _make_gallery_row(31, local_path=str(hero_file))
    db_session.add(gi)
    db_session.commit()

    brief = PosterBrief(
        job_id=303,
        subjects=(),
        event=EventContext(series="MotoGP", year=2026),
        story_type="other",
        mood="neutral",
        badge_label="MOTOGP NEWS",
    )
    cand = PhotoCandidate(source="gallery", gallery_image_id=31, path_or_url=str(hero_file), role="hero")
    sel = PhotoSelection(
        hero=PhotoCheck(candidate=cand, person="yes", event_match="yes", obstructed=False, watermark=False, quality=5, face_frontal=True),
    )

    monkeypatch.setattr(pipeline, "_reuse_sibling_poster", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "build_brief", lambda *a, **kw: brief)
    monkeypatch.setattr(pipeline.local_layout_service, "local_layout_format", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline.local_layout_service, "clear_job_analysis", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.story_photo.fetch_story_photo", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline.photos, "select_photos", lambda *a, **kw: sel)
    monkeypatch.setattr(pipeline.concept_mod, "build_concept", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline.art_direction, "choose_layout", lambda *a, **kw: "hero_solo")
    monkeypatch.setattr(
        pipeline.art_direction, "direct",
        lambda *a, **kw: ArtDirection(layout="hero_solo", prompt="prompt", refs=(str(hero_file),), allowed_text=()),
    )
    monkeypatch.setattr(pipeline.local_layout_adapters, "prepare_pro_poster_edit", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "generate_ex", lambda *a, **kw: SimpleNamespace(image=b"GENIMG", engine="9router", meta={}))
    monkeypatch.setattr(pipeline, "is_upload_echo", lambda *a, **kw: False)
    monkeypatch.setattr(pipeline.speaker_design, "_finish", lambda b: b)
    monkeypatch.setattr(pipeline, "qa_enabled", lambda *a, **kw: False)
    monkeypatch.setattr(pipeline, "_remember_poster", lambda *a, **kw: None)

    job = SimpleNamespace(id=303, source_article_id=1, design_title="Headline", design_analysis_json={})
    fanpage = SimpleNamespace(id=1, name="MotoGP")
    article = SimpleNamespace(id=1, scraped_title="Headline", scraped_content="Story")

    res = pipeline.compose_pro_poster(db_session, fanpage, job, article)
    assert res.image == b"GENIMG"
    db_session.expire_all()
    refreshed = db_session.query(GalleryImage).filter_by(id=31).one()
    assert refreshed.is_used is True
    assert refreshed.last_used_at is not None


def test_redesign_pipeline_marks_used_gallery_photos(db_session, monkeypatch, tmp_path):
    from app.services import redesign_pipeline
    from app.services.ig_content_classifier import PostAnalysis
    from app.services.visual_sourcing import PhotoPick, PhotoPlan

    src_file = tmp_path / "src.jpg"
    src_file.write_bytes(b"srcimg")
    hero_file = tmp_path / "hero_ig.jpg"
    hero_file.write_bytes(b"heroimg")
    gi = _make_gallery_row(41, local_path=str(hero_file))
    db_session.add(gi)
    db_session.commit()

    analysis = PostAnalysis(
        type="quote", text="Great race", speaker="Marc Marquez", main_subject="Marc Marquez",
        secondary_kind="none", secondary="", inset_context="", inset_query="",
        inset_contexts=(), moment_summary="Race", radio_lines=(), weather="none",
    )
    plan = PhotoPlan(
        hero=PhotoPick(path=str(hero_file), source="gallery", gallery_id=41, url=gi.source_image_url, label="face", reason="ok"),
        inset=None, insets=(), extra=(), notes=(), inset_is_distinct=False,
    )

    monkeypatch.setattr(redesign_pipeline.local_layout_adapters, "fanpage_niches", lambda *a, **kw: ["MotoGP"])
    monkeypatch.setattr(redesign_pipeline.local_layout_service, "local_layout_format", lambda *a, **kw: None)
    monkeypatch.setattr(redesign_pipeline, "_reuse_key", lambda *a, **kw: None)
    monkeypatch.setattr(redesign_pipeline, "choose_layout", lambda *a, **kw: SimpleNamespace(layout="solo"))
    monkeypatch.setattr(redesign_pipeline, "plan_photos", lambda *a, **kw: plan)
    monkeypatch.setattr("app.services.visual_style.choose_accent", lambda *a, **kw: ("#fff", "#fff", "white"))
    monkeypatch.setattr("app.services.visual_style.choose_treatment", lambda *a, **kw: "editorial")
    monkeypatch.setattr(redesign_pipeline, "build_solo_prompt", lambda **kw: "solo prompt")
    monkeypatch.setattr(redesign_pipeline.local_layout_service, "clear_job_analysis", lambda *a, **kw: None)
    monkeypatch.setattr(redesign_pipeline.local_layout_adapters, "prepare_ig_redesign_edit", lambda *a, **kw: None)
    monkeypatch.setattr(redesign_pipeline, "generate_ex", lambda *a, **kw: SimpleNamespace(image=b"OUT", engine="9router", meta={}))
    monkeypatch.setattr(redesign_pipeline, "is_upload_echo", lambda *a, **kw: False)
    monkeypatch.setattr(redesign_pipeline, "qa_enabled", lambda *a, **kw: False)
    monkeypatch.setattr(redesign_pipeline, "_finish_card", lambda *a, **kw: (str(tmp_path / "out.png"), "https://media.example.com/out.png"))

    post = SimpleNamespace(id=1, ig_source_id=None, ig_source=None, image_local_paths=[str(src_file)], original_caption="cap")
    fanpage = SimpleNamespace(id=1, name="MotoGP")
    job = SimpleNamespace(id=404, design_analysis_json={})

    res = redesign_pipeline.redesign_card(db_session, post=post, fanpage=fanpage, job=job, pre_analysis=analysis)
    assert res.ok is True
    db_session.expire_all()
    refreshed = db_session.query(GalleryImage).filter_by(id=41).one()
    assert refreshed.is_used is True
    assert refreshed.last_used_at is not None


# ── Wording: "9Router" -> "Router" in user-facing text ────────────────────────


def test_user_facing_router_wording(monkeypatch):
    from app.api import logs as logs_api
    from app.models.ai_copy_events import AICopyEvent
    from app.models.log_handled import LogHandled
    from app.models.publish_jobs import PublishJob
    from app.models.target_fanpages import TargetFanpage
    from app.services import gallery_labeler, ig_content_classifier, image_downloader, prompt_polish
    from app.tasks import agy_gateway_watchdog

    # api/logs.py ~185
    ev = SimpleNamespace(
        id=1, context="news_copy", fanpage_id=1, outcome="recovered",
        models_tried=["m1"], final_provider="m2", error_message="err",
        created_at=datetime.now(timezone.utc),
    )
    fp = SimpleNamespace(id=1, name="F1 Page")
    fake_db = MagicMock()
    def _query(*models):
        q = MagicMock()
        if models[0] is LogHandled.entry_kind:
            q.all.return_value = []
        elif models[0] is PublishJob:
            q.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
        elif models[0] is AICopyEvent:
            q.filter.return_value.order_by.return_value.limit.return_value.all.return_value = [ev]
            q.filter.return_value.all.return_value = [ev]
        elif models[0] is TargetFanpage:
            q.filter_by.return_value.first.return_value = fp
        else:
            q.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
        return q
    fake_db.query.side_effect = _query
    res = logs_api.get_logs(db=fake_db, _=SimpleNamespace(username="admin"), category="ai", days=7, fanpage_id=None)
    assert res["logs"][0]["title"] == "Router degraded — F1 Page"

    # prompt_polish.py
    with pytest.raises(prompt_polish.PolishUnavailable) as exc_cfg:
        prompt_polish.polish_clips([], template=SimpleNamespace(raw={}), niche=None, config=None)
    assert "9Router" not in str(exc_cfg.value)
    assert "Router Codex" in str(exc_cfg.value)

    monkeypatch.setattr(prompt_polish, "get_nine_router_config", lambda: SimpleNamespace(base_url="", api_key=""))
    with pytest.raises(prompt_polish.PolishUnavailable) as exc_codex:
        prompt_polish._post_generate_codex("hi")
    assert str(exc_codex.value) == "Router is not configured"

    # agy_gateway_watchdog.py
    sent = []
    monkeypatch.setenv("AGY_GATEWAY_STATUS_URL", "http://agy/status")
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(api_key="k"))
    monkeypatch.setattr(
        agy_gateway_watchdog.httpx, "get",
        lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: {"accounts": {"acc1": {"banned": True, "banned_reason": "blocked"}}}),
    )
    monkeypatch.setattr(agy_gateway_watchdog, "_acquire_dedupe", lambda *a, **kw: True)
    agy_gateway_watchdog.check_agy_gateway(db=None, notifier=sent.append)
    assert len(sent) == 1 and "Router serves its share" in sent[0] and "9Router" not in sent[0]

    # image_downloader.py
    monkeypatch.setattr("app.services.nine_router.get_nine_router_config", lambda: SimpleNamespace(base_url="", api_key=""))
    with pytest.raises(RuntimeError, match="^Router base URL is not configured"):
        image_downloader._9router_fetch("https://example.com")

    # ig_content_classifier.py
    with pytest.raises(RuntimeError, match="^Router base URL not configured"):
        ig_content_classifier.classify_ig_image(b"123")
    with pytest.raises(RuntimeError, match="^Router base URL not configured$"):
        ig_content_classifier.analyze_ig_post(b"123", "cap")

    # design_images.py
    monkeypatch.setattr("app.services.vision_breaker.is_open", lambda: False)
    with pytest.raises(RuntimeError, match="^Router base URL not configured$"):
        design_images._vision_chat([{"type": "text", "text": "hi"}])

    # gallery_labeler.py
    tmp_img = Path("/tmp")
    monkeypatch.setattr(gallery_labeler, "_image_to_datauri", lambda *a, **kw: "data:image/jpeg;base64,QQ==")
    monkeypatch.setattr(design_images, "_vision_chat", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("rate limit")))
    with pytest.raises(gallery_labeler.LabelerUnavailable, match="^Router unavailable:"):
        gallery_labeler.label_image(str(tmp_img), provider="router")


def test_poster_heroes_skip_unusable_checked_photos_before_limiting_to_checked(db_session):
    """Three checked but blurry photos must not hide the usable unchecked portraits."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    today = date.today()
    for i in range(1, 4):
        db_session.add(_make_gallery_row(
            i, keyword="marc marquez", captured_at=today, reviewed_at=now,
            attributes={"quality": {"blurry": True}},
        ))
    db_session.add(_make_gallery_row(10, keyword="marc marquez", captured_at=today))
    db_session.commit()

    brief = PosterBrief(
        job_id=1,
        subjects=(Subject(name="Marc Marquez"),),
        event=EventContext(series="MotoGP"),
        story_type="other",
        mood="neutral",
        badge_label="MOTOGP NEWS",
    )
    heroes = [c for c in pro_photos.gather_candidates(db_session, brief) if c.role == "hero"]

    assert [c.gallery_image_id for c in heroes] == [10]
