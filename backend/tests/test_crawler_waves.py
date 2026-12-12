"""Crawl wave orchestration without external services."""

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from app.tasks import crawler
from app.services.ig_viewer_scraper import ViewerBusyError, ViewerScrapeError


class FakeRedis:
    def __init__(self):
        self.values = {}
        self.ttls = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.values:
            return False
        self.values[key] = value
        if ex:
            self.ttls[key] = ex
        return True

    def eval(self, script, keys, *args):
        key = args[0]
        owner = args[keys]
        if self.get(key) != owner:
            return 0
        if script == crawler._REFRESH_WAVE:
            self.ttls[key] = args[keys + 1]
        elif script == crawler._FINISH_WAVE:
            del self.values[key]
            self.values[args[1]] = args[keys + 1]
        else:
            del self.values[key]
        return 1


@pytest.fixture
def setup_wave(monkeypatch):
    r = FakeRedis()
    db = MagicMock()
    dispatch = MagicMock()
    monkeypatch.setattr(crawler, "_wave_redis", lambda: r)
    monkeypatch.setattr(crawler, "SessionLocal", lambda: db)
    monkeypatch.setattr(crawler.crawl_wave_step, "apply_async", dispatch)
    monkeypatch.setattr(crawler, "_in_sleep_window", lambda: False)
    return r, db, dispatch


def test_one_wave_ordered_nulls_first(setup_wave):
    r, db, dispatch = setup_wave
    # Query emits IDs in SQL order; assert SQL order includes NULLS FIRST and ID tie-break.
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [
        SimpleNamespace(id=4), SimpleNamespace(id=2), SimpleNamespace(id=3),
    ]
    crawler.crawl_all_sources.run(manual=True)
    order = db.query.return_value.filter.return_value.order_by.call_args.args
    assert "NULLS FIRST" in str(order[0]).upper()
    assert "ig_sources.id" in str(order[1])
    assert dispatch.call_args.kwargs["args"][1:3] == [[4, 2, 3], 0]
    crawler.crawl_all_sources.run(manual=True)
    dispatch.assert_called_once()
    assert db.close.call_count == 1
    assert r.ttls[crawler.WAVE_KEY] == 1800


def test_interval_uses_wave_end_not_last_source(setup_wave):
    r, db, dispatch = setup_wave
    r.set(crawler.WAVE_END_KEY, (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat())
    db.query.return_value.filter_by.return_value.first.return_value = SimpleNamespace(crawl_interval_minutes=25)
    crawler.crawl_all_sources.run()
    dispatch.assert_not_called()
    assert db.query.return_value.scalar.call_count == 0


def test_interval_falls_back_to_last_checked_when_no_wave_end(setup_wave):
    _, db, dispatch = setup_wave
    db.query.return_value.filter_by.return_value.first.return_value = SimpleNamespace(crawl_interval_minutes=25)
    db.query.return_value.scalar.return_value = datetime.now(timezone.utc) - timedelta(minutes=1)
    crawler.crawl_all_sources.run()
    db.query.return_value.scalar.assert_called_once()
    dispatch.assert_not_called()


def test_next_step_and_finish(setup_wave, monkeypatch, caplog):
    r, db, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner", ex=1800)
    monkeypatch.setattr(crawler, "_crawl_source", lambda db, source_id: None)
    monkeypatch.setattr(crawler.random, "randint", lambda a, b: 42)
    started = datetime.now(timezone.utc).timestamp()
    crawler.crawl_wave_step.run("owner", [1], 0, False, started)
    assert dispatch.call_args.kwargs["args"] == ["owner", [1], 1, False]
    assert dispatch.call_args.kwargs["countdown"] == 42
    assert db.close.call_count == 1
    with caplog.at_level(logging.INFO):
        crawler.crawl_wave_step.run("owner", [1], 1, False, started)
    assert r.get(crawler.WAVE_KEY) is None
    assert datetime.fromisoformat(r.get(crawler.WAVE_END_KEY)) >= datetime.fromtimestamp(started, timezone.utc)
    assert "sources crawled=1 failed=0" in caplog.text


def test_busy_retries_same_index(setup_wave, monkeypatch):
    r, db, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner")
    monkeypatch.setattr(crawler, "_crawl_source", lambda db, source_id: (_ for _ in ()).throw(ViewerBusyError("busy")))
    crawler.crawl_wave_step.run("owner", [9, 10], 0, False, datetime.now(timezone.utc).timestamp())
    assert dispatch.call_args.kwargs["args"] == ["owner", [9, 10], 0, False]
    assert dispatch.call_args.kwargs["countdown"] == 60
    assert dispatch.call_args.kwargs["kwargs"]["busy_attempts"] == 1
    db.rollback.assert_called_once()


def test_busy_deadline_skips_with_warning(setup_wave, monkeypatch, caplog):
    r, db, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner")
    monkeypatch.setattr(crawler, "_crawl_source", lambda db, source_id: (_ for _ in ()).throw(ViewerBusyError("busy")))
    with caplog.at_level(logging.WARNING):
        crawler.crawl_wave_step.run("owner", [9, 10], 0, False,
                                    datetime.now(timezone.utc).timestamp() - crawler.WAVE_DEADLINE, busy_attempts=3)
    assert "deadline reached; skipping source 9 after 4 busy attempts" in caplog.text
    assert dispatch.call_args.kwargs["args"][2] == 1
    assert dispatch.call_args.kwargs["kwargs"]["failed"] == 1


def test_superseded_stops(setup_wave, monkeypatch):
    r, db, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "new-owner")
    crawl = MagicMock()
    monkeypatch.setattr(crawler, "_crawl_source", crawl)
    crawler.crawl_wave_step.run("old-owner", [9], 0, False, 0)
    crawl.assert_not_called()
    dispatch.assert_not_called()
    assert r.get(crawler.WAVE_KEY) == "new-owner"


