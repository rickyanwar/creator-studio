"""RAM-aware concurrency gate for local layout subprocesses."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import random
import socket
import threading
import time
import uuid
from typing import Any, Iterator

from app.services import vision_breaker
from app.services.local_layout.types import LayoutBusy

logger = logging.getLogger(__name__)

HOST_FLOOR_MB = 500
CONTAINER_FLOOR_MB = 120
MAX_PARALLEL = 3
SLOT_TTL_S = 300.0
POLL_INTERVAL_S = 2.0
LOCK_TIMEOUT_S = 5.0

SLOTS_KEY = "local_layout:slots"
WAITERS_KEY = "local_layout:waiters"
LOCK_KEY = "local_layout:lock"

PROC_MEMINFO_PATH = Path("/proc/meminfo")
CGROUP_DIR = Path("/sys/fs/cgroup")

_BYTES_PER_MB = 1024 * 1024
_CGROUP_V1_UNLIMITED_MIN = 1 << 50
_LOCAL_LOCK = threading.Lock()


def _setting(name: str, default: int | float) -> int | float:
    raw = os.getenv(f"LOCAL_LAYOUT_{name}")
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw) if isinstance(default, int) else float(raw)
    except ValueError:
        logger.warning("Invalid LOCAL_LAYOUT_%s=%r; using %s", name, raw, default)
        return default


def _redis():
    return vision_breaker._redis()


def host_available_mb(meminfo_path: Path | str | None = None) -> int | None:
    """Return host MemAvailable in MB from /proc/meminfo, or None when missing."""
    path = Path(meminfo_path) if meminfo_path is not None else PROC_MEMINFO_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    return None


def _read_cgroup_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _read_stat_field(path: Path, *keys: str) -> int:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return 0
    wanted = set(keys)
    found: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in wanted and parts[1].isdigit():
            found[parts[0]] = int(parts[1])
    for key in keys:
        if key in found:
            return found[key]
    return 0


def _cgroup_limit_bytes(root: Path) -> tuple[bool, int | None]:
    v2_max = root / "memory.max"
    if v2_max.exists():
        return True, _read_cgroup_int(v2_max)
    v1_limit = root / "memory" / "memory.limit_in_bytes"
    if v1_limit.exists():
        val = _read_cgroup_int(v1_limit)
        return False, (None if val is None or val >= _CGROUP_V1_UNLIMITED_MIN else val)
    return True, None


def container_limit_mb(cgroup_dir: Path | str | None = None) -> int | None:
    """Return container memory limit in MB from cgroup v2 (or v1), or None."""
    root = Path(cgroup_dir) if cgroup_dir is not None else CGROUP_DIR
    _, limit_b = _cgroup_limit_bytes(root)
    return None if limit_b is None else limit_b // _BYTES_PER_MB


def container_available_mb(cgroup_dir: Path | str | None = None) -> int | None:
    """Return available container memory in MB (max - (current - inactive_file)), or None."""
    root = Path(cgroup_dir) if cgroup_dir is not None else CGROUP_DIR
    is_v2, limit_b = _cgroup_limit_bytes(root)
    if limit_b is None:
        return None
    if is_v2:
        current_b = _read_cgroup_int(root / "memory.current")
        inactive_b = _read_stat_field(root / "memory.stat", "inactive_file")
    else:
        v1 = root / "memory"
        current_b = _read_cgroup_int(v1 / "memory.usage_in_bytes")
        inactive_b = _read_stat_field(v1 / "memory.stat", "total_inactive_file", "inactive_file")
    if current_b is None:
        return None
    return (limit_b - (current_b - inactive_b)) // _BYTES_PER_MB


@dataclass(frozen=True)
class _Policy:
    host_floor: float
    container_floor: float
    max_parallel: int
    host_avail: int | None
    container_avail: int | None


class Slot:
    """Active RAM reservation held by one layout job."""

    def __init__(self, *, token: str, need_mb: int, scope: str, redis_client: Any = None, ttl_s: float = SLOT_TTL_S, local_only: bool = False) -> None:
        self.token = token
        self.need_mb = need_mb
        self.scope = scope
        self.remaining_mb = need_mb
        self._redis = redis_client
        self._ttl_s = ttl_s
        self._local_only = local_only
        self._released = False

    def update(self, rss_mb: float | int) -> None:
        """Shrink unallocated reservation as child RSS grows."""
        self.remaining_mb = max(0, round(self.need_mb - float(rss_mb)))
        if self._released or self._local_only or self._redis is None:
            return
        payload = json.dumps({"remaining_mb": self.remaining_mb, "scope": self.scope, "expires_at": time.time() + self._ttl_s})
        try:
            self._redis.hset(SLOTS_KEY, self.token, payload)
        except Exception as exc:
            logger.debug("Failed updating layout slot %s in Redis: %s", self.token, exc)


def _read_active_hash(r: Any, key: str, now: float) -> dict[str, dict[str, Any]]:
    raw = r.hgetall(key) or {}
    active: dict[str, dict[str, Any]] = {}
    expired: list[str] = []
    for raw_tok, raw_payload in raw.items():
        tok = raw_tok.decode("utf-8", errors="replace") if isinstance(raw_tok, bytes) else str(raw_tok)
        payload = raw_payload.decode("utf-8", errors="replace") if isinstance(raw_payload, bytes) else str(raw_payload)
        try:
            entry = json.loads(payload)
            if not isinstance(entry, dict) or float(entry["expires_at"]) <= now:
                expired.append(tok)
            else:
                active[tok] = entry
        except (ValueError, TypeError, KeyError):
            expired.append(tok)
    if expired:
        r.hdel(key, *expired)
    return active


@contextmanager
def _redis_lock(r: Any, name: str, timeout_s: float) -> Iterator[None]:
    lock = r.lock(name, timeout=timeout_s, blocking_timeout=timeout_s)
    lock.__enter__()
    try:
        yield
    finally:
        try:
            lock.__exit__(None, None, None)
        except Exception as exc:
            if exc.__class__.__name__ != "LockNotOwnedError":
                raise
            logger.debug("Redis lock %s expired before release", name)


def _check_admission(need_mb: int, scope: str, active: dict[str, dict[str, Any]], p: _Policy) -> tuple[bool, bool, float, float, str]:
    total_rem = sum(max(0.0, float(e.get("remaining_mb", 0))) for e in active.values())
    scope_rem = sum(max(0.0, float(e.get("remaining_mb", 0))) for e in active.values() if e.get("scope") == scope)
    if p.host_avail is None:
        host_ok = len(active) == 0
        host_reason = "" if host_ok else "host memory unknown: one slot at a time"
    elif len(active) >= p.max_parallel:
        host_ok = False
        host_reason = f"max parallel slots ({p.max_parallel}) reached"
    elif (p.host_avail - total_rem - need_mb) < p.host_floor:
        host_ok = False
        host_reason = f"host avail {p.host_avail} - reserved {int(total_rem)} - need {need_mb} < floor {int(p.host_floor)}"
    else:
        host_ok, host_reason = True, ""

    if p.container_avail is None or (p.container_avail - scope_rem - need_mb) >= p.container_floor:
        c_ok, c_reason = True, ""
    else:
        c_ok = False
        c_reason = f"container avail {p.container_avail} - scope reserved {int(scope_rem)} - need {need_mb} < floor {int(p.container_floor)}"
    return (host_ok and c_ok), host_ok, total_rem, scope_rem, "; ".join(x for x in (host_reason, c_reason) if x)


def _has_blocking_waiter(
    token: str, need_mb: int, scope: str, created_at: float,
    active: dict[str, dict[str, Any]], waiters: dict[str, dict[str, Any]],
    p: _Policy, total_rem: float, scope_rem: float,
) -> bool:
    scope_active = sum(1 for e in active.values() if e.get("scope") == scope)
    my_order = (created_at, token)
    for w_tok, w in waiters.items():
        if w_tok == token:
            continue
        w_need = int(w.get("need_mb", 0))
        if w_need < need_mb or (float(w.get("created_at", 0.0)), w_tok) >= my_order:
            continue
        w_scope, w_host_blocked = w.get("scope", ""), bool(w.get("host_blocked", True))
        if w_scope != scope and not w_host_blocked:
            continue
        if p.host_avail is None:
            return True
        if w_host_blocked:
            can_fit = len(active) > 0 or (p.host_avail - w_need >= p.host_floor)
            fits_both = len(active) + 1 < p.max_parallel and (p.host_avail - total_rem - need_mb - w_need) >= p.host_floor
            if can_fit and not fits_both:
                return True
        if w_scope == scope and p.container_avail is not None:
            can_fit_c = scope_active > 0 or (p.container_avail - w_need >= p.container_floor)
            if can_fit_c and (p.container_avail - scope_rem - need_mb - w_need) < p.container_floor:
                return True
    return False


def _try_acquire_redis(
    r: Any, *, token: str, need: int, scope: str, created_at: float,
    slot_ttl: float, lock_timeout: float, poll_s: float, register_waiter: bool, was_registered: bool,
) -> tuple[Slot | None, str, bool]:
    from redis.exceptions import LockError

    try:
        with _redis_lock(r, LOCK_KEY, lock_timeout):
            now = time.time()
            active = _read_active_hash(r, SLOTS_KEY, now)
            waiters = _read_active_hash(r, WAITERS_KEY, now)
            policy = _Policy(
                host_floor=float(_setting("HOST_FLOOR_MB", HOST_FLOOR_MB)),
                container_floor=float(_setting("CONTAINER_FLOOR_MB", CONTAINER_FLOOR_MB)),
                max_parallel=int(_setting("MAX_PARALLEL", MAX_PARALLEL)),
                host_avail=host_available_mb(),
                container_avail=container_available_mb(),
            )
            admitted, host_ok, total_rem, scope_rem, reason = _check_admission(need, scope, active, policy)
            if admitted and _has_blocking_waiter(token, need, scope, created_at, active, waiters, policy, total_rem, scope_rem):
                admitted, reason = False, "yielding to older waiting job"
            if admitted:
                if was_registered or token in waiters:
                    r.hdel(WAITERS_KEY, token)
                r.hset(SLOTS_KEY, token, json.dumps({"remaining_mb": need, "scope": scope, "expires_at": now + slot_ttl}))
                return Slot(token=token, need_mb=need, scope=scope, redis_client=r, ttl_s=slot_ttl), "", False
            if register_waiter:
                waiter = {"need_mb": need, "scope": scope, "created_at": created_at, "expires_at": now + max(poll_s * 4.0, 15.0), "host_blocked": not host_ok}
                r.hset(WAITERS_KEY, token, json.dumps(waiter))
                return None, reason, True
            return None, reason, was_registered
    except LockError as exc:
        logger.debug("Timed out acquiring layout Redis lock: %s", exc)
        return None, "redis lock contention", was_registered


def _try_acquire_local(*, token: str, need: int, scope: str, wait_slice: float) -> tuple[Slot | None, str]:
    if not _LOCAL_LOCK.acquire(timeout=max(0.0, wait_slice)):
        return None, "local lock busy (Redis down)"
    try:
        host_floor = float(_setting("HOST_FLOOR_MB", HOST_FLOOR_MB))
        container_floor = float(_setting("CONTAINER_FLOOR_MB", CONTAINER_FLOOR_MB))
        host_avail, container_avail = host_available_mb(), container_available_mb()
        if host_avail is not None and (host_avail - need) < host_floor:
            _LOCAL_LOCK.release()
            return None, f"host avail {host_avail} - need {need} < floor {int(host_floor)}"
        if container_avail is not None and (container_avail - need) < container_floor:
            _LOCAL_LOCK.release()
            return None, f"container avail {container_avail} - need {need} < floor {int(container_floor)}"
        return Slot(token=token, need_mb=need, scope=scope, local_only=True), ""
    except BaseException:
        _LOCAL_LOCK.release()
        raise


def _acquire_once(
    *, token: str, need: int, scope: str, created_at: float,
    deadline: float, allow_wait: bool, poll_s: float, redis_client: Any, warned_redis: bool, registered_waiter: bool,
) -> tuple[Slot | None, str, Any, bool, bool]:
    slot_ttl = float(_setting("SLOT_TTL_S", SLOT_TTL_S))
    lock_timeout = float(_setting("LOCK_TIMEOUT_S", LOCK_TIMEOUT_S))
    register_waiter = allow_wait and time.monotonic() < deadline
    try:
        client = redis_client if redis_client is not None else _redis()
        slot, reason, registered = _try_acquire_redis(
            client, token=token, need=need, scope=scope, created_at=created_at,
            slot_ttl=slot_ttl, lock_timeout=lock_timeout, poll_s=poll_s,
            register_waiter=register_waiter, was_registered=registered_waiter,
        )
        return slot, reason, client, warned_redis, registered
    except Exception as exc:
        if not warned_redis:
            logger.warning("Redis unavailable for local_layout ram_gate; using local lock: %s", exc)
        remaining = max(0.0, deadline - time.monotonic()) if allow_wait else 0.0
        slot, reason = _try_acquire_local(token=token, need=need, scope=scope, wait_slice=min(poll_s, remaining))
        return slot, reason, None, True, False


def _acquire_slot(need: int, *, wait_s: float, redis_client: Any, scope: str | None) -> Slot:
    slot_scope = scope if scope is not None else socket.gethostname()
    token = uuid.uuid4().hex
    created_at = time.time()
    allow_wait = wait_s > 0
    deadline = time.monotonic() + max(0.0, float(wait_s))
    warned_redis, registered_waiter, active_client = False, False, None

    try:
        while True:
            poll_s = float(_setting("POLL_INTERVAL_S", POLL_INTERVAL_S))
            slot, reason, active_client, warned_redis, registered_waiter = _acquire_once(
                token=token, need=need, scope=slot_scope, created_at=created_at,
                deadline=deadline, allow_wait=allow_wait, poll_s=poll_s,
                redis_client=redis_client, warned_redis=warned_redis, registered_waiter=registered_waiter,
            )
            if slot is not None:
                return slot
            remaining = deadline - time.monotonic()
            if remaining <= 0 or wait_s <= 0:
                raise LayoutBusy(f"timed out after {wait_s}s waiting for {need} MB layout slot ({reason})")
            if active_client is None and reason == "local lock busy (Redis down)":
                continue
            time.sleep(min(poll_s * random.uniform(0.75, 1.25), remaining))
    finally:
        if registered_waiter and active_client is not None:
            try:
                active_client.hdel(WAITERS_KEY, token)
            except Exception as exc:
                logger.debug("Failed removing layout waiter %s: %s", token, exc)


def _release_slot(slot: Slot) -> None:
    slot._released = True
    if slot._local_only:
        _LOCAL_LOCK.release()
        return
    if slot._redis is not None:
        try:
            slot._redis.hdel(SLOTS_KEY, slot.token)
        except Exception as exc:
            logger.warning("Failed releasing layout slot %s from Redis: %s", slot.token, exc)


@contextmanager
def layout_slot(need_mb: int, *, wait_s: float = 300.0, redis_client: Any = None, scope: str | None = None) -> Iterator[Slot]:
    """Reserve RAM for a local layout job, polling until wait_s or raising LayoutBusy."""
    need = max(0, int(need_mb))
    container_floor = float(_setting("CONTAINER_FLOOR_MB", CONTAINER_FLOOR_MB))
    limit_mb = container_limit_mb()
    if limit_mb is not None and (limit_mb - container_floor) < need:
        raise LayoutBusy(f"layout needs {need} MB, which never fits container limit {limit_mb} MB with {int(container_floor)} MB floor")

    slot = _acquire_slot(need, wait_s=wait_s, redis_client=redis_client, scope=scope)
    try:
        yield slot
    finally:
        _release_slot(slot)
