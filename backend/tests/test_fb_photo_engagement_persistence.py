"""Regression tests for Mode 6 source minimum_likes, idea engagement fields, and _enrich_job link resolution."""

import importlib.util
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.deps import get_current_user, get_db
from app.api.publish_jobs import _enrich_job
from app.main import app
from app.models.discussion_content_ideas import DiscussionContentIdea
from app.models.discussion_topics import DiscussionTopic
from app.models.facebook_photo_ideas import FacebookPhotoIdea
from app.models.facebook_photo_sources import FacebookPhotoSource
from app.models.fanpage_news_sources import FanpageNewsSource
from app.models.fanpage_sources import FanpageSource
from app.models.fb_group_share import FbShareLane
from app.models.gallery import GalleryImage
from app.models.ig_sources import IGSource
from app.models.news_sources import NewsSource
from app.models.pinterest_content_ideas import PinterestContentIdea
from app.models.pinterest_sources import PinterestSource
from app.models.posts import Post
from app.models.publish_jobs import ContentType, PublishJob, PublishJobStatus
from app.models.target_fanpages import TargetFanpage
from app.models.yt_clip_sources import YtClipSource
from app.schemas.fanpage import FacebookPhotoIdeaUpdate


@compiles(ARRAY, "sqlite")
@compiles(JSONB, "sqlite")
def _compile_pg_types_sqlite(type_, compiler, **kw):
    return "TEXT"


@pytest.fixture
def fb_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        TargetFanpage.__table__,
        FbShareLane.__table__,
        IGSource.__table__,
        FanpageSource.__table__,
        NewsSource.__table__,
        FanpageNewsSource.__table__,
        DiscussionTopic.__table__,
        DiscussionContentIdea.__table__,
        PinterestSource.__table__,
        PinterestContentIdea.__table__,
        FacebookPhotoSource.__table__,
        FacebookPhotoIdea.__table__,
        YtClipSource.__table__,
        GalleryImage.__table__,
        Post.__table__,
        PublishJob.__table__,
    ]
    for table in tables:
        table.create(engine, checkfirst=True)

    with Session(engine) as session:
        brand = TargetFanpage(id=1, name="GP Brand", is_active=True)
        group_lane = TargetFanpage(id=2, name="GP Brand Group Lane", is_active=True)
        session.add_all([brand, group_lane])
        session.flush()
        session.add(FbShareLane(brand_fanpage_id=1, lane_fanpage_id=2))
        session.commit()
        yield session
    engine.dispose()


@contextmanager
def _auth_client(db: Session):
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, username="admin")
    app.dependency_overrides[get_db] = lambda: db
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _seed_gallery_marker(db: Session, marker_keyword: str, suffix: str) -> GalleryImage:
    gi = GalleryImage(
        keyword=marker_keyword,
        source_image_url=f"https://scontent.example.com/{suffix}.jpg#{marker_keyword}",
        local_path=f"/tmp/{suffix}.jpg",
        public_url=f"https://cdn.example.com/{suffix}.jpg",
        width=800,
        height=800,
        source_engine="facebook_photo",
        is_used=True,
        is_deleted=True,
    )
    db.add(gi)
    db.flush()
    return gi


# ─── 1. FacebookPhotoSource minimum_likes API + validation ────────────────────