def test_manual_next_step_no_delay(setup_wave, monkeypatch):
    r, _, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner")
    monkeypatch.setattr(crawler, "_crawl_source", lambda db, source_id: None)
    crawler.crawl_wave_step.run("owner", [9], 0, True, datetime.now(timezone.utc).timestamp())
    assert dispatch.call_args.kwargs["countdown"] == 0


def test_other_failure_records_error_and_continues(setup_wave, monkeypatch):
    r, db, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner")
    source = SimpleNamespace(last_checked_at=None, last_crawl_error=None)
    db.query.return_value.filter_by.return_value.first.return_value = source
    monkeypatch.setattr(crawler, "_crawl_source", lambda db, source_id: (_ for _ in ()).throw(ValueError("broken")))
    crawler.crawl_wave_step.run("owner", [9], 0, True, datetime.now(timezone.utc).timestamp())
    assert source.last_crawl_error == "broken"
    assert source.last_checked_at is not None
    assert dispatch.call_args.kwargs["kwargs"]["failed"] == 1


def test_viewer_scrape_error_records_sanitized_diagnostics_skips_ingest_and_increments_failed(setup_wave, monkeypatch):
    from app.models.ig_sources import ScraperBackend

    r, db, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner")
    source = SimpleNamespace(
        id=9,
        ig_username="testuser",
        is_active=True,
        scraper_backend=ScraperBackend.viewer,
        last_checked_at=None,
        last_crawl_error=None,
    )
    db.query.return_value.filter_by.return_value.first.return_value = source
    db.query.return_value.scalar.return_value = True
    db.in_transaction.return_value = False

    ingest_mock = MagicMock()
    radar_mock = MagicMock()
    monkeypatch.setattr(crawler, "_ingest_mode1_medias", ingest_mock)
    monkeypatch.setattr(crawler, "_try_radar_ingest", radar_mock)
    exc = ViewerScrapeError(
        tier_errors={
            "gramsnap": "Failed https://user:pass@gramsnap.com/p?token=secret",
            "anonyig": "Bearer secret_tok " + ("x" * 600),
        }
    )
    monkeypatch.setattr("app.services.ig_viewer_scraper.fetch_recent_posts", MagicMock(side_effect=exc))

    crawler.crawl_wave_step.run("owner", [9, 10], 0, True, datetime.now(timezone.utc).timestamp())

    ingest_mock.assert_not_called()
    radar_mock.assert_not_called()
    db.rollback.assert_called_once()
    db.commit.assert_called_once()
    assert source.last_checked_at is not None
    assert source.last_crawl_error is not None
    assert source.last_crawl_error.startswith("Viewer: all tiers failed (")
    assert len(source.last_crawl_error) <= 512
    assert "https://gramsnap.com/p" in source.last_crawl_error
    assert "Bearer [REDACTED]" in source.last_crawl_error
    for leaked in ("user:pass", "token=secret", "secret_tok"):
        assert leaked not in source.last_crawl_error
    assert dispatch.call_args.kwargs["args"] == ["owner", [9, 10], 1, True]
    assert dispatch.call_args.kwargs["kwargs"]["failed"] == 1


