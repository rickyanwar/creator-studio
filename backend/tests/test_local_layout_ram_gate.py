"""Tests for RAM-aware local layout gate (app.services.local_layout.ram_gate)."""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import pytest
import redis.exceptions

from app.services.local_layout import ram_gate
from app.services.local_layout.types import LayoutBusy


class _FakeLock:
    def __init__(self, lock: threading.Lock, blocking_timeout: float | None):
        self._lock = lock
        self._timeout = -1.0 if blocking_timeout is None else max(0.0, float(blocking_timeout))

    def __enter__(self):
        ok = self._lock.acquire(timeout=self._timeout) if self._timeout >= 0 else self._lock.acquire()
        if not ok:
            raise redis.exceptions.LockError("fake lock timeout")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._lock.release()


class FakeRedis:
    def __init__(self):
        self.hashes: dict[str, dict[str, str]] = {}
        self._mutex = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def lock(self, name: str, timeout=None, blocking_timeout=None):
        with self._mutex:
            lk = self._locks.setdefault(name, threading.Lock())
        return _FakeLock(lk, blocking_timeout)

    def hgetall(self, key: str) -> dict[str, str]:
        with self._mutex:
            return dict(self.hashes.get(key, {}))

    def hset(self, key: str, field: str, value: str) -> int:
        with self._mutex:
            bucket = self.hashes.setdefault(key, {})
            is_new = field not in bucket
            bucket[field] = value
            return 1 if is_new else 0

    def hdel(self, key: str, *fields: str) -> int:
        with self._mutex:
            bucket = self.hashes.get(key)
            if not bucket:
                return 0
            return sum(1 for f in fields if bucket.pop(f, None) is not None)


def _write_meminfo(tmp_path: Path, avail_mb: int) -> Path:
    path = tmp_path / "meminfo"
    path.write_text(f"MemTotal:        8131584 kB\nMemAvailable:    {avail_mb * 1024} kB\n", encoding="utf-8")
    return path


def _write_cgroup_v2(tmp_path: Path, *, max_mb: int | str, current_mb: int = 0, inactive_mb: int = 0) -> Path:
    cg = tmp_path / "cgroup"
    cg.mkdir(parents=True, exist_ok=True)
    val = "max" if max_mb == "max" else str(int(max_mb) * 1024 * 1024)
    (cg / "memory.max").write_text(f"{val}\n", encoding="utf-8")
    (cg / "memory.current").write_text(f"{current_mb * 1024 * 1024}\n", encoding="utf-8")
    (cg / "memory.stat").write_text(f"anon 1024\ninactive_file {inactive_mb * 1024 * 1024}\n", encoding="utf-8")
    return cg


def _configure_mem(monkeypatch, tmp_path: Path, *, host_mb: int | None, cgroup_max: int | str | None = None, cgroup_cur: int = 0, cgroup_inact: int = 0):
    if host_mb is None:
        monkeypatch.setattr(ram_gate, "PROC_MEMINFO_PATH", tmp_path / "missing_meminfo")
    else:
        monkeypatch.setattr(ram_gate, "PROC_MEMINFO_PATH", _write_meminfo(tmp_path, host_mb))
    if cgroup_max is None:
        monkeypatch.setattr(ram_gate, "CGROUP_DIR", tmp_path / "missing_cgroup")
    else:
        monkeypatch.setattr(ram_gate, "CGROUP_DIR", _write_cgroup_v2(tmp_path, max_mb=cgroup_max, current_mb=cgroup_cur, inactive_mb=cgroup_inact))


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    monkeypatch.setenv("LOCAL_LAYOUT_POLL_INTERVAL_S", "0.01")


def test_proc_and_cgroup_parsing(tmp_path):
    assert ram_gate.host_available_mb(tmp_path / "missing") is None
    assert ram_gate.host_available_mb(_write_meminfo(tmp_path, 2900)) == 2900

    cg_max = _write_cgroup_v2(tmp_path / "unlimited", max_mb="max", current_mb=500)
    assert ram_gate.container_limit_mb(cg_max) is None
    assert ram_gate.container_available_mb(cg_max) is None

    cg = _write_cgroup_v2(tmp_path / "limited", max_mb=2600, current_mb=700, inactive_mb=100)
    assert ram_gate.container_limit_mb(cg) == 2600
    assert ram_gate.container_available_mb(cg) == 2000

    v1_root = tmp_path / "v1"
    (v1_root / "memory").mkdir(parents=True)
    (v1_root / "memory" / "memory.limit_in_bytes").write_text(str(1200 * 1024 * 1024))
    (v1_root / "memory" / "memory.usage_in_bytes").write_text(str(500 * 1024 * 1024))
    (v1_root / "memory" / "memory.stat").write_text(f"total_inactive_file {100 * 1024 * 1024}\n")
    assert ram_gate.container_limit_mb(v1_root) == 1200
    assert ram_gate.container_available_mb(v1_root) == 800


