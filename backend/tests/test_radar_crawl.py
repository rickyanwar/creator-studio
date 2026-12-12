import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch
from sqlalchemy import DefaultClause, JSON, create_engine
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models.fanpage_sources import FanpageSource
from app.models.ig_sources import IGSource
from app.models.radar import RadarAccount, RadarPost
from app.models.target_fanpages import TargetFanpage
from app.tasks.radar_crawl import radar_crawl_tick, _process_radar_tick
from app.services.ig_viewer_scraper import ViewerBusyError


@compiles(ARRAY, "sqlite")
def _compile_array(type_, compiler, **kw):
    return "JSON"


@compiles(JSONB, "sqlite")
def _compile_jsonb(type_, compiler, **kw):
    return "JSON"


@pytest.fixture
def sqlite_session():
    tables = (
        TargetFanpage.__table__,
        IGSource.__table__,
        FanpageSource.__table__,
        RadarAccount.__table__,
        RadarPost.__table__,
    )
    saved_cols = []
    for tbl in tables:
        for col in tbl.columns:
            if isinstance(col.type, ARRAY):
                saved_cols.append((col, col.type, col.server_default))
                col.type = JSON()
                col.server_default = DefaultClause("[]") if not col.nullable else None
            elif isinstance(col.type, JSONB):
                saved_cols.append((col, col.type, col.server_default))
                col.type = JSON()

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for tbl in tables:
        tbl.create(bind=engine, checkfirst=True)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()
        for col, orig_type, orig_default in saved_cols:
            col.type = orig_type
            col.server_default = orig_default

@pytest.fixture
def mock_db():
    return MagicMock()

@pytest.fixture
def mock_redis():
    r = MagicMock()
    r.set.return_value = True # tick lock acquired
    r.get.return_value = None # no WAVE_KEY
    return r

@patch("app.tasks.radar_crawl._process_radar_tick")
def test_radar_crawl_tick_wave_active(mock_process, mock_db, mock_redis):
    # WAVE_KEY is active
    mock_redis.get.return_value = "1"

    with patch("app.tasks.radar_crawl.SessionLocal", return_value=mock_db), \
         patch("app.tasks.radar_crawl._redis", return_value=mock_redis):
        radar_crawl_tick()
        
        mock_process.assert_not_called()
        mock_redis.eval.assert_called()

@patch("app.tasks.radar_crawl._process_radar_tick")
def test_radar_crawl_tick_sleep_window(mock_process, mock_db, mock_redis):
    db_settings = MagicMock(radar_very_hot_interval_min=None, radar_hot_window_h=None, radar_hot_interval_min=None, radar_cold_interval_min=None)
    db_settings.radar_sleep_start_wib = 1
    db_settings.radar_sleep_end_wib = 6
    mock_db.query.return_value.filter_by.return_value.first.return_value = db_settings
    
    with patch("app.tasks.radar_crawl.SessionLocal", return_value=mock_db), \
         patch("app.tasks.radar_crawl._redis", return_value=mock_redis), \
         patch("app.tasks.radar_crawl.datetime") as mock_dt:
        mock_dt.now.return_value.hour = 3 # Inside sleep window
        radar_crawl_tick()
        
        mock_process.assert_not_called()
        mock_redis.eval.assert_called()


@patch("app.tasks.radar_crawl._process_radar_tick")
def test_radar_crawl_tick_disabled_with_database_sleep_values_none(
    mock_process, mock_db, mock_redis
):
    """Unset DB sleep windows must fall back safely when radar is disabled."""
    db_settings = MagicMock(
        radar_sleep_start_wib=None,
        radar_sleep_end_wib=None,
        radar_very_hot_interval_min=None,
        radar_hot_window_h=None,
        radar_hot_interval_min=None,
        radar_cold_interval_min=None,
    )
    mock_db.query.return_value.filter_by.return_value.first.return_value = db_settings

    with patch("app.tasks.radar_crawl.SessionLocal", return_value=mock_db), \
         patch("app.tasks.radar_crawl._redis", return_value=mock_redis), \
         patch("app.tasks.radar_crawl.settings.radar_sleep_start_wib", None), \
         patch("app.tasks.radar_crawl.settings.radar_sleep_end_wib", None):
        radar_crawl_tick()

    mock_process.assert_called_once()
    mock_redis.eval.assert_called()

