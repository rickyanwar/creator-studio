import uuid
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, MagicMock
from app.models.gallery import GalleryImage
from app.models.settings import Settings
from app.tasks.gallery_labels import label_gallery_image, label_new_gallery_images
from app.services.gallery_labeler import LabelerUnavailable, LabelerError
from app.database import Base, engine, SessionLocal
from tests.test_gallery_label_budget import FakeBudgetRedis


@pytest.fixture(autouse=True)
def _mock_budget_redis():
    fake_r = FakeBudgetRedis()
    with patch("app.services.gallery_label_budget.get_budget_redis_client", return_value=fake_r):
        yield fake_r


@pytest.fixture(scope="module")
def setup_db():
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def db_session(setup_db):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.query(GalleryImage).filter(GalleryImage.source_image_url.like("http://test-%")).delete(synchronize_session=False)
        session.commit()
        session.close()


def _unique_url(prefix: str) -> str:
    return f"http://test-{prefix}-{uuid.uuid4().hex}"


def test_task_disabled_or_no_since(db_session, monkeypatch):
    s = db_session.query(Settings).filter_by(id=1).first()
    if not s:
        s = Settings(id=1, gallery_labeling_enabled=False, gallery_labeling_since=None)
        db_session.add(s)
    else:
        s.gallery_labeling_enabled = False
        s.gallery_labeling_since = None
    db_session.commit()

    with patch("app.tasks.gallery_labels.label_image") as mock_label:
        processed = label_new_gallery_images()
        assert processed == 0
        mock_label.assert_not_called()