@pytest.mark.parametrize("fanpage_id", [1, 2])
def test_source_minimum_likes_add_get_partial_update_and_clear(fb_db: Session, fanpage_id: int):
    """Both Brand (1) and Group lane (2) persist, partially update, and clear minimum_likes."""
    with _auth_client(fb_db) as client:
        # Older caller omitting minimum_likes stays compatible and defaults to None
        legacy_resp = client.post(
            f"/fanpages/{fanpage_id}/facebook-photo-sources",
            json={"page_url": "legacy_page"},
        )
        assert legacy_resp.status_code == 201
        assert legacy_resp.json()["minimum_likes"] is None

        # Configured boundary minimum_likes persists
        create_resp = client.post(
            f"/fanpages/{fanpage_id}/facebook-photo-sources",
            json={"page_url": "motorsport_page", "label": "Main", "format": "repost", "minimum_likes": 1},
        )
        assert create_resp.status_code == 201
        created = create_resp.json()
        assert created["minimum_likes"] == 1
        source_id = created["id"]

        # GET fanpage detail hydrates minimum_likes
        detail = client.get(f"/fanpages/{fanpage_id}")
        assert detail.status_code == 200
        by_id = {row["id"]: row for row in detail.json()["facebook_photo_sources"]}
        assert by_id[source_id]["minimum_likes"] == 1
        assert by_id[legacy_resp.json()["id"]]["minimum_likes"] is None

        # Update to upper bound
        up_max = client.put(
            f"/fanpages/{fanpage_id}/facebook-photo-sources/{source_id}",
            json={"minimum_likes": 10_000_000},
        )
        assert up_max.status_code == 200
        assert up_max.json()["minimum_likes"] == 10_000_000

        # Omitted minimum_likes in partial update preserves existing value
        partial = client.put(
            f"/fanpages/{fanpage_id}/facebook-photo-sources/{source_id}",
            json={"label": "Updated Label"},
        )
        assert partial.status_code == 200
        assert partial.json()["label"] == "Updated Label"
        assert partial.json()["minimum_likes"] == 10_000_000
        assert partial.json()["format"] == "repost"

        # Explicit null clears minimum_likes back to None
        cleared = client.put(
            f"/fanpages/{fanpage_id}/facebook-photo-sources/{source_id}",
            json={"minimum_likes": None},
        )
        assert cleared.status_code == 200
        assert cleared.json()["minimum_likes"] is None


@pytest.mark.parametrize("bad_value", [0, -1, 10_000_001, "not_a_number", True, False, 12.5])
def test_source_minimum_likes_rejects_invalid_values(fb_db: Session, bad_value):
    with _auth_client(fb_db) as client:
        valid = client.post(
            "/fanpages/1/facebook-photo-sources",
            json={"page_url": "racer_x", "minimum_likes": 250},
        )
        assert valid.status_code == 201
        source_id = valid.json()["id"]

        add_err = client.post(
            "/fanpages/1/facebook-photo-sources",
            json={"page_url": "racer_y", "minimum_likes": bad_value},
        )
        assert add_err.status_code == 422

        put_err = client.put(
            f"/fanpages/1/facebook-photo-sources/{source_id}",
            json={"minimum_likes": bad_value},
        )
        assert put_err.status_code == 422

        row = fb_db.query(FacebookPhotoSource).filter_by(id=source_id).first()
        assert row.minimum_likes == 250


def test_source_scope_isolation_and_auth_required(fb_db: Session):
    """Brand and Group lane rows remain isolated per fanpage_id and require auth."""
    with _auth_client(fb_db) as client:
        brand_src = client.post(
            "/fanpages/1/facebook-photo-sources",
            json={"page_url": "brand_src", "minimum_likes": 100},
        ).json()
        lane_src = client.post(
            "/fanpages/2/facebook-photo-sources",
            json={"page_url": "lane_src", "minimum_likes": 200},
        ).json()

        assert client.put(
            f"/fanpages/1/facebook-photo-sources/{lane_src['id']}",
            json={"minimum_likes": 999},
        ).status_code == 404
        assert client.put(
            f"/fanpages/2/facebook-photo-sources/{brand_src['id']}",
            json={"minimum_likes": 999},
        ).status_code == 404
        assert client.post(
            "/fanpages/1/facebook-photo-sources",
            json={"page_url": "bad_fmt", "format": "invalid", "minimum_likes": 100},
        ).status_code == 422

    # Without auth override, endpoint rejects unauthenticated caller
    app.dependency_overrides[get_db] = lambda: fb_db
    try:
        with TestClient(app) as unauth_client:
            resp = unauth_client.post(
                "/fanpages/2/facebook-photo-sources",
                json={"page_url": "lane_src", "minimum_likes": 200},
            )
            assert resp.status_code in (401, 403)
    finally:
        app.dependency_overrides.clear()