@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
@patch("app.services.radar_ingest.ingest_medias")
def test_process_radar_tick_ordering_and_cap(mock_ingest, mock_fetch, mock_db, mock_redis):
    db_settings = MagicMock(radar_very_hot_interval_min=None, radar_hot_window_h=None, radar_hot_interval_min=None, radar_cold_interval_min=None)
    db_settings.radar_very_hot_interval_min = 8
    db_settings.radar_hot_window_h = 24
    db_settings.radar_hot_interval_min = 12
    db_settings.radar_cold_interval_min = 60
    
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    
    acc1 = MagicMock(ig_username="hot_acc", is_active=True, niche="f1", leader_score=0)
    acc2 = MagicMock(ig_username="very_hot_acc", is_active=True, niche="f1", leader_score=0)
    acc3 = MagicMock(ig_username="cold_leader", is_active=True, niche="f1", leader_score=1.0) # cold interval 30
    acc4 = MagicMock(ig_username="cold_acc", is_active=True, niche="f1", leader_score=0) # cold interval 60
    acc5 = MagicMock(ig_username="hot_acc2", is_active=True, niche="f1", leader_score=0)
    acc6 = MagicMock(ig_username="cold_acc2", is_active=True, niche="f1", leader_score=0)
    
    enabled_fanpage = MagicMock(is_active=True, radar_enabled=True, radar_niches=["f1", "motogp"])
    # Return enabled fanpage, then 6 active radar accounts, then no sources.
    mock_db.query.return_value.filter.return_value.all.side_effect = [
        [enabled_fanpage],
        [acc1, acc2, acc3, acc4, acc5, acc6], # radar accounts
        [] # ig sources
    ]
    
    # Mock last checked times in redis (all long ago)
    def hget_mock(name, key):
        return (now - timedelta(minutes=100)).isoformat()
    mock_redis.hget.side_effect = hget_mock
    
    # Mock latest posts for hotness
    # 1. hot_acc -> 12 hours old -> hot (hotness=1)
    # 2. very_hot_acc -> 30 min old -> very hot (hotness=2)
    # 3. cold_leader -> 3 days old -> cold (hotness=0)
    # 4. cold_acc -> no post -> cold
    # 5. hot_acc2 -> 10 hours old -> hot
    # 6. cold_acc2 -> no post -> cold
    
    post1 = MagicMock(taken_at=now - timedelta(hours=12))
    post2 = MagicMock(taken_at=now - timedelta(minutes=30))
    post3 = MagicMock(taken_at=now - timedelta(days=3))
    post5 = MagicMock(taken_at=now - timedelta(hours=10))
    
    # Order of querying matches the order in tracked dict
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.side_effect = [
        post1, post2, post3, None, post5, None
    ]
    
    mock_fetch.return_value = {
        "very_hot_acc": [MagicMock()],
        "hot_acc": [MagicMock()],
        "hot_acc2": [MagicMock()],
        "cold_leader": [MagicMock()],
        "cold_acc": [MagicMock()]
        # cold_acc2 should be dropped because of cap 5
    }
    
    _process_radar_tick(mock_db, mock_redis, db_settings)
    
    # Verify fetch was called with at most 5 usernames
    args, kwargs = mock_fetch.call_args
    assert len(args[0]) == 5
    assert args[0][0] == "very_hot_acc" # hotness 2
    # The next should be hot_acc and hot_acc2 (hotness 1)
    # Then cold_leader (interval 30 -> more overdue than cold_acc with interval 60)
    # Then cold_acc
    assert args[0][1:3] == ["hot_acc", "hot_acc2"] or args[0][1:3] == ["hot_acc2", "hot_acc"]
    assert "cold_leader" in args[0][3:]
    assert "cold_acc2" not in args[0]
    
    assert mock_ingest.call_count == 5

@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
def test_process_radar_tick_viewer_busy(mock_fetch, mock_db, mock_redis):
    db_settings = MagicMock(radar_very_hot_interval_min=None, radar_hot_window_h=None, radar_hot_interval_min=None, radar_cold_interval_min=None)
    
    acc1 = MagicMock(ig_username="hot_acc", is_active=True, niche="f1", leader_score=0)
    enabled_fanpage = MagicMock(is_active=True, radar_enabled=True, radar_niches=["f1"])
    mock_db.query.return_value.filter.return_value.all.side_effect = [[enabled_fanpage], [acc1], []]
    mock_redis.hget.return_value = None
    
    # No latest_post for simplicity
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    
    mock_fetch.side_effect = ViewerBusyError("busy")
    
    _process_radar_tick(mock_db, mock_redis, db_settings)
    
    # If viewer is busy, we just return, last_checked shouldn't be updated
    mock_redis.hset.assert_not_called()