# ═════════════════════════════════════════════════════════════════════════════
# G3 — wave source filter: active fanpage + mode1_ig_repost_enabled=True
# ═════════════════════════════════════════════════════════════════════════════

def _run_wave_and_capture_filter(monkeypatch, sources_result):
    """Run crawl_all_sources(manual=True) and return the positional args
    passed to db.query(IGSource).filter(...)."""
    r = FakeRedis()
    dispatch = MagicMock()
    monkeypatch.setattr(crawler, "_wave_redis", lambda: r)
    monkeypatch.setattr(crawler, "_in_sleep_window", lambda: False)
    monkeypatch.setattr(crawler.crawl_wave_step, "apply_async", dispatch)

    captured_filter_args = []

    class CapturingQuery:
        def filter(self, *args):
            captured_filter_args.extend(args)
            q = MagicMock()
            q.order_by.return_value.all.return_value = sources_result
            return q

    db = MagicMock()
    db.query.return_value = CapturingQuery()
    db.close = MagicMock()
    monkeypatch.setattr(crawler, "SessionLocal", lambda: db)

    crawler.crawl_all_sources.run(manual=True)
    return captured_filter_args


def test_g3_filter_includes_target_fanpage_is_active(monkeypatch):
    """EXISTS subquery must reference target_fanpages.is_active."""
    args = _run_wave_and_capture_filter(monkeypatch, [])
    filter_str = " ".join(str(a) for a in args)
    assert "target_fanpages.is_active" in filter_str


def test_g3_filter_includes_mode1_ig_repost_enabled(monkeypatch):
    """EXISTS subquery must reference mode1_ig_repost_enabled."""
    args = _run_wave_and_capture_filter(monkeypatch, [])
    filter_str = " ".join(str(a) for a in args)
    assert "mode1_ig_repost_enabled" in filter_str


def test_g3_filter_includes_fanpage_sources_is_active(monkeypatch):
    """EXISTS subquery must still reference fanpage_sources.is_active."""
    args = _run_wave_and_capture_filter(monkeypatch, [])
    filter_str = " ".join(str(a) for a in args)
    assert "fanpage_sources.is_active" in filter_str


def test_g3_sources_with_qualifying_fanpage_are_dispatched(monkeypatch):
    """Sources returned by the filtered query are dispatched in wave."""
    sources = [SimpleNamespace(id=7), SimpleNamespace(id=3)]
    dispatch = MagicMock()
    r = FakeRedis()
    monkeypatch.setattr(crawler, "_wave_redis", lambda: r)
    monkeypatch.setattr(crawler, "_in_sleep_window", lambda: False)
    monkeypatch.setattr(crawler.crawl_wave_step, "apply_async", dispatch)

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = sources
    db.close = MagicMock()
    monkeypatch.setattr(crawler, "SessionLocal", lambda: db)

    crawler.crawl_all_sources.run(manual=True)
    dispatched_ids = dispatch.call_args.kwargs["args"][1]
    assert dispatched_ids == [7, 3]


def test_g3_no_qualifying_fanpage_dispatches_empty_list(monkeypatch):
    """When the filter returns no sources, wave step gets an empty list."""
    dispatch = MagicMock()
    r = FakeRedis()
    monkeypatch.setattr(crawler, "_wave_redis", lambda: r)
    monkeypatch.setattr(crawler, "_in_sleep_window", lambda: False)
    monkeypatch.setattr(crawler.crawl_wave_step, "apply_async", dispatch)

    db = MagicMock()
    db.query.return_value.filter.return_value.order_by.return_value.all.return_value = []
    db.close = MagicMock()
    monkeypatch.setattr(crawler, "SessionLocal", lambda: db)

    crawler.crawl_all_sources.run(manual=True)
    dispatched_ids = dispatch.call_args.kwargs["args"][1]
    assert dispatched_ids == []