def test_task_daily_cap_respected(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 2
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    img1 = GalleryImage(
        keyword="k1", source_image_url=_unique_url("img1"), local_path=str(tmp_path / "1.jpg"),
        public_url="http://p1", width=100, height=100, source_engine="bing",
        downloaded_at=now, labeled_at=now, attributes={"shot_type": "portrait"},
    )
    img2 = GalleryImage(
        keyword="k2", source_image_url=_unique_url("img2"), local_path=str(tmp_path / "2.jpg"),
        public_url="http://p2", width=100, height=100, source_engine="bing",
        downloaded_at=now, labeled_at=now, attributes={"shot_type": "portrait"},
    )
    img3_file = tmp_path / "3.jpg"
    img3_file.write_text("fake")
    img3 = GalleryImage(
        keyword="k3", source_image_url=_unique_url("img3"), local_path=str(img3_file),
        public_url="http://p3", width=100, height=100, source_engine="bing",
        downloaded_at=now, attributes=None, label_attempts=0,
    )
    db_session.add_all([img1, img2, img3])
    db_session.commit()

    with patch("app.tasks.gallery_labels.label_image") as mock_label:
        processed = label_new_gallery_images()
        assert processed == 0
        mock_label.assert_not_called()


def test_task_value_error_increments_attempts(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 100
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    f = tmp_path / "fail.jpg"
    f.write_text("fake")
    img = GalleryImage(
        keyword="fail", source_image_url=_unique_url("fail"), local_path=str(f),
        public_url="http://pfail", width=100, height=100, source_engine="bing",
        downloaded_at=now - timedelta(minutes=20), attributes=None, label_attempts=0,
    )
    db_session.add(img)
    db_session.commit()

    with patch("app.tasks.gallery_labels.label_image", side_effect=ValueError("invalid json")):
        label_new_gallery_images()

    db_session.refresh(img)
    assert img.label_attempts == 1
    assert "invalid json" in img.label_error


def test_task_unavailable_stops_tick_without_incrementing(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 100
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    f = tmp_path / "unavail.jpg"
    f.write_text("fake")
    img = GalleryImage(
        keyword="unavail", source_image_url=_unique_url("unavail"), local_path=str(f),
        public_url="http://punavail", width=100, height=100, source_engine="bing",
        downloaded_at=now - timedelta(minutes=20), attributes=None, label_attempts=0,
    )
    db_session.add(img)
    db_session.commit()

    with patch("app.tasks.gallery_labels.label_image", side_effect=LabelerUnavailable("429 rate limit")):
        processed = label_new_gallery_images()

    db_session.refresh(img)
    assert img.label_attempts == 0
    assert img.attributes is None


def test_task_skips_attempts_ge_3_and_deleted(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 100
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    f1 = tmp_path / "3att.jpg"
    f1.write_text("fake")
    img1 = GalleryImage(
        keyword="k", source_image_url=_unique_url("3att"), local_path=str(f1),
        public_url="http://p", width=100, height=100, source_engine="bing",
        downloaded_at=now, attributes=None, label_attempts=3,
    )
    f2 = tmp_path / "del.jpg"
    f2.write_text("fake")
    img2 = GalleryImage(
        keyword="k", source_image_url=_unique_url("del"), local_path=str(f2),
        public_url="http://p", width=100, height=100, source_engine="bing",
        downloaded_at=now, attributes=None, label_attempts=0, is_deleted=True,
    )
    # Missing file
    img3 = GalleryImage(
        keyword="k", source_image_url=_unique_url("nofile"), local_path=str(tmp_path / "missing.jpg"),
        public_url="http://p", width=100, height=100, source_engine="bing",
        downloaded_at=now, attributes=None, label_attempts=0,
    )
    db_session.add_all([img1, img2, img3])
    db_session.commit()

    with patch("app.tasks.gallery_labels.label_image") as mock_label:
        processed = label_new_gallery_images()
        assert processed == 0
        mock_label.assert_not_called()


def test_downloader_enqueues_when_enabled(tmp_path):
    with patch("app.tasks.gallery_labels.label_gallery_image.delay") as mock_delay:
        from app.tasks.gallery_downloader import _enqueue_label_if_enabled

        mock_db = MagicMock()
        mock_settings = MagicMock()
        mock_settings.gallery_labeling_enabled = True
        mock_db.query().filter_by().first.return_value = mock_settings

        _enqueue_label_if_enabled(mock_db, 123)
        mock_delay.assert_called_once_with(123)

        mock_delay.reset_mock()
        mock_settings.gallery_labeling_enabled = False
        _enqueue_label_if_enabled(mock_db, 123)
        mock_delay.assert_not_called()


def test_downloader_enqueue_swallows_broker_exception():
    with patch("app.tasks.gallery_labels.label_gallery_image.delay", side_effect=Exception("Redis connection refused")):
        from app.tasks.gallery_downloader import _enqueue_label_if_enabled

        mock_db = MagicMock()
        mock_settings = MagicMock()
        mock_settings.gallery_labeling_enabled = True
        mock_db.query().filter_by().first.return_value = mock_settings

        # Must not raise
        _enqueue_label_if_enabled(mock_db, 123)


def test_task_safety_net_15_minute_cutoff(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 100
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    # Image downloaded 5 minutes ago (< 15 min cutoff) -> should be skipped by safety net
    f_recent = tmp_path / "recent.jpg"
    f_recent.write_text("fake")
    img_recent = GalleryImage(
        keyword="recent", source_image_url=_unique_url("recent"), local_path=str(f_recent),
        public_url="http://p", width=100, height=100, source_engine="bing",
        downloaded_at=now - timedelta(minutes=5), attributes=None, label_attempts=0,
    )
    # Image downloaded 20 minutes ago (>= 15 min cutoff) -> should be picked
    f_old = tmp_path / "old.jpg"
    f_old.write_text("fake")
    img_old = GalleryImage(
        keyword="old", source_image_url=_unique_url("old"), local_path=str(f_old),
        public_url="http://p", width=100, height=100, source_engine="bing",
        downloaded_at=now - timedelta(minutes=20), attributes=None, label_attempts=0,
    )
    db_session.add_all([img_recent, img_old])
    db_session.commit()

    with patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait", "people_count": 1, "activity": "talking", "expression": "neutral", "context": {"session": "unknown", "rain": False, "night": False, "circuit_visible": False}, "livery_colors": [], "quality": {"blurry": False, "obstructed": False}, "caption": ""}):
        processed = label_new_gallery_images()
        assert processed == 1

    db_session.refresh(img_recent)
    db_session.refresh(img_old)
    assert img_recent.attributes is None
    assert img_old.attributes is not None


def test_stage_one_labels_date_only_attributes_and_preserves_metadata(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 100
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    image_file = tmp_path / "date-only.jpg"
    image_file.write_text("fake")
    img = GalleryImage(
        keyword="max verstappen f1", source_image_url=_unique_url("date-only"),
        local_path=str(image_file), public_url="http://p", width=100, height=100,
        source_engine="bing", downloaded_at=now - timedelta(minutes=20),
        captured_at=datetime(2026, 1, 2).date(),
        attributes={"captured_at_source": "getty_id", "getty_hints": {"asset_id": "abc"}},
        label_attempts=0,
    )
    db_session.add(img)
    db_session.commit()

    output = {"shot_type": "portrait", "people_count": 1, "activity": "talking", "expression": "neutral", "context": {"session": "unknown", "rain": False, "night": False, "circuit_visible": False}, "livery_colors": [], "quality": {"blurry": False, "obstructed": False}, "caption": "", "people": []}
    with patch("app.tasks.gallery_labels.label_image", return_value=output):
        assert label_new_gallery_images() == 1

    db_session.refresh(img)
    assert img.labeled_at is not None
    assert img.attributes["captured_at_source"] == "getty_id"
    assert img.attributes["getty_hints"] == {"asset_id": "abc"}


def test_label_gallery_image_skips_none_downloaded_at(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 100
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    f = tmp_path / "nodate.jpg"
    f.write_text("fake")
    img = GalleryImage(
        keyword="nodate", source_image_url=_unique_url("nodate"), local_path=str(f),
        public_url="http://p", width=100, height=100, source_engine="bing",
        downloaded_at=now, attributes=None, label_attempts=0,
    )
    db_session.add(img)
    db_session.commit()

    # Manually simulate a row or instance where downloaded_at is None (in-memory or legacy)
    with patch("app.tasks.gallery_labels.SessionLocal") as mock_session_factory:
        mock_db = MagicMock()
        mock_session_factory.return_value = mock_db
        mock_db.query(Settings).filter_by().first.return_value = s
        mock_img = MagicMock()
        mock_img.id = img.id
        mock_img.is_deleted = False
        mock_img.attributes = None
        mock_img.downloaded_at = None
        mock_db.query(GalleryImage).filter_by().first.return_value = mock_img

        with patch("app.tasks.gallery_labels._get_daily_budget", return_value=10):
            with patch("app.tasks.gallery_labels.label_image") as mock_label:
                label_gallery_image(img.id)
                mock_label.assert_not_called()


def test_label_gallery_image_force_bypasses_settings(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    s.gallery_labeling_enabled = False
    s.gallery_labeling_since = None
    db_session.commit()
    image_file = tmp_path / "force.jpg"
    image_file.write_text("fake")
    img = GalleryImage(
        keyword="forced", source_image_url=_unique_url("forced"), local_path=str(image_file),
        public_url="http://p", width=100, height=100, source_engine="manual",
        downloaded_at=datetime.now(timezone.utc), attributes=None,
    )
    db_session.add(img)
    db_session.commit()
    with patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait"}):
        label_gallery_image(img.id, force=True)
    db_session.refresh(img)
    assert img.labeled_at is not None


def test_label_gallery_image_passes_owner_hints_when_relabeling(db_session, tmp_path):
    s = db_session.query(Settings).filter_by(id=1).first()
    s.gallery_labeling_enabled = False
    s.gallery_labeling_since = None
    db_session.commit()
    image_file = tmp_path / "relabel.jpg"
    image_file.write_text("fake")
    img = GalleryImage(
        keyword="forced", source_image_url=_unique_url("relabel"), local_path=str(image_file),
        public_url="http://p", width=100, height=100, source_engine="manual",
        downloaded_at=datetime.now(timezone.utc), labeled_at=datetime.now(timezone.utc),
        attributes={"owner_hints": {"session": "race"}, "manual_fields": ["event.session"], "event": {"session": "race"}},
    )
    db_session.add(img)
    db_session.commit()
    with patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait"}) as mock_label:
        label_gallery_image(img.id, force=True, relabel=True)
    assert mock_label.call_args.kwargs["hints"] == {"session": "race"}



def test_task_ends_the_transaction_before_each_vision_call(db_session, tmp_path):
    # Incident 2026-10-24: an open transaction during a slow vision call blocked a migration.
    s = db_session.query(Settings).filter_by(id=1).first()
    now = datetime.now(timezone.utc)
    s.gallery_labeling_enabled = True
    s.gallery_labeling_daily_cap = 100
    s.gallery_labeling_since = now - timedelta(days=1)
    db_session.commit()

    f = tmp_path / "tx.jpg"
    f.write_text("fake")
    img = GalleryImage(
        keyword="tx-check", source_image_url=_unique_url("tx"), local_path=str(f),
        public_url="http://p", width=100, height=100, source_engine="bing",
        downloaded_at=now - timedelta(minutes=20), attributes=None, label_attempts=0,
    )
    db_session.add(img)
    db_session.commit()

    seen = {}

    def fake_label(path, **kwargs):
        seen[path] = (kwargs.get("keyword"), db_session.in_transaction())
        return {"shot_type": "portrait", "people_count": 1, "activity": "talking", "expression": "neutral", "context": {"session": "unknown", "rain": False, "night": False, "circuit_visible": False}, "livery_colors": [], "quality": {"blurry": False, "obstructed": False}, "caption": ""}

    with patch("app.tasks.gallery_labels.label_image", side_effect=fake_label):
        label_new_gallery_images(db=db_session)

    assert seen[str(f)] == ("tx-check", False)


def _sqlite_session():
    import json
    import sqlite3
    from sqlalchemy import create_engine
    from sqlalchemy.dialects.postgresql import ARRAY, JSONB
    from sqlalchemy.ext.compiler import compiles
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    sqlite3.register_adapter(list, json.dumps)
    sqlite3.register_adapter(dict, json.dumps)

    @compiles(ARRAY, "sqlite")
    def _arr(type_, compiler, **kw):
        return "TEXT"

    @compiles(JSONB, "sqlite")
    def _jb(type_, compiler, **kw):
        return "JSON"

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (GalleryImage, Settings):
        model.__table__.create(eng)
    db = sessionmaker(bind=eng, expire_on_commit=False)()
    orig_close = db.close
    db.close = lambda: None
    return eng, db, orig_close


class _FakeLeaseRedis:
    def __init__(self, initial: dict[str, str] | None = None):
        self._data = dict(initial or {})

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self._data:
            return False
        self._data[key] = value
        return True

    def get(self, key):
        return self._data.get(key)

    def delete(self, key):
        return int(self._data.pop(key, None) is not None)


def test_label_gallery_image_uses_agy_provider_and_skips_pending(tmp_path):
    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=10,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f_ready = tmp_path / "ready.jpg"
        f_ready.write_bytes(b"img")
        ready = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("agy-ready"),
            local_path=str(f_ready), public_url="http://p/ready", width=600, height=600,
            source_engine="bing", downloaded_at=now, label_pending=False,
        )
        f_pend = tmp_path / "pend.jpg"
        f_pend.write_bytes(b"img")
        pending = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("agy-pend"),
            local_path=str(f_pend), public_url="http://p/pend", width=600, height=600,
            source_engine="bing", downloaded_at=now, label_pending=True,
        )
        db.add_all([ready, pending])
        db.commit()

        lease_client = _FakeLeaseRedis()
        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch("app.services.muse_labeler.redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait"}) as mock_label:
            label_gallery_image(pending.id)
            mock_label.assert_not_called()
            label_gallery_image(ready.id)
            mock_label.assert_called_once()
            assert mock_label.call_args.kwargs["provider"] == "agy"
        assert ready.labeled_at is not None
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_label_gallery_image_agy_releases_budget_on_error_and_unavailable(tmp_path, _mock_budget_redis):
    from app.services.gallery_label_budget import release, reserve

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=1,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f = tmp_path / "err.jpg"
        f.write_bytes(b"img")
        img = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("agy-err"),
            local_path=str(f), public_url="http://p/err", width=600, height=600,
            source_engine="bing", downloaded_at=now, label_pending=False,
        )
        db.add(img)
        db.commit()

        lease_client = _FakeLeaseRedis()
        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch("app.services.muse_labeler.redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", side_effect=LabelerError("bad json")):
            label_gallery_image(img.id)
        assert img.label_attempts == 1
        assert reserve(1, db=db, redis_client=_mock_budget_redis) is True
        assert lease_client._data == {}

        release(redis_client=_mock_budget_redis)
        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch("app.services.muse_labeler.redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", side_effect=LabelerUnavailable("busy")):
            label_gallery_image(img.id)
        assert img.label_attempts == 1
        assert reserve(1, db=db, redis_client=_mock_budget_redis) is True
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_label_new_gallery_images_standalone_uses_agy_provider(tmp_path):
    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=10,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f = tmp_path / "standalone.jpg"
        f.write_bytes(b"img")
        img = GalleryImage(
            keyword="lewis hamilton", source_image_url=_unique_url("agy-sa"),
            local_path=str(f), public_url="http://p/sa", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=10), label_pending=False,
        )
        db.add(img)
        db.commit()

        lease_client = _FakeLeaseRedis()
        with patch("app.services.muse_labeler.redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait"}) as mock_label, \
             patch("app.tasks.gallery_labels.time.sleep"):
            processed = label_new_gallery_images(db=db, now=now)

        assert processed == 1
        mock_label.assert_called_once_with(str(f), provider="agy", keyword="lewis hamilton")
        assert img.labeled_at is not None
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_overlapping_lease_skips_without_budget_or_model_call(tmp_path, _mock_budget_redis):
    from app.services import muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f1 = tmp_path / "leased1.jpg"
        f2 = tmp_path / "free2.jpg"
        f1.write_bytes(b"img")
        f2.write_bytes(b"img")
        leased_img = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("agy-leased1"),
            local_path=str(f1), public_url="http://p/l1", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=15), label_pending=False,
        )
        free_img = GalleryImage(
            keyword="charles leclerc", source_image_url=_unique_url("agy-free2"),
            local_path=str(f2), public_url="http://p/l2", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=10), label_pending=False,
        )
        db.add_all([leased_img, free_img])
        db.commit()

        lease_key = f"{muse_labeler.LEASE_PREFIX}{leased_img.id}"
        lease_client = _FakeLeaseRedis({lease_key: "agy"})

        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait"}) as mock_label, \
             patch("app.tasks.gallery_labels.time.sleep"):
            label_gallery_image(leased_img.id)
            mock_label.assert_not_called()
            assert _mock_budget_redis.get(_get_today_key()) is None

            processed = label_new_gallery_images(db=db, now=now)

        assert processed == 1
        mock_label.assert_called_once_with(str(f2), provider="agy", keyword="charles leclerc")
        assert leased_img.labeled_at is None
        assert free_img.labeled_at is not None
        assert _mock_budget_redis.get(_get_today_key()) == "1"
        assert lease_client.get(lease_key) == "agy"
        assert f"{muse_labeler.LEASE_PREFIX}{free_img.id}" not in lease_client._data
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_refreshes_under_lease_skips_stale_before_call(tmp_path, _mock_budget_redis):
    from sqlalchemy.orm import sessionmaker
    from app.services import muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        done_ts = datetime(2026, 11, 7, 11, 30)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f_del = tmp_path / "s-del.jpg"
        f_pend = tmp_path / "s-pend.jpg"
        f_done = tmp_path / "s-done.jpg"
        f_single = tmp_path / "s-single.jpg"
        for p in (f_del, f_pend, f_done, f_single):
            p.write_bytes(b"img")

        row_del = GalleryImage(
            keyword="k", source_image_url=_unique_url("s-del"),
            local_path=str(f_del), public_url="http://p/sd", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=25), label_pending=False,
        )
        row_pend = GalleryImage(
            keyword="k", source_image_url=_unique_url("s-pend"),
            local_path=str(f_pend), public_url="http://p/sp", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=20), label_pending=False,
        )
        row_done = GalleryImage(
            keyword="k", source_image_url=_unique_url("s-done"),
            local_path=str(f_done), public_url="http://p/so", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=15), label_pending=False,
        )
        row_single = GalleryImage(
            keyword="k", source_image_url=_unique_url("s-single"),
            local_path=str(f_single), public_url="http://p/ss", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=10), label_pending=False,
        )
        db.add_all([row_del, row_pend, row_done, row_single])
        db.commit()

        lease_client = _FakeLeaseRedis()
        OtherSession = sessionmaker(bind=eng)

        def acquire_and_race(client, row_id, owner):
            if not client.set(f"{muse_labeler.LEASE_PREFIX}{row_id}", owner, nx=True, ex=muse_labeler.LEASE_SECONDS):
                return False
            with OtherSession() as other:
                if row_id == row_del.id:
                    other.query(GalleryImage).filter_by(id=row_id).update({"is_deleted": True})
                elif row_id == row_pend.id:
                    other.query(GalleryImage).filter_by(id=row_id).update({"label_pending": True})
                elif row_id in (row_done.id, row_single.id):
                    other.query(GalleryImage).filter_by(id=row_id).update({"labeled_at": done_ts})
                other.commit()
            return True

        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch.object(muse_labeler, "acquire_lease", side_effect=acquire_and_race), \
             patch("app.tasks.gallery_labels.label_image") as mock_label:
            label_gallery_image(row_single.id)
            mock_label.assert_not_called()
            assert lease_client._data == {}

            db.query(GalleryImage).filter_by(id=row_single.id).update({"labeled_at": None})
            db.commit()
            # Keep row_single out of sweep by marking deleted before sweep starts
            row_single.is_deleted = True
            db.commit()

            processed = label_new_gallery_images(db=db, now=now)

        assert processed == 0
        mock_label.assert_not_called()
        assert _mock_budget_redis.get(_get_today_key()) is None
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_refreshes_after_call_skips_stale_and_preserves_manual(tmp_path, _mock_budget_redis):
    from sqlalchemy.orm import sessionmaker
    from app.services import muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        done_ts = datetime(2026, 11, 7, 11, 45)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=10,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        paths = [tmp_path / f"inflight_{i}.jpg" for i in range(5)]
        for p in paths:
            p.write_bytes(b"img")

        r_done = GalleryImage(
            keyword="k", source_image_url=_unique_url("if-done"),
            local_path=str(paths[0]), public_url="http://p/0", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=25), label_pending=False,
        )
        r_del = GalleryImage(
            keyword="k", source_image_url=_unique_url("if-del"),
            local_path=str(paths[1]), public_url="http://p/1", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=20), label_pending=False,
        )
        r_pend = GalleryImage(
            keyword="k", source_image_url=_unique_url("if-pend"),
            local_path=str(paths[2]), public_url="http://p/2", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=15), label_pending=False,
        )
        r_manual = GalleryImage(
            keyword="lando norris", source_image_url=_unique_url("if-manual"),
            local_path=str(paths[3]), public_url="http://p/3", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=10), label_pending=False,
        )
        r_single_err = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("if-single-err"),
            local_path=str(paths[4]), public_url="http://p/4", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=5), label_pending=False,
        )
        db.add_all([r_done, r_del, r_pend, r_manual, r_single_err])
        db.commit()

        lease_client = _FakeLeaseRedis()
        OtherSession = sessionmaker(bind=eng)

        def fake_label(local_path, **kwargs):
            with OtherSession() as other:
                if local_path == str(paths[0]):
                    other.query(GalleryImage).filter_by(id=r_done.id).update({"labeled_at": done_ts, "attributes": {"existing": True}})
                elif local_path == str(paths[1]):
                    other.query(GalleryImage).filter_by(id=r_del.id).update({"is_deleted": True})
                elif local_path == str(paths[2]):
                    other.query(GalleryImage).filter_by(id=r_pend.id).update({"label_pending": True})
                elif local_path == str(paths[3]):
                    other.query(GalleryImage).filter_by(id=r_manual.id).update({
                        "attributes": {
                            "manual_fields": ["people"],
                            "people": [{"name": "Lando Norris", "source": "manual"}],
                        }
                    })
                elif local_path == str(paths[4]):
                    other.query(GalleryImage).filter_by(id=r_single_err.id).update({"labeled_at": done_ts})
                    other.commit()
                    raise LabelerError("bad image")
                other.commit()
            return {"shot_type": "portrait", "people": [{"name": "Other", "confidence": 0.9}]}

        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", side_effect=fake_label), \
             patch("app.tasks.gallery_labels.time.sleep"):
            label_gallery_image(r_single_err.id)
            assert r_single_err.labeled_at == done_ts
            assert r_single_err.label_attempts == 0
            assert r_single_err.label_error is None
            assert _mock_budget_redis.get(_get_today_key()) == "0"

            processed = label_new_gallery_images(db=db, now=now)

        assert processed == 1
        assert r_done.labeled_at == done_ts and r_done.attributes == {"existing": True}
        assert r_del.is_deleted is True and r_del.labeled_at is None
        assert r_pend.label_pending is True and r_pend.labeled_at is None
        assert r_manual.labeled_at is not None
        assert r_manual.attributes["shot_type"] == "portrait"
        assert r_manual.attributes["manual_fields"] == ["people"]
        assert r_manual.attributes["people"] == [{"name": "Lando Norris", "source": "manual"}]
        assert _mock_budget_redis.get(_get_today_key()) == "1"
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_vanished_file_after_check_consumes_attempt_and_continues(tmp_path, _mock_budget_redis):
    from PIL import Image
    from app.services import ai_caption, muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f_vanish = tmp_path / "vanish.jpg"
        f_good = tmp_path / "remain.jpg"
        Image.new("RGB", (100, 100), color="red").save(f_vanish, format="JPEG")
        Image.new("RGB", (100, 100), color="blue").save(f_good, format="JPEG")

        vanish = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("sa-vanish"),
            local_path=str(f_vanish), public_url="http://p/sv", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=20), label_pending=False,
        )
        good = GalleryImage(
            keyword="charles leclerc", source_image_url=_unique_url("sa-remain"),
            local_path=str(f_good), public_url="http://p/sr", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=10), label_pending=False,
        )
        db.add_all([vanish, good])
        db.commit()

        lease_client = _FakeLeaseRedis()

        def acquire_and_unlink(client, row_id, owner):
            if not client.set(f"{muse_labeler.LEASE_PREFIX}{row_id}", owner, nx=True, ex=muse_labeler.LEASE_SECONDS):
                return False
            if row_id == vanish.id:
                f_vanish.unlink(missing_ok=True)
            return True

        with patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch.object(muse_labeler, "acquire_lease", side_effect=acquire_and_unlink), \
             patch.object(ai_caption, "call_agy_only", return_value='{"shot_type": "portrait"}'), \
             patch.object(ai_caption, "log_ai_copy_event"), \
             patch("app.tasks.gallery_labels.time.sleep"):
            processed = label_new_gallery_images(db=db, now=now)

        assert processed == 1
        assert vanish.label_attempts == 1
        assert "FileNotFoundError" in (vanish.label_error or "")
        assert vanish.labeled_at is None
        assert good.labeled_at is not None
        assert _mock_budget_redis.get(_get_today_key()) == "1"
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_post_call_commit_failure_releases_budget_and_lease(tmp_path, _mock_budget_redis):
    from app.services import muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f = tmp_path / "commit-fail.jpg"
        f.write_bytes(b"img")
        img = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("agy-cf"),
            local_path=str(f), public_url="http://p/cf", width=600, height=600,
            source_engine="bing", downloaded_at=now, label_pending=False,
        )
        db.add(img)
        db.commit()

        lease_client = _FakeLeaseRedis()
        real_commit = db.commit
        commit_calls = 0

        def fail_post_call_commit():
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 2:
                raise RuntimeError("db write failed")
            return real_commit()

        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait"}), \
             patch.object(db, "commit", side_effect=fail_post_call_commit):
            with pytest.raises(RuntimeError, match="db write failed"):
                label_gallery_image(img.id)

        assert _mock_budget_redis.get(_get_today_key()) == "0"
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_label_gallery_image_agy_ends_transaction_before_vision_call(tmp_path):
    from app.services import muse_labeler

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f = tmp_path / "single-tx.jpg"
        f.write_bytes(b"img")
        img = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("agy-tx"),
            local_path=str(f), public_url="http://p/tx", width=600, height=600,
            source_engine="bing", downloaded_at=now, label_pending=False,
            attributes={"owner_hints": {"session": "race"}},
        )
        db.add(img)
        db.commit()

        seen = {}

        def fake_label(path, **kwargs):
            seen["in_tx"] = db.in_transaction()
            seen["hints"] = kwargs.get("hints")
            return {"shot_type": "portrait"}

        lease_client = _FakeLeaseRedis()
        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", side_effect=fake_label):
            label_gallery_image(img.id)

        assert seen == {"in_tx": False, "hints": {"session": "race"}}
        assert img.labeled_at is not None
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_sweep_labeler_error_consumes_attempt_and_continues(tmp_path, _mock_budget_redis):
    from app.services import muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f_bad = tmp_path / "sa-bad.jpg"
        f_good = tmp_path / "sa-good.jpg"
        f_bad.write_bytes(b"corrupt")
        f_good.write_bytes(b"good")

        bad = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("sa-bad"),
            local_path=str(f_bad), public_url="http://p/sb", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=20), label_pending=False,
        )
        good = GalleryImage(
            keyword="charles leclerc", source_image_url=_unique_url("sa-good"),
            local_path=str(f_good), public_url="http://p/sg", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=10), label_pending=False,
        )
        db.add_all([bad, good])
        db.commit()

        lease_client = _FakeLeaseRedis()
        with patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch(
                 "app.tasks.gallery_labels.label_image",
                 side_effect=[LabelerError("AGY invalid image (agy_invalid_image)"), {"shot_type": "portrait"}],
             ) as mock_label, \
             patch("app.tasks.gallery_labels.time.sleep"):
            processed = label_new_gallery_images(db=db, now=now)

        assert processed == 1
        assert mock_label.call_count == 2
        assert bad.label_attempts == 1
        assert "agy_invalid_image" in (bad.label_error or "")
        assert bad.labeled_at is None
        assert good.labeled_at is not None
        assert _mock_budget_redis.get(_get_today_key()) == "1"
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_vanished_file_after_check_consumes_attempt_and_continues(tmp_path, _mock_budget_redis):
    from PIL import Image
    from app.services import ai_caption, muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime(2026, 11, 7, 12, 0)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f_vanish = tmp_path / "vanish.jpg"
        f_good = tmp_path / "remain.jpg"
        Image.new("RGB", (100, 100), color="red").save(f_vanish, format="JPEG")
        Image.new("RGB", (100, 100), color="blue").save(f_good, format="JPEG")

        vanish = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("sa-vanish"),
            local_path=str(f_vanish), public_url="http://p/sv", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=20), label_pending=False,
        )
        good = GalleryImage(
            keyword="charles leclerc", source_image_url=_unique_url("sa-remain"),
            local_path=str(f_good), public_url="http://p/sr", width=600, height=600,
            source_engine="bing", downloaded_at=now - timedelta(minutes=10), label_pending=False,
        )
        db.add_all([vanish, good])
        db.commit()

        lease_client = _FakeLeaseRedis()

        def acquire_and_unlink(client, row_id, owner):
            if not client.set(f"{muse_labeler.LEASE_PREFIX}{row_id}", owner, nx=True, ex=muse_labeler.LEASE_SECONDS):
                return False
            if row_id == vanish.id:
                f_vanish.unlink(missing_ok=True)
            return True

        with patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch.object(muse_labeler, "acquire_lease", side_effect=acquire_and_unlink), \
             patch.object(ai_caption, "call_agy_only", return_value='{"shot_type": "portrait"}'), \
             patch.object(ai_caption, "log_ai_copy_event"), \
             patch("app.tasks.gallery_labels.time.sleep"):
            processed = label_new_gallery_images(db=db, now=now)

        assert processed == 1
        assert vanish.label_attempts == 1
        assert "FileNotFoundError" in (vanish.label_error or "")
        assert vanish.labeled_at is None
        assert good.labeled_at is not None
        assert _mock_budget_redis.get(_get_today_key()) == "1"
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()