@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
@patch("app.services.radar_ingest.ingest_medias")
def test_process_radar_tick_exception_per_account(mock_ingest, mock_fetch, mock_db, mock_redis):
    db_settings = MagicMock(radar_very_hot_interval_min=None, radar_hot_window_h=None, radar_hot_interval_min=None, radar_cold_interval_min=None)
    
    acc1 = MagicMock(ig_username="hot_acc", is_active=True, niche="f1", leader_score=0)
    enabled_fanpage = MagicMock(is_active=True, radar_enabled=True, radar_niches=["f1"])
    mock_db.query.return_value.filter.return_value.all.side_effect = [[enabled_fanpage], [acc1], []]
    mock_redis.hget.return_value = None
    
    # No latest_post for simplicity
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    
    # fetch_many_recent_posts returns an exception as the value for the username
    mock_fetch.return_value = {"hot_acc": Exception("some error")}
    
    _process_radar_tick(mock_db, mock_redis, db_settings)
    
    # Should update last_checked anyway
    mock_redis.hset.assert_called_once()
    assert acc1.last_error == "some error"
    mock_ingest.assert_not_called()

@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
@patch("app.tasks.crawler._ingest_mode1_medias")
@patch("app.services.radar_ingest.ingest_medias")
def test_process_radar_tick_cross_feed_mode1(mock_ingest, mock_mode1, mock_fetch, mock_db, mock_redis):
    db_settings = MagicMock(radar_very_hot_interval_min=None, radar_hot_window_h=None, radar_hot_interval_min=None, radar_cold_interval_min=None)
    
    # Has ig_source, no radar_account
    src = MagicMock(id=1, ig_username="source_acc", is_active=True)
    enabled_fanpage = MagicMock(is_active=True, radar_enabled=True, radar_niches=["f1"])

    mock_db.query.return_value.filter.return_value.all.side_effect = [[enabled_fanpage], [], [src]]
    mock_redis.hget.return_value = None
    
    # No latest_post for simplicity
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    
    # Say it is tracked by Mode 1 too
    mock_db.query.return_value.scalar.return_value = True 
    
    mock_fetch.return_value = {"source_acc": [MagicMock()]}
    
    _process_radar_tick(mock_db, mock_redis, db_settings)
    
    mock_ingest.assert_called_once()
    mock_mode1.assert_called_once()


def test_process_radar_tick_skips_all_sources_when_radar_disabled(mock_db, mock_redis):
    db_settings = MagicMock()
    disabled = MagicMock(is_active=True, radar_enabled=False, radar_niches=[])
    mock_db.query.return_value.filter_by.return_value.first.return_value = db_settings
    mock_db.query.return_value.filter.return_value.all.return_value = []

    with patch("app.services.ig_viewer_scraper.fetch_many_recent_posts") as fetch:
        _process_radar_tick(mock_db, mock_redis, db_settings)

    fetch.assert_not_called()


def test_process_radar_tick_uses_only_enabled_fanpage_niches(mock_db, mock_redis):
    db_settings = MagicMock(radar_very_hot_interval_min=8, radar_hot_window_h=24, radar_hot_interval_min=12, radar_cold_interval_min=60)
    enabled = MagicMock(is_active=True, radar_enabled=True, radar_niches=["f1"])
    account_f1 = MagicMock(ig_username="f1-driver", is_active=True, niche="f1", leader_score=0)
    account_motogp = MagicMock(ig_username="moto-rider", is_active=True, niche="motogp", leader_score=0)
    mock_db.query.return_value.filter.return_value.all.side_effect = [[enabled], [account_f1, account_motogp], []]
    mock_redis.hget.return_value = None
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None

    with patch("app.services.ig_viewer_scraper.fetch_many_recent_posts") as fetch:
        fetch.return_value = {"f1-driver": []}
        _process_radar_tick(mock_db, mock_redis, db_settings)

    assert fetch.call_args.args[0] == ["f1-driver"]