def test_env_overrides(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=1400)
    r = FakeRedis()
    with pytest.raises(LayoutBusy):
        with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
            pass
    monkeypatch.setenv("LOCAL_LAYOUT_HOST_FLOOR_MB", "300")
    with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
        assert len(r.hashes[ram_gate.SLOTS_KEY]) == 1
    assert r.hashes[ram_gate.SLOTS_KEY] == {}


def test_plenty_of_ram_runs_two_vehicle_jobs_in_parallel(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=2900, cgroup_max=2600, cgroup_cur=535)
    r = FakeRedis()
    barrier = threading.Barrier(2, timeout=2.0)
    errors = []

    def worker(scope):
        try:
            with ram_gate.layout_slot(1000, wait_s=1.0, redis_client=r, scope=scope):
                barrier.wait()
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("worker-ai",))
    t2 = threading.Thread(target=worker, args=("worker-visual",))
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert errors == []
    assert r.hashes[ram_gate.SLOTS_KEY] == {}


def test_tight_ram_second_waits_and_starts_after_release(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=2000)
    r = FakeRedis()
    events = []
    holding = threading.Event()

    def first():
        with ram_gate.layout_slot(1000, wait_s=0.5, redis_client=r):
            events.append("first_in")
            holding.set()
            time.sleep(0.08)
            events.append("first_out")

    def second():
        holding.wait(timeout=2.0)
        with pytest.raises(LayoutBusy):
            with ram_gate.layout_slot(1000, wait_s=0.02, redis_client=r):
                pass
        with ram_gate.layout_slot(1000, wait_s=1.0, redis_client=r):
            events.append("second_in")

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    t2.start()
    t1.join(timeout=3.0)
    t2.join(timeout=3.0)
    assert events == ["first_in", "first_out", "second_in"]


def test_container_limit_blocks_while_host_has_space(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=4000, cgroup_max=2600, cgroup_cur=1550, cgroup_inact=0)
    r = FakeRedis()
    # container avail = 1050; 1050 - 1000 = 50 < 120 -> blocked
    with pytest.raises(LayoutBusy):
        with ram_gate.layout_slot(1000, wait_s=0, redis_client=r, scope="worker-ai"):
            pass

    # Other scope holds 1000 MB on host; worker-ai container still has 1150 MB -> fits if host allows
    _configure_mem(monkeypatch, tmp_path, host_mb=4000, cgroup_max=2600, cgroup_cur=1450, cgroup_inact=0)
    with ram_gate.layout_slot(1000, wait_s=0, redis_client=r, scope="worker-visual"):
        with ram_gate.layout_slot(1000, wait_s=0, redis_client=r, scope="worker-ai"):
            assert len(r.hashes[ram_gate.SLOTS_KEY]) == 2


def test_remaining_shrinks_after_update(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=2900)
    r = FakeRedis()
    with ram_gate.layout_slot(1000, wait_s=0, redis_client=r) as slot:
        _configure_mem(monkeypatch, tmp_path, host_mb=2300)
        # Before update: 2300 - 1000 - 1000 = 300 < 500 -> blocked
        with pytest.raises(LayoutBusy):
            with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
                pass
        slot.update(600)
        entry = json.loads(next(iter(r.hashes[ram_gate.SLOTS_KEY].values())))
        assert entry["remaining_mb"] == 400
        # After update: 2300 - 400 - 1000 = 900 >= 500 -> admitted
        with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
            assert len(r.hashes[ram_gate.SLOTS_KEY]) == 2
        slot.update(1500)
        assert slot.remaining_mb == 0


def test_expired_slot_dropped(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=2000)
    r = FakeRedis()
    r.hset(ram_gate.SLOTS_KEY, "stale", json.dumps({"remaining_mb": 5000, "scope": "old", "expires_at": time.time() - 5}))
    with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
        assert "stale" not in r.hashes[ram_gate.SLOTS_KEY]
        assert len(r.hashes[ram_gate.SLOTS_KEY]) == 1