def test_agy_standalone_post_call_commit_failure_releases_budget_and_lease(tmp_path, _mock_budget_redis):
    from app.services import muse_labeler
    from app.services.gallery_label_budget import _get_today_key

    eng, db, orig_close = _sqlite_session()
    try:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        db.add(Settings(
            id=1,
            gallery_new_labeler="agy",
            gallery_labeling_enabled=True,
            gallery_labeling_daily_cap=5,
            gallery_labeling_since=now - timedelta(days=1),
        ))
        f = tmp_path / "commit-fail.jpg"
        f.write_bytes(b"img")
        img = GalleryImage(
            keyword="max verstappen", source_image_url=_unique_url("agy-cf"),
            local_path=str(f), public_url="http://p/cf", width=600, height=600,
            source_engine="bing", downloaded_at=now, label_pending=False,
        )
        db.add(img)
        db.commit()

        lease_client = _FakeLeaseRedis()
        real_commit = db.commit
        commit_calls = 0

        def fail_post_call_commit():
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 2:
                raise RuntimeError("db write failed")
            return real_commit()

        with patch("app.tasks.gallery_labels.SessionLocal", return_value=db), \
             patch.object(muse_labeler, "redis_client", return_value=lease_client), \
             patch("app.tasks.gallery_labels.label_image", return_value={"shot_type": "portrait"}), \
             patch.object(db, "commit", side_effect=fail_post_call_commit):
            with pytest.raises(RuntimeError, match="db write failed"):
                label_gallery_image(img.id)

        assert _mock_budget_redis.get(_get_today_key()) == "0"
        assert lease_client._data == {}
    finally:
        orig_close()
        eng.dispose()