# ─── 2. FacebookPhotoIdea read-only engagement fields ─────────────────────────


def test_idea_engagement_fields_default_null_and_read_only_in_api(fb_db: Session):
    # Ensure editable schema does not expose engagement fields
    assert set(FacebookPhotoIdeaUpdate.model_fields) == {
        "design_title",
        "design_subtitle",
        "design_caption",
    }

    gi_old = _seed_gallery_marker(fb_db, "facebook_photo:1:111", "old")
    gi_new = _seed_gallery_marker(fb_db, "facebook_photo:1:222", "new")

    old_idea = FacebookPhotoIdea(
        fanpage_id=1,
        gallery_image_id=gi_old.id,
        category="news",
        design_title="Legacy idea",
    )
    new_idea = FacebookPhotoIdea(
        fanpage_id=1,
        gallery_image_id=gi_new.id,
        category="quote",
        design_title="Engaged idea",
        design_subtitle="Rider",
        source_post_url="https://www.facebook.com/gpfans/posts/pfbid0123",
        source_likes=4200,
        source_comments=135,
        source_reactions=4500,
    )
    fb_db.add_all([old_idea, new_idea])
    fb_db.commit()

    assert old_idea.source_post_url is None
    assert old_idea.source_likes is None
    assert old_idea.source_comments is None
    assert old_idea.source_reactions is None

    with _auth_client(fb_db) as client:
        listed = client.get("/fanpages/1/facebook-photo-ideas").json()["items"]
        by_id = {item["id"]: item for item in listed}
        assert by_id[old_idea.id]["source_post_url"] is None
        assert by_id[old_idea.id]["source_likes"] is None
        assert by_id[new_idea.id]["source_post_url"] == "https://www.facebook.com/gpfans/posts/pfbid0123"
        assert by_id[new_idea.id]["source_likes"] == 4200
        assert by_id[new_idea.id]["source_comments"] == 135
        assert by_id[new_idea.id]["source_reactions"] == 4500

        # Editable PUT must not overwrite read-only engagement fields
        edited = client.put(
            f"/fanpages/1/facebook-photo-ideas/{new_idea.id}",
            json={
                "design_title": "Edited title",
                "source_post_url": "https://evil.example/hijack",
                "source_likes": 999999,
                "source_comments": 888,
                "source_reactions": 777,
            },
        )
        assert edited.status_code == 200
        body = edited.json()
        assert body["design_title"] == "Edited title"
        assert body["source_post_url"] == "https://www.facebook.com/gpfans/posts/pfbid0123"
        assert body["source_likes"] == 4200
        assert body["source_comments"] == 135
        assert body["source_reactions"] == 4500


# ─── 3. _enrich_job Mode 6 Source on Facebook link resolution ─────────────────


def test_enrich_job_prefers_verified_idea_url_for_exact_fanpage_without_gallery_query(fb_db: Session):
    gi = _seed_gallery_marker(fb_db, "facebook_photo:1:1708825221248007", "canon")
    # Other fanpage has a different idea referencing the same gallery_image_id
    fb_db.add(
        FacebookPhotoIdea(
            fanpage_id=2,
            gallery_image_id=gi.id,
            category="news",
            design_title="Other fanpage",
            source_post_url="https://www.facebook.com/otherpage/posts/999",
        )
    )
    fb_db.add(
        FacebookPhotoIdea(
            fanpage_id=1,
            gallery_image_id=gi.id,
            category="news",
            design_title="Target fanpage",
            source_post_url="https://www.facebook.com/gpfansglobal/posts/pfbid0canonical",
        )
    )
    job = PublishJob(
        fanpage_id=1,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi.id,
        status=PublishJobStatus.pending_review,
    )
    fb_db.add(job)
    fb_db.commit()

    executed_sql: list[str] = []

    def _capture_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    event.listen(fb_db.bind, "before_cursor_execute", _capture_sql)
    try:
        out = _enrich_job(job, fb_db)
    finally:
        event.remove(fb_db.bind, "before_cursor_execute", _capture_sql)

    assert out.source_photo_url == "https://www.facebook.com/gpfansglobal/posts/pfbid0canonical"
    assert not any("gallery_images" in sql for sql in executed_sql)