@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
@patch("app.services.radar_ingest.ingest_medias")
def test_process_radar_tick_rolls_back_after_ingest_error(mock_ingest, mock_fetch, mock_db, mock_redis):
    """A DB error while ingesting one account must roll back so the tick can go on."""
    db_settings = MagicMock(radar_very_hot_interval_min=None, radar_hot_window_h=None, radar_hot_interval_min=None, radar_cold_interval_min=None)
    acc1 = MagicMock(ig_username="bad_acc", is_active=True, niche="f1", leader_score=0, avg_scrape_seconds=None)
    enabled_fanpage = MagicMock(is_active=True, radar_enabled=True, radar_niches=["f1"])
    mock_db.query.return_value.filter.return_value.all.side_effect = [[enabled_fanpage], [acc1], []]
    mock_redis.hget.return_value = None
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    mock_fetch.return_value = {"bad_acc": [MagicMock()]}
    mock_ingest.side_effect = Exception("value too long")

    _process_radar_tick(mock_db, mock_redis, db_settings)

    mock_db.rollback.assert_called_once()
    assert acc1.last_error == "ingest failed: value too long"


@pytest.mark.parametrize(
    ("fetch_result", "expected_error", "expected_commits"),
    [
        pytest.param({"acc": []}, None, 1, id="empty-list"),
        pytest.param({}, "previous error", 0, id="absent"),
        pytest.param({"acc": None}, "previous error", 0, id="none"),
        pytest.param({"acc": Exception("viewer failed")}, "viewer failed", 1, id="exception"),
    ],
)
@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
@patch("app.tasks.crawler._ingest_mode1_medias")
@patch("app.services.radar_ingest.ingest_medias")
def test_process_radar_tick_non_post_results_last_error(
    mock_ingest,
    mock_mode1,
    mock_fetch,
    mock_db,
    mock_redis,
    fetch_result,
    expected_error,
    expected_commits,
):
    """Empty [] clears and commits last_error; absent/None preserves it; exception stores it; none ingest."""
    db_settings = MagicMock(
        radar_very_hot_interval_min=None,
        radar_hot_window_h=None,
        radar_hot_interval_min=None,
        radar_cold_interval_min=None,
    )
    acc = MagicMock(
        ig_username="acc",
        is_active=True,
        niche="f1",
        leader_score=0,
        last_error="previous error",
        avg_scrape_seconds=12.5,
    )
    enabled_fanpage = MagicMock(is_active=True, radar_enabled=True, radar_niches=["f1"])
    mock_db.query.return_value.filter.return_value.all.side_effect = [[enabled_fanpage], [acc], []]
    mock_redis.hget.return_value = None
    mock_db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    mock_fetch.return_value = fetch_result

    _process_radar_tick(mock_db, mock_redis, db_settings)

    mock_redis.hset.assert_called_once()
    assert acc.last_error == expected_error
    assert acc.avg_scrape_seconds == 12.5
    assert mock_db.commit.call_count == expected_commits
    mock_ingest.assert_not_called()
    mock_mode1.assert_not_called()


def _radar_db_settings():
    return MagicMock(
        radar_very_hot_interval_min=8,
        radar_hot_window_h=24,
        radar_hot_interval_min=12,
        radar_cold_interval_min=60,
    )


