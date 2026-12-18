"""Tests for Mode 6 watched-source edge cases, fresh engagement cache bypass, and watch migration."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import IntegrityError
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
from app.services.facebook_photo_engagement import FacebookPhotoEngagement, fetch_photo_engagement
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


def _candidate(fbid: str, *, image_url: str | None = None) -> FacebookPhotoCandidate:
    return FacebookPhotoCandidate(
        fbid=fbid,
        image_url=image_url or f"https://scontent.example.fbcdn.net/{fbid}.jpg",
        alt_text=f"Alt {fbid}",
        viewer_size=(800, 800),
    )


def _eng(fbid: str, likes: int | None, *, comments: int | None = 5, reactions: int | None = None) -> FacebookPhotoEngagement:
    return FacebookPhotoEngagement(
        post_url=f"https://www.facebook.com/gpfansglobal/posts/900{fbid}",
        likes=likes,
        comments=comments,
        reactions=reactions if reactions is not None else likes,
    )


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}
        self._lock = threading.Lock()
        self.get_calls = 0

    def get(self, key: str) -> str | None:
        with self._lock:
            self.get_calls += 1
            return self.store.get(key)

    def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        with self._lock:
            if nx and key in self.store:
                return False
            self.store[key] = value
            self.ttls[key] = ex
            return True

    def eval(self, script: str, numkeys: int, key: str, token: str) -> int:
        with self._lock:
            if self.store.get(key) == token:
                self.store.pop(key, None)
                self.ttls.pop(key, None)
                return 1
            return 0


def _engagement_html(*, post_id: str, photo_id: str, likes: int, reactions: int, comments: int = 4) -> str:
    payload = {
        "__bbox": {
            "result": {
                "data": {
                    "node_v2": {
                        "__typename": "Story",
                        "post_id": post_id,
                        "actors": [{"id": "100064538800001", "url": "https://www.facebook.com/GPfanscom"}],
                        "attachments": [{"media": {"id": photo_id, "__typename": "Photo"}}],
                        "story_ufi_container": {
                            "story": {
                                "feedback_context": {
                                    "feedback_target_with_context": {
                                        "comet_ufi_summary_and_actions_renderer": {
                                            "feedback": {
                                                "reaction_count": {"count": reactions},
                                                "top_reactions": {
                                                    "edges": [
                                                        {
                                                            "reaction_count": likes,
                                                            "node": {
                                                                "id": "1635855486666999",
                                                                "reaction_type": "LIKE",
                                                                "localized_name": "Like",
                                                            },
                                                        }
                                                    ]
                                                },
                                                "comment_rendering_instance": {
                                                    "comments": {"total_count": comments}
                                                },
                                            }
                                        }
                                    }
                                }
                            }
                        },
                    }
                }
            }
        }
    }
    encoded = json.dumps(payload).replace("&", r"\u0026")
    canonical = f"https://www.facebook.com/GPfanscom/posts/{post_id}"
    return (
        f"<html><head><title>GPfans | Facebook</title>"
        f'<link rel="canonical" href="{canonical}">'
        f'</head><body><script type="application/json" data-sjs>{encoded}</script></body></html>'
    )


# 8. a source with minimum_likes None writes no watch rows and reads no engagement
def test_minimum_likes_none_writes_no_watch_rows_and_reads_no_engagement(db, monkeypatch):
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    db.add(fp)
    db.add(FacebookPhotoSource(id=1, fanpage_id=1, page_url="direct_src", is_active=True, minimum_likes=None))
    db.commit()

    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: datetime(2026, 12, 19, 10, 0, 0))
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", MagicMock(return_value=[_candidate("101"), _candidate("102")]))
    fetch_eng = MagicMock(side_effect=AssertionError("fetch_photo_engagement must not be called"))
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fetch_eng)

    built = []

    def fake_build(session, fanpage, candidate, source_id, **kwargs):
        built.append((candidate.fbid, source_id, kwargs))
        return True

    monkeypatch.setattr(source_svc, "build_idea_from_candidate", fake_build)

    created = facebook_photo._topup_queue(db, fp)
    assert created == 2
    assert built == [("101", 1, {}), ("102", 1, {})]
    fetch_eng.assert_not_called()
    assert db.query(FacebookPhotoWatch).count() == 0


# 9. lowering minimum_likes later builds an already counted photo
def test_lowering_minimum_likes_later_builds_already_counted_photo(db, monkeypatch):
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    source = FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=500)
    db.add_all([fp, source])
    db.commit()

    t0 = datetime(2026, 12, 19, 10, 0, 0)
    now_box = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: now_box[0])

    grid_batches = [[_candidate("201")], []]
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *args, **kwargs: grid_batches.pop(0))

    eng_calls = []

    def fake_fetch_eng(page_url, fbid, **kwargs):
        eng_calls.append((fbid, bool(kwargs.get("fresh", False))))
        return _eng(fbid, 200)

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_fetch_eng)

    built = []

    def fake_build(session, fanpage, candidate, source_id, engagement=None):
        built.append((candidate.fbid, source_id, engagement))
        return True

    monkeypatch.setattr(source_svc, "build_idea_from_candidate", fake_build)

    # First sweep counts 200 < 500: remembered, not built.
    assert facebook_photo._topup_queue(db, fp) == 0
    assert built == []
    assert eng_calls == [("201", True)]

    # Lower minimum_likes before the next re-check is due and even after the photo left the grid.
    now_box[0] = t0 + timedelta(minutes=15)
    source.minimum_likes = 150
    db.commit()

    assert facebook_photo._topup_queue(db, fp) == 1
    assert [(fbid, sid, eng.likes) for fbid, sid, eng in built] == [("201", 1, 200)]
    # Tick 2 did not re-check with fresh=True; it only read cached counters when building the idea.
    assert eng_calls == [("201", True), ("201", False)]


# 10. a photo already marked as seen (GalleryImage keyword facebook_photo:<fanpage_id>:<fbid>, source_engine "facebook_photo") is not checked or built again
def test_seen_photo_in_gallery_is_not_checked_or_built_again(db, monkeypatch):
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    source = FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=100)
    db.add_all([fp, source])
    db.add_all([
        GalleryImage(
            keyword="facebook_photo:1:301",
            source_image_url="https://scontent.example.fbcdn.net/301.jpg#facebook_photo:1:301",
            local_path="/tmp/301.jpg",
            public_url="https://cdn.example.test/301.jpg",
            width=800,
            height=800,
            source_engine="facebook_photo",
            is_used=True,
            is_deleted=True,
        ),
        GalleryImage(
            keyword="facebook_photo:1:303",
            source_image_url="https://scontent.example.fbcdn.net/303.jpg#facebook_photo:1:303",
            local_path="/tmp/303.jpg",
            public_url="https://cdn.example.test/303.jpg",
            width=800,
            height=800,
            source_engine="facebook_photo",
            is_used=True,
            is_deleted=True,
        ),
    ])
    t0 = datetime(2026, 12, 19, 10, 0, 0)
    # Even if watch rows exist (one due for check, one above threshold), seen markers must block them.
    db.add_all([
        FacebookPhotoWatch(
            source_id=1,
            fbid="301",
            image_url="https://scontent.example.fbcdn.net/301.jpg",
            first_checked_at=t0 - timedelta(hours=2),
            last_checked_at=t0 - timedelta(hours=2),
            last_count=50,
        ),
        FacebookPhotoWatch(
            source_id=1,
            fbid="303",
            image_url="https://scontent.example.fbcdn.net/303.jpg",
            first_checked_at=t0 - timedelta(hours=2),
            last_checked_at=t0 - timedelta(hours=1),
            last_count=500,
        ),
    ])
    db.commit()

    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: t0)

    seen_args = []

    def fake_fetch_grid(page_url, limit=20, skip_fbids=None):
        skip = set(skip_fbids or ())
        seen_args.append(skip)
        return [c for c in (_candidate("301"), _candidate("302"), _candidate("303")) if c.fbid not in skip]

    monkeypatch.setattr(source_svc, "fetch_photo_candidates", fake_fetch_grid)

    checked_fbids = []

    def fake_fetch_eng(page_url, fbid, **kwargs):
        checked_fbids.append(fbid)
        return _eng(fbid, 150)

    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", fake_fetch_eng)

    built_fbids = []
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        lambda session, fanpage, candidate, source_id, engagement=None: built_fbids.append(candidate.fbid) or True,
    )

    created = facebook_photo._topup_queue(db, fp)
    assert created == 1
    assert seen_args == [{"301", "303"}]
    assert checked_fbids == ["302"]
    assert built_fbids == ["302"]


# 11. a known photo gets its new image_url from the grid
def test_known_photo_updates_image_url_from_grid(db, monkeypatch):
    fp = TargetFanpage(id=1, name="Brand", is_active=True)
    source = FacebookPhotoSource(id=1, fanpage_id=1, page_url="gpfansglobal", is_active=True, minimum_likes=100)
    db.add_all([fp, source])
    db.commit()

    t0 = datetime(2026, 12, 19, 10, 0, 0)
    now_box = [t0]
    monkeypatch.setattr(facebook_photo, "_utcnow", lambda: now_box[0])

    old_url = "https://scontent.example.fbcdn.net/401-old.jpg?oh=old"
    new_url = "https://scontent.example.fbcdn.net/401-fresh.jpg?oh=fresh"
    grid_batches = [
        [FacebookPhotoCandidate(fbid="401", image_url=old_url, alt_text="Old alt", viewer_size=(600, 600))],
        [FacebookPhotoCandidate(fbid="401", image_url=new_url, alt_text="Fresh alt", viewer_size=(1080, 1080))],
    ]
    monkeypatch.setattr(source_svc, "fetch_photo_candidates", lambda *args, **kwargs: grid_batches.pop(0))

    counts = iter([40, 180])
    monkeypatch.setattr(engagement_svc, "fetch_photo_engagement", lambda page_url, fbid, **kwargs: _eng(fbid, next(counts)))

    built_candidates = []
    monkeypatch.setattr(
        source_svc,
        "build_idea_from_candidate",
        lambda session, fanpage, candidate, source_id, engagement=None: built_candidates.append(candidate) or True,
    )

    assert facebook_photo._topup_queue(db, fp) == 0
    watch_before = db.query(FacebookPhotoWatch).filter_by(source_id=1, fbid="401").one()
    watch_id = watch_before.id
    assert watch_before.image_url == old_url
    assert watch_before.first_checked_at == t0

    now_box[0] = t0 + timedelta(hours=1)
    assert facebook_photo._topup_queue(db, fp) == 1

    watches = db.query(FacebookPhotoWatch).filter_by(source_id=1, fbid="401").all()
    assert len(watches) == 1
    assert watches[0].id == watch_id
    assert watches[0].first_checked_at == t0
    assert watches[0].image_url == new_url
    assert watches[0].alt_text == "Fresh alt"
    assert (watches[0].viewer_width, watches[0].viewer_height) == (1080, 1080)
    assert len(built_candidates) == 1
    assert built_candidates[0].image_url == new_url


# 12. fetch_photo_engagement(..., fresh=True) ignores a cached value and writes the new one; without fresh the cached value is returned
def test_fetch_photo_engagement_fresh_ignores_cached_value_and_updates_cache(monkeypatch):
    fake_redis = _FakeRedis()
    monkeypatch.setattr(engagement_svc, "_redis_client", lambda: fake_redis)

    post_id = "1504747998471917"
    photo_id = "1504747958471921"
    canonical = f"https://www.facebook.com/GPfanscom/posts/{post_id}"

    fetch_mock = MagicMock(side_effect=[
        _engagement_html(post_id=post_id, photo_id=photo_id, likes=25, reactions=40),
        _engagement_html(post_id=post_id, photo_id=photo_id, likes=210, reactions=275),
    ])
    monkeypatch.setattr("app.services.image_downloader._9router_fetch", fetch_mock)

    first = fetch_photo_engagement("GPfanscom", photo_id)
    assert first == FacebookPhotoEngagement(post_url=canonical, likes=25, comments=4, reactions=40)
    assert fetch_mock.call_count == 1

    # Without fresh, the cached value is returned without hitting the network/fetcher.
    cached = fetch_photo_engagement("https://www.facebook.com/GPfanscom/photos", photo_id)
    assert cached == first
    assert fetch_mock.call_count == 1

    # With fresh=True, the cached value is ignored and the new reading replaces it in cache.
    refreshed = fetch_photo_engagement("GPfanscom", photo_id, fresh=True)
    assert refreshed == FacebookPhotoEngagement(post_url=canonical, likes=210, comments=4, reactions=275)
    assert fetch_mock.call_count == 2

    # Subsequent non-fresh call receives the newly written cached value.
    after_refresh = fetch_photo_engagement("GPfanscom", photo_id)
    assert after_refresh == refreshed
    assert fetch_mock.call_count == 2


# 13. the migration: revision ids, upgrade and downgrade on SQLite
def test_migration_c80000000073_facebook_photo_watches():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    mig_path = (
        Path(__file__).resolve().parent.parent
        / "alembic"
        / "versions"
        / "c80000000073_facebook_photo_watches.py"
    )
    spec = importlib.util.spec_from_file_location("mig_c80000000073", mig_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    assert mod.revision == "c80000000073"
    assert mod.down_revision == "c80000000072"

    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE facebook_photo_sources (id INTEGER PRIMARY KEY, page_url TEXT)")

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()

    with engine.connect() as conn:
        tables = {
            row[0]
            for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "facebook_photo_watches" in tables
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(facebook_photo_watches)").fetchall()}
        assert {
            "id",
            "source_id",
            "fbid",
            "image_url",
            "alt_text",
            "viewer_width",
            "viewer_height",
            "first_checked_at",
            "last_checked_at",
            "last_count",
            "created_at",
        } <= cols

    # Verify unique constraint on (source_id, fbid).
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO facebook_photo_sources (id, page_url) VALUES (1, 'gpfansglobal')")
        conn.exec_driver_sql(
            "INSERT INTO facebook_photo_watches (source_id, fbid, image_url) VALUES (1, '555', 'https://example.com/a.jpg')"
        )
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO facebook_photo_watches (source_id, fbid, image_url) VALUES (1, '555', 'https://example.com/b.jpg')"
            )

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.downgrade()

    with engine.connect() as conn:
        tables = {
            row[0]
            for row in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "facebook_photo_watches" not in tables
    engine.dispose()