def test_enrich_job_duplicate_ideas_picks_newest_created_at_then_highest_id(fb_db: Session):
    gi_ts = _seed_gallery_marker(fb_db, "facebook_photo:1:1708825221248001", "dup-ts")
    gi_tie = _seed_gallery_marker(fb_db, "facebook_photo:1:1708825221248002", "dup-tie")
    t_old = datetime(2026, 12, 1, 10, 0, 0)
    t_new = datetime(2026, 12, 1, 11, 0, 0)

    # Newer created_at must win even when the older row has a higher id.
    fb_db.add_all([
        FacebookPhotoIdea(
            id=50,
            fanpage_id=1,
            gallery_image_id=gi_ts.id,
            category="news",
            design_title="Older higher id",
            source_post_url="https://www.facebook.com/oldpage/posts/10",
            created_at=t_old,
        ),
        FacebookPhotoIdea(
            id=10,
            fanpage_id=1,
            gallery_image_id=gi_ts.id,
            category="news",
            design_title="Newer lower id",
            source_post_url="https://www.facebook.com/newpage/posts/20",
            created_at=t_new,
        ),
    ])

    # Equal created_at must break ties by highest id regardless of insertion order.
    fb_db.add_all([
        FacebookPhotoIdea(
            id=70,
            fanpage_id=1,
            gallery_image_id=gi_tie.id,
            category="news",
            design_title="Tie higher id",
            source_post_url="https://www.facebook.com/tiehigh/posts/70",
            created_at=t_new,
        ),
        FacebookPhotoIdea(
            id=60,
            fanpage_id=1,
            gallery_image_id=gi_tie.id,
            category="news",
            design_title="Tie lower id",
            source_post_url="https://www.facebook.com/tielow/posts/60",
            created_at=t_new,
        ),
    ])

    job_ts = PublishJob(
        fanpage_id=1,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi_ts.id,
        status=PublishJobStatus.pending_review,
    )
    job_tie = PublishJob(
        fanpage_id=1,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi_tie.id,
        status=PublishJobStatus.pending_review,
    )
    fb_db.add_all([job_ts, job_tie])
    fb_db.commit()

    assert _enrich_job(job_ts, fb_db).source_photo_url == "https://www.facebook.com/newpage/posts/20"
    assert _enrich_job(job_tie, fb_db).source_photo_url == "https://www.facebook.com/tiehigh/posts/70"