def test_host_unknown_allows_one_slot_at_a_time(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=None)
    r = FakeRedis()
    with ram_gate.layout_slot(300, wait_s=0, redis_client=r):
        with pytest.raises(LayoutBusy):
            with ram_gate.layout_slot(300, wait_s=0, redis_client=r):
                pass


def test_redis_down_uses_local_lock_logs_warning_and_checks_memory(monkeypatch, tmp_path, caplog):
    _configure_mem(monkeypatch, tmp_path, host_mb=2000)
    monkeypatch.setattr(ram_gate, "_redis", lambda: (_ for _ in ()).throw(RuntimeError("redis offline")))

    with caplog.at_level(logging.WARNING):
        with ram_gate.layout_slot(1000, wait_s=0):
            with pytest.raises(LayoutBusy):
                with ram_gate.layout_slot(1000, wait_s=0.03):
                    pass
    assert any("Redis unavailable" in rec.message for rec in caplog.records)

    _configure_mem(monkeypatch, tmp_path, host_mb=1400)
    with pytest.raises(LayoutBusy):
        with ram_gate.layout_slot(1000, wait_s=0):
            pass


def test_never_fits_raises_immediately(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=4000, cgroup_max=1050, cgroup_cur=0)
    r = FakeRedis()
    t0 = time.monotonic()
    with pytest.raises(LayoutBusy, match="never fits"):
        with ram_gate.layout_slot(1000, wait_s=60, redis_client=r):
            pass
    assert time.monotonic() - t0 < 0.2


def test_host_floor_default_is_500() -> None:
    assert ram_gate.HOST_FLOOR_MB == 500


def test_big_job_not_starved_by_small_jobs(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=1600)
    r = FakeRedis()
    order = []
    small1_in = threading.Event()
    big_waiting = threading.Event()

    def small1():
        with ram_gate.layout_slot(300, wait_s=1.0, redis_client=r):
            order.append("small1")
            small1_in.set()
            big_waiting.wait(timeout=2.0)
            time.sleep(0.05)

    def big():
        small1_in.wait(timeout=2.0)
        with ram_gate.layout_slot(1000, wait_s=2.0, redis_client=r):
            order.append("big")

    def small2():
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not r.hgetall(ram_gate.WAITERS_KEY):
            time.sleep(0.005)
        big_waiting.set()
        with ram_gate.layout_slot(300, wait_s=2.0, redis_client=r):
            order.append("small2")

    threads = [threading.Thread(target=fn) for fn in (small1, big, small2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=4.0)
    assert order == ["small1", "big", "small2"]


def test_two_threads_race_for_last_slot_50_times(monkeypatch, tmp_path):
    _configure_mem(monkeypatch, tmp_path, host_mb=2000)
    r = FakeRedis()
    for _ in range(50):
        barrier = threading.Barrier(2, timeout=2.0)
        hold = threading.Event()
        results = []
        lock = threading.Lock()

        def contender():
            barrier.wait()
            try:
                with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
                    with lock:
                        results.append("won")
                    time.sleep(0.005)
            except LayoutBusy:
                with lock:
                    results.append("busy")

        t1 = threading.Thread(target=contender)
        t2 = threading.Thread(target=contender)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        hold.set()
        assert sorted(results) == ["busy", "won"]
        assert r.hashes.get(ram_gate.SLOTS_KEY, {}) == {}


@pytest.mark.parametrize(
    ("host_mb", "running_jobs", "expected_admit"),
    [
        (2900, 0, True),
        (2900, 1, True),
        (2900, 2, False),
        (2500, 1, True),
        (2400, 0, True),
        (2400, 1, False),
        (2400, 2, False),
        (1900, 0, True),
        (1900, 1, False),
        (1900, 2, False),
        (1500, 0, True),
        (1400, 0, False),
        (1400, 1, False),
        (1400, 2, False),
    ],
)
def test_vehicle_admission_matrix(monkeypatch, tmp_path, host_mb, running_jobs, expected_admit):
    _configure_mem(monkeypatch, tmp_path, host_mb=host_mb)
    r = FakeRedis()
    for idx in range(running_jobs):
        r.hset(ram_gate.SLOTS_KEY, f"job-{idx}", json.dumps({"remaining_mb": 1000, "scope": "worker-ai", "expires_at": time.time() + 60}))
    if expected_admit:
        with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
            pass
    else:
        with pytest.raises(LayoutBusy):
            with ram_gate.layout_slot(1000, wait_s=0, redis_client=r):
                pass