@pytest.fixture
def crawler_sqlite():
    from sqlalchemy import DefaultClause, create_engine
    from sqlalchemy.dialects.postgresql import ARRAY, JSONB
    from sqlalchemy.ext.compiler import compiles
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.models.fanpage_sources import FanpageSource
    from app.models.ig_sources import IGSource
    from app.models.social_publishing import SocialDestination
    from app.models.target_fanpages import TargetFanpage

    @compiles(ARRAY, "sqlite")
    def _compile_array(type_, compiler, **kw):
        return "JSON"

    @compiles(JSONB, "sqlite")
    def _compile_jsonb(type_, compiler, **kw):
        return "JSON"

    sd_col = SocialDestination.__table__.columns["supported_media"]
    orig_sd = sd_col.server_default
    sd_col.server_default = DefaultClause("[]")

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in (IGSource.__table__, TargetFanpage.__table__, FanpageSource.__table__, SocialDestination.__table__):
        table.create(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        yield db, Session
    finally:
        db.close()
        engine.dispose()
        sd_col.server_default = orig_sd


@pytest.mark.parametrize(
    "link_kwargs,page_kwargs,expected",
    [
        pytest.param({"is_active": True, "trigger": "every_post"}, {"is_active": True, "mode1_ig_repost_enabled": True, "is_connected": True, "repliz_account_id": "rep-1", "radar_enabled": False}, True, id="ordinary-radar-off"),
        pytest.param({"is_active": True, "trigger": "every_post", "ig_recreate_enabled": True}, {"is_active": True, "mode1_ig_repost_enabled": True, "is_connected": True, "repliz_account_id": "rep-1", "radar_enabled": False}, True, id="recreate-override"),
        pytest.param({"is_active": True, "trigger": "every_post"}, {"is_active": True, "mode1_ig_repost_enabled": True, "is_connected": False, "repliz_account_id": None, "radar_enabled": True}, False, id="ordinary-no-destination"),
        pytest.param(None, None, False, id="no-link"),
        pytest.param({"is_active": False, "trigger": "every_post"}, {"is_active": True, "mode1_ig_repost_enabled": True, "is_connected": True, "repliz_account_id": "rep-1", "radar_enabled": True}, False, id="inactive-link"),
        pytest.param({"is_active": True, "trigger": "every_post"}, {"is_active": False, "mode1_ig_repost_enabled": True, "is_connected": True, "repliz_account_id": "rep-1", "radar_enabled": True}, False, id="inactive-page"),
        pytest.param({"is_active": True, "trigger": "every_post"}, {"is_active": True, "mode1_ig_repost_enabled": False, "is_connected": True, "repliz_account_id": "rep-1", "radar_enabled": True}, False, id="mode1-disabled"),
        pytest.param({"is_active": True, "trigger": "viral_only"}, {"is_active": True, "mode1_ig_repost_enabled": True, "is_connected": True, "repliz_account_id": "rep-1", "radar_enabled": False}, False, id="viral-only-radar-off"),
        pytest.param({"is_active": True, "trigger": "viral_only"}, {"is_active": True, "mode1_ig_repost_enabled": True, "is_connected": False, "repliz_account_id": None, "radar_enabled": True}, True, id="viral-only-radar-on-no-dest"),
    ],
)
def test_eligibility_predicate_matrix(crawler_sqlite, setup_wave, monkeypatch, link_kwargs, page_kwargs, expected):
    from app.models.fanpage_sources import FanpageSource
    from app.models.ig_sources import IGSource
    from app.models.target_fanpages import TargetFanpage

    db, _ = crawler_sqlite
    r, _, dispatch = setup_wave

    src = IGSource(ig_username="acct", is_active=True)
    db.add(src)
    if page_kwargs is not None:
        fp = TargetFanpage(name="Page", **page_kwargs)
        db.add(fp)
        db.flush()
        db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=src.id, **link_kwargs))
    db.commit()

    monkeypatch.setattr(crawler, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    crawler.crawl_all_sources.run(manual=True)

    assert dispatch.call_args.kwargs["args"][1] == ([src.id] if expected else [])
    assert bool(db.query(crawler._eligible_consumer_exists(src.id)).scalar()) is expected


def test_eligibility_predicate_phone_destination_and_correlation(crawler_sqlite, setup_wave, monkeypatch):
    from sqlalchemy import select
    from app.models.fanpage_sources import FanpageSource
    from app.models.ig_sources import IGSource
    from app.models.social_publishing import SocialDestination
    from app.models.target_fanpages import TargetFanpage

    db, _ = crawler_sqlite
    r, _, dispatch = setup_wave

    src = IGSource(ig_username="phone_acct", is_active=True)
    fp = TargetFanpage(name="Phone Page", is_active=True, mode1_ig_repost_enabled=True, is_connected=False)
    db.add_all([src, fp])
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=src.id, is_active=True, trigger="every_post"))
    db.add(SocialDestination(content_project_id=fp.id, kind="facebook_page", name="Dest", mode="phone", is_active=True))
    db.commit()

    monkeypatch.setattr(crawler, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    crawler.crawl_all_sources.run(manual=True)

    assert dispatch.call_args.kwargs["args"][1] == [src.id]
    assert bool(db.query(crawler._eligible_consumer_exists(src.id)).scalar()) is True

    sql = str(select(IGSource.id).where(IGSource.is_active == True, crawler._eligible_consumer_exists(IGSource.id)))
    assert "fanpage_sources.trigger IS NULL" in sql
    assert "social_destinations.content_project_id = target_fanpages.id" in sql
    assert "fb_share_lanes.lane_fanpage_id = target_fanpages.id" in sql
    assert "FROM social_destinations \nWHERE" in sql


def test_destinationless_ordinary_source_does_not_fetch(crawler_sqlite, setup_wave, monkeypatch):
    from app.models.fanpage_sources import FanpageSource
    from app.models.ig_sources import IGSource
    from app.models.target_fanpages import TargetFanpage

    db, Session = crawler_sqlite
    r, _, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner")

    src = IGSource(ig_username="no_dest", is_active=True, last_crawl_error="prior")
    fp = TargetFanpage(
        name="Unrouted Page",
        is_active=True,
        mode1_ig_repost_enabled=True,
        is_connected=False,
        repliz_account_id=None,
    )
    db.add_all([src, fp])
    db.flush()
    db.add(FanpageSource(fanpage_id=fp.id, ig_source_id=src.id, is_active=True, trigger="every_post"))
    db.commit()

    fetch_mock = MagicMock()
    monkeypatch.setattr("app.services.ig_viewer_scraper.fetch_recent_posts", fetch_mock)
    monkeypatch.setattr(crawler, "SessionLocal", Session)

    crawler.crawl_wave_step.run("owner", [src.id, 999], 0, True, datetime.now(timezone.utc).timestamp())

    fetch_mock.assert_not_called()
    db.expire_all()
    refreshed = db.query(IGSource).filter_by(id=src.id).first()
    assert refreshed.last_checked_at is None
    assert refreshed.last_crawl_error == "prior"
    assert dispatch.call_args.kwargs["args"] == ["owner", [src.id, 999], 1, True]
    assert dispatch.call_args.kwargs["kwargs"]["failed"] == 0


def test_wave_step_skips_source_when_link_disabled_after_enqueue(crawler_sqlite, setup_wave, monkeypatch):
    from app.models.fanpage_sources import FanpageSource
    from app.models.ig_sources import IGSource
    from app.models.target_fanpages import TargetFanpage

    db, Session = crawler_sqlite
    r, _, dispatch = setup_wave
    r.set(crawler.WAVE_KEY, "owner")

    src = IGSource(ig_username="stale_acct", is_active=True, last_crawl_error="prior")
    fp = TargetFanpage(name="Page", is_active=True, mode1_ig_repost_enabled=True, is_connected=True, repliz_account_id="rep-1")
    db.add_all([src, fp])
    db.flush()
    link = FanpageSource(fanpage_id=fp.id, ig_source_id=src.id, is_active=False)
    db.add(link)
    db.commit()

    fetch_mock = MagicMock()
    monkeypatch.setattr("app.services.ig_viewer_scraper.fetch_recent_posts", fetch_mock)
    monkeypatch.setattr(crawler, "SessionLocal", Session)

    crawler.crawl_wave_step.run("owner", [src.id, 999], 0, True, datetime.now(timezone.utc).timestamp())

    fetch_mock.assert_not_called()
    db.expire_all()
    refreshed = db.query(IGSource).filter_by(id=src.id).first()
    assert refreshed.last_checked_at is None
    assert refreshed.last_crawl_error == "prior"
    assert dispatch.call_args.kwargs["args"] == ["owner", [src.id, 999], 1, True]
    assert dispatch.call_args.kwargs["kwargs"]["failed"] == 0