@pytest.mark.parametrize(
    "bad_url, marker, expected",
    [
        ("https://user@www.facebook.com/gpfans/posts/1", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://user:pass@www.facebook.com/gpfans/posts/1", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://@www.facebook.com/gpfans/posts/1", "facebook_photo:1708679397929256", "https://www.facebook.com/photo/?fbid=1708679397929256"),
        ("https://www.facebook.com:443/gpfans/posts/1", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://www.facebook.com:8443/gpfans/posts/1", "facebook_photo:1708679397929256", "https://www.facebook.com/photo/?fbid=1708679397929256"),
        ("https://www.facebook.com:/gpfans/posts/1", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://www.facebook.com:notaport/gpfans/posts/1", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://www.facebook.com:99999/gpfans/posts/1", "facebook_photo:1708679397929256", "https://www.facebook.com/photo/?fbid=1708679397929256"),
    ],
)
def test_enrich_job_rejects_userinfo_and_explicit_or_malformed_ports(
    fb_db: Session,
    bad_url: str,
    marker: str,
    expected: str,
):
    gi = _seed_gallery_marker(fb_db, marker, f"port-userinfo-{abs(hash((bad_url, marker))) % 100000}")
    fb_db.add(
        FacebookPhotoIdea(
            fanpage_id=5,
            gallery_image_id=gi.id,
            category="news",
            design_title="Bad authority",
            source_post_url=bad_url,
        )
    )
    job = PublishJob(
        fanpage_id=5,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi.id,
        status=PublishJobStatus.pending_review,
    )
    fb_db.add(job)
    fb_db.commit()

    out = _enrich_job(job, fb_db)
    assert out.source_photo_url == expected


def test_enrich_job_exact_fanpage_mismatch_falls_back_to_marker(fb_db: Session):
    gi = _seed_gallery_marker(fb_db, "facebook_photo:2:1708825221248007", "lane")
    # Idea belongs to fanpage 1, NOT job's fanpage 2
    fb_db.add(
        FacebookPhotoIdea(
            fanpage_id=1,
            gallery_image_id=gi.id,
            category="news",
            design_title="Wrong fanpage",
            source_post_url="https://www.facebook.com/wrong/posts/123",
        )
    )
    job = PublishJob(
        fanpage_id=2,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi.id,
        status=PublishJobStatus.pending_review,
    )
    fb_db.add(job)
    fb_db.commit()

    out = _enrich_job(job, fb_db)
    assert out.source_photo_url == "https://www.facebook.com/photo/?fbid=1708825221248007"


@pytest.mark.parametrize(
    "idea_url, marker, expected",
    [
        # Current marker strips fanpage_id prefix cleanly
        (None, "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        # Legacy marker preserved
        (None, "facebook_photo:1708679397929256", "https://www.facebook.com/photo/?fbid=1708679397929256"),
        # Unverified / non-Facebook / blank source_post_url falls back to marker
        ("", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://evil.example/photo/?fbid=1", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://notfacebook.com/posts/1", "facebook_photo:1708679397929256", "https://www.facebook.com/photo/?fbid=1708679397929256"),
        ("javascript:alert(1)", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        ("https://www.facebook.com/", "facebook_photo:5:1708825221248007", "https://www.facebook.com/photo/?fbid=1708825221248007"),
        # Verified subdomain URLs accepted
        ("https://m.facebook.com/story.php?story_fbid=12&id=34", "facebook_photo:5:1708825221248007", "https://m.facebook.com/story.php?story_fbid=12&id=34"),
        # Malformed markers never build an invalid link
        (None, "facebook_photo:", None),
        (None, "facebook_photo:5:", None),
        (None, "facebook_photo::1708825221248007", None),
        (None, "facebook_photo:bad:1708825221248007", None),
        (None, "facebook_photo:5:not_numeric", None),
        (None, "facebook_photo:5:123:456", None),
        (None, "facebook_photo:not_numeric", None),
        (None, "unrelated_keyword:12345", None),
    ],
)
def test_enrich_job_marker_formats_and_malformed_markers(
    fb_db: Session,
    idea_url: str | None,
    marker: str,
    expected: str | None,
):
    gi = _seed_gallery_marker(fb_db, marker, f"case-{abs(hash((idea_url, marker))) % 100000}")
    if idea_url is not None:
        fb_db.add(
            FacebookPhotoIdea(
                fanpage_id=1,
                gallery_image_id=gi.id,
                category="news",
                design_title="Title",
                source_post_url=idea_url,
            )
        )
    job = PublishJob(
        fanpage_id=1,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi.id,
        status=PublishJobStatus.pending_review,
    )
    fb_db.add(job)
    fb_db.commit()

    out = _enrich_job(job, fb_db)
    assert out.source_photo_url == expected


def test_enrich_job_non_facebook_recreate_unchanged():
    job = SimpleNamespace(
        id=99,
        post_id=None,
        fanpage_id=1,
        content_type=ContentType.news_content,
        source_article_id=None,
        source_gallery_image_id=123,
        design_title="News",
        design_image_url=None,
        design_template_id=None,
        design_subtitle=None,
        design_engine=None,
        design_engine_note=None,
        video_url=None,
        video_thumbnail_url=None,
        video_duration_s=None,
        yt_video_id=None,
        clip_start_s=None,
        clip_end_s=None,
        ai_generated_caption=None,
        ai_provider_used=None,
        status=PublishJobStatus.pending_review,
        repliz_schedule_id=None,
        attempt_count=0,
        last_error=None,
        published_at=None,
        scheduled_for=None,
        cleanup_at=None,
        created_at="2026-12-01T00:00:00",
        updated_at="2026-12-01T00:00:00",
    )
    db = MagicMock()
    db.query.return_value.filter_by.return_value.first.return_value = None

    out = _enrich_job(job, db)
    assert out.source_photo_url is None


def test_publish_job_route_returns_resolved_source_photo_url_for_brand_and_group_lane(fb_db: Session):
    gi_brand = _seed_gallery_marker(fb_db, "facebook_photo:1:111111", "route-brand")
    gi_lane = _seed_gallery_marker(fb_db, "facebook_photo:2:222222", "route-lane")
    fb_db.add(
        FacebookPhotoIdea(
            fanpage_id=1,
            gallery_image_id=gi_brand.id,
            category="news",
            design_title="Brand",
            source_post_url="https://www.facebook.com/brandpage/posts/pfbid0route",
        )
    )
    job_brand = PublishJob(
        fanpage_id=1,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi_brand.id,
        status=PublishJobStatus.pending_review,
    )
    job_lane = PublishJob(
        fanpage_id=2,
        content_type=ContentType.facebook_recreate,
        source_gallery_image_id=gi_lane.id,
        status=PublishJobStatus.pending_review,
    )
    fb_db.add_all([job_brand, job_lane])
    fb_db.commit()

    with _auth_client(fb_db) as client:
        r_brand = client.get(f"/publish-jobs/{job_brand.id}")
        assert r_brand.status_code == 200
        assert r_brand.json()["source_photo_url"] == "https://www.facebook.com/brandpage/posts/pfbid0route"

        r_lane = client.get(f"/publish-jobs/{job_lane.id}")
        assert r_lane.status_code == 200
        assert r_lane.json()["source_photo_url"] == "https://www.facebook.com/photo/?fbid=222222"


# ─── 4. Migration metadata & SQLite upgrade/downgrade sanity check ────────────


def test_migration_c80000000064_additive_and_reversible():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = (
        Path(__file__).resolve().parent.parent
        / "alembic"
        / "versions"
        / "c80000000064_facebook_photo_engagement.py"
    )
    spec = importlib.util.spec_from_file_location("mig_c80000000064", mig_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    assert mod.revision == "c80000000064"
    assert mod.down_revision == "c80000000062"

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE facebook_photo_sources (id INTEGER PRIMARY KEY, page_url TEXT)")
        conn.exec_driver_sql("CREATE TABLE facebook_photo_ideas (id INTEGER PRIMARY KEY, design_title TEXT)")

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()

    with engine.connect() as conn:
        src_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(facebook_photo_sources)").fetchall()}
        idea_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(facebook_photo_ideas)").fetchall()}
        assert "minimum_likes" in src_cols
        assert {"source_post_url", "source_likes", "source_comments", "source_reactions"} <= idea_cols

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.downgrade()

    with engine.connect() as conn:
        src_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(facebook_photo_sources)").fetchall()}
        idea_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(facebook_photo_ideas)").fetchall()}
        assert "minimum_likes" not in src_cols
        assert not ({"source_post_url", "source_likes", "source_comments", "source_reactions"} & idea_cols)
    engine.dispose()