@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
def test_process_radar_tick_skips_all_unused_accounts_sql(mock_fetch, sqlite_session, mock_redis):
    """No Instagram fetch runs when RadarAccounts and viral_only IGSources lack an active consumer."""
    mock_redis.hget.return_value = None
    mock_fetch.return_value = {}

    fp_active_radar_mode1_off = TargetFanpage(
        name="Radar Active Mode1 Off",
        is_active=True,
        radar_enabled=True,
        mode1_ig_repost_enabled=False,
        radar_niches=["f1"],
    )
    fp_inactive = TargetFanpage(
        name="Inactive Page",
        is_active=False,
        radar_enabled=True,
        mode1_ig_repost_enabled=True,
        radar_niches=["motogp"],
    )
    fp_radar_off = TargetFanpage(
        name="Radar Off",
        is_active=True,
        radar_enabled=False,
        mode1_ig_repost_enabled=True,
        radar_niches=["ufc"],
    )
    sqlite_session.add_all([fp_active_radar_mode1_off, fp_inactive, fp_radar_off])
    sqlite_session.flush()

    # Unused RadarAccounts: inactive in enabled niche, active in inactive-page niche, active in radar-off niche
    acc_inactive = RadarAccount(ig_username="inactive_radar", is_active=False, niche="f1", leader_score=0)
    acc_inactive_fp_niche = RadarAccount(ig_username="dead_niche_acc", is_active=True, niche="motogp", leader_score=0)
    acc_radar_off_niche = RadarAccount(ig_username="off_niche_acc", is_active=True, niche="ufc", leader_score=0)

    # Unused viral_only IGSources: Mode 1 off on target page, inactive link, every_post trigger, inactive source, radar-off page
    src_mode1_off = IGSource(ig_username="viral_mode1_off", is_active=True, album_image_indices=[1])
    src_inactive_link = IGSource(ig_username="viral_inactive_link", is_active=True, album_image_indices=[1])
    src_every_post = IGSource(ig_username="every_post_src", is_active=True, album_image_indices=[1])
    src_inactive = IGSource(ig_username="viral_inactive_src", is_active=False, album_image_indices=[1])
    src_radar_off = IGSource(ig_username="viral_radar_off", is_active=True, album_image_indices=[1])

    fp_active_both = TargetFanpage(
        name="Active Both",
        is_active=True,
        radar_enabled=True,
        mode1_ig_repost_enabled=True,
        radar_niches=[],
    )
    sqlite_session.add_all([
        acc_inactive, acc_inactive_fp_niche, acc_radar_off_niche,
        src_mode1_off, src_inactive_link, src_every_post, src_inactive, src_radar_off,
        fp_active_both,
    ])
    sqlite_session.flush()

    sqlite_session.add_all([
        FanpageSource(fanpage_id=fp_active_radar_mode1_off.id, ig_source_id=src_mode1_off.id, is_active=True, trigger="viral_only"),
        FanpageSource(fanpage_id=fp_active_both.id, ig_source_id=src_inactive_link.id, is_active=False, trigger="viral_only"),
        FanpageSource(fanpage_id=fp_active_both.id, ig_source_id=src_every_post.id, is_active=True, trigger="every_post"),
        FanpageSource(fanpage_id=fp_active_both.id, ig_source_id=src_inactive.id, is_active=True, trigger="viral_only"),
        FanpageSource(fanpage_id=fp_radar_off.id, ig_source_id=src_radar_off.id, is_active=True, trigger="viral_only"),
    ])
    sqlite_session.commit()

    _process_radar_tick(sqlite_session, mock_redis, _radar_db_settings())

    mock_fetch.assert_not_called()


@patch("app.services.ig_viewer_scraper.fetch_many_recent_posts")
def test_process_radar_tick_fetches_active_niche_without_mode1_and_usable_viral_only_sql(
    mock_fetch, sqlite_session, mock_redis
):
    """Active niche RadarAccounts fetch even with Mode 1 off; standalone viral_only requires Mode 1 on."""
    mock_redis.hget.return_value = None
    mock_fetch.return_value = {"niche_leader": [], "viral_usable": []}

    fp_niche_only = TargetFanpage(
        name="Niche Radar Only",
        is_active=True,
        radar_enabled=True,
        mode1_ig_repost_enabled=False,
        radar_niches=["f1"],
    )
    fp_viral_usable = TargetFanpage(
        name="Viral Only Usable",
        is_active=True,
        radar_enabled=True,
        mode1_ig_repost_enabled=True,
        radar_niches=[],
    )
    sqlite_session.add_all([fp_niche_only, fp_viral_usable])
    sqlite_session.flush()

    acc_niche = RadarAccount(ig_username="niche_leader", is_active=True, niche="f1", leader_score=0)
    src_usable = IGSource(ig_username="viral_usable", is_active=True, album_image_indices=[1])
    src_unusable = IGSource(ig_username="viral_unusable", is_active=True, album_image_indices=[1])
    sqlite_session.add_all([acc_niche, src_usable, src_unusable])
    sqlite_session.flush()

    sqlite_session.add_all([
        FanpageSource(fanpage_id=fp_viral_usable.id, ig_source_id=src_usable.id, is_active=True, trigger="viral_only"),
        FanpageSource(fanpage_id=fp_niche_only.id, ig_source_id=src_unusable.id, is_active=True, trigger="viral_only"),
    ])
    sqlite_session.commit()

    _process_radar_tick(sqlite_session, mock_redis, _radar_db_settings())

    mock_fetch.assert_called_once()
    assert set(mock_fetch.call_args.args[0]) == {"niche_leader", "viral_usable"}
