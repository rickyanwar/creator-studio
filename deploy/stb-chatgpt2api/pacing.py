import asyncio
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import importlib
import json
import math


def retry_after_delay(value):
    try:
        text = value.decode("ascii").strip()
        if text.isdecimal():
            return int(text)
        retry_time = parsedate_to_datetime(text)
        if retry_time.tzinfo is None:
            retry_time = retry_time.replace(tzinfo=timezone.utc)
        return max(0, (retry_time - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


def wrap_protocol_error_response(original, upstream_http_error_cls, openai_error_response_fn):
    """Preserve account-scoped 429s on pinned v3.2.11 pre-response text failures."""
    if getattr(original, "_pilot_upstream_429_shim", False):
        return original

    def _wrapped(exc, status_code, sse):
        if (
            sse != "anthropic"
            and isinstance(exc, upstream_http_error_cls)
            and getattr(exc, "status_code", None) == 429
            and getattr(exc, "credential_scope", None) == "account"
        ):
            retry_after = getattr(exc, "retry_after", None)
            headers = None
            if (
                isinstance(retry_after, (int, float))
                and not isinstance(retry_after, bool)
                and retry_after > 0
            ):
                headers = {"Retry-After": str(math.ceil(retry_after))}
            return openai_error_response_fn(
                "Upstream rate limit exceeded.",
                429,
                headers=headers,
            )
        return original(exc, status_code, sse)

    _wrapped._pilot_upstream_429_shim = True
    return _wrapped


def install_upstream_429_shim(log_service_module=None, helper_module=None):
    """Install the pilot-only v3.2.11 pre-response text 429 shim on services.log_service."""
    if log_service_module is None:
        log_service_module = importlib.import_module("services.log_service")
    if helper_module is None:
        helper_module = importlib.import_module("utils.helper")

    log_service_module._protocol_error_response = wrap_protocol_error_response(
        log_service_module._protocol_error_response,
        helper_module.UpstreamHTTPError,
        log_service_module.openai_error_response,
    )
    return log_service_module._protocol_error_response


class _Waiter:
    __slots__ = ("future", "deadline")

    def __init__(self, future, deadline):
        self.future = future
        self.deadline = deadline


class RequestPacer:
    """Bound concurrency waves, FIFO queue depth, and cooldowns for API POSTs."""

    def __init__(
        self,
        app,
        interval_seconds,
        max_wait_seconds,
        max_concurrency=1,
        max_pending=16,
    ):
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if max_pending < 0:
            raise ValueError("max_pending must be non-negative")
        self.app = app
        self.interval_seconds = float(interval_seconds)
        self.max_wait_seconds = float(max_wait_seconds)
        self.max_concurrency = int(max_concurrency)
        self.max_pending = int(max_pending)
        self.next_allowed = 0.0
        self._active = 0
        self._wave_admitted = 0
        self._wave_closed = False
        self._wave_needs_cooldown = False
        self._waiters = deque()
        self._timer_handle = None
        self._timer_when = None

    async def reject(self, send, delay):
        body = json.dumps({
            "error": {"type": "rate_limit_error", "message": "The pilot gateway is busy."},
        }).encode()
        await send({
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"retry-after", str(max(1, math.ceil(delay))).encode()),
            ],
        })
        await send({"type": "http.response.body", "body": body})

    def _can_admit(self, now):
        if self._active == 0:
            return now >= self.next_allowed
        return (
            not self._wave_closed
            and self._wave_admitted < self.max_concurrency
            and now >= self.next_allowed
        )

    def _mark_admitted(self):
        if self._active == 0:
            self._wave_admitted = 0
            self._wave_closed = False
            self._wave_needs_cooldown = False
        self._active += 1
        self._wave_admitted += 1
        if self._wave_admitted >= self.max_concurrency:
            self._wave_closed = True

    def _sync_timer(self, loop, now):
        need_timer = bool(self._waiters) and self._active == 0 and now < self.next_allowed
        if not need_timer:
            if self._timer_handle is not None:
                self._timer_handle.cancel()
                self._timer_handle = None
                self._timer_when = None
            return
        if self._timer_handle is not None and self._timer_when == self.next_allowed:
            return
        if self._timer_handle is not None:
            self._timer_handle.cancel()
        self._timer_when = self.next_allowed
        self._timer_handle = loop.call_at(self.next_allowed, self._on_timer, loop)

    def _on_timer(self, loop):
        self._timer_handle = None
        self._timer_when = None
        self._dispatch(loop, loop.time())

    def _dispatch(self, loop, now):
        if self._waiters:
            kept = deque()
            while self._waiters:
                waiter = self._waiters.popleft()
                if waiter.future.done():
                    continue
                if now >= waiter.deadline or self.next_allowed > waiter.deadline:
                    waiter.future.set_result(False)
                else:
                    kept.append(waiter)
            self._waiters = kept

        while self._waiters and self._can_admit(now):
            waiter = self._waiters.popleft()
            if waiter.future.done():
                continue
            self._mark_admitted()
            waiter.future.set_result(True)

        self._sync_timer(loop, now)

    def _remove_waiter(self, waiter, loop):
        try:
            self._waiters.remove(waiter)
        except ValueError:
            pass
        self._dispatch(loop, loop.time())

    def _on_upstream_429(self, loop, now, cooldown):
        # Close wave admission immediately so pending/new requests wait out the shared cooldown.
        self._wave_closed = True
        self._wave_needs_cooldown = True
        self.next_allowed = max(self.next_allowed, now + cooldown)
        self._dispatch(loop, now)

    def _finish_request(self, loop, now, status, started):
        if started and status not in (401, 403):
            self._wave_needs_cooldown = True
        self._active -= 1
        if self._active == 0:
            if self._wave_needs_cooldown:
                self.next_allowed = max(self.next_allowed, now + self.interval_seconds)
            self._wave_admitted = 0
            self._wave_closed = False
            self._wave_needs_cooldown = False
        self._dispatch(loop, now)

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or not scope["path"].startswith("/v1/")
        ):
            await self.app(scope, receive, send)
            return

        loop = asyncio.get_running_loop()
        clock = loop.time
        now = clock()
        deadline = now + self.max_wait_seconds

        dispatched = False
        if self._waiters:
            prev_active = self._active
            self._dispatch(loop, now)
            dispatched = self._active > prev_active

        yield_before_app = False
        if not self._waiters and self._can_admit(now):
            self._mark_admitted()
            yield_before_app = dispatched
        else:
            if deadline <= now:
                await self.reject(send, max(self.interval_seconds, self.next_allowed - now))
                return
            if self.next_allowed > deadline:
                await self.reject(send, self.next_allowed - now)
                return
            if len(self._waiters) >= self.max_pending:
                await self.reject(send, max(self.interval_seconds, self.next_allowed - now))
                return

            waiter = _Waiter(loop.create_future(), deadline)
            self._waiters.append(waiter)
            self._dispatch(loop, now)
            try:
                admitted = await asyncio.wait_for(
                    waiter.future,
                    timeout=max(0.0, deadline - now),
                )
            except asyncio.TimeoutError:
                if (
                    waiter.future.done()
                    and not waiter.future.cancelled()
                    and waiter.future.result() is True
                ):
                    self._finish_request(loop, clock(), status=None, started=False)
                else:
                    self._remove_waiter(waiter, loop)
                await self.reject(send, max(self.interval_seconds, self.next_allowed - clock()))
                return
            except BaseException:
                if (
                    waiter.future.done()
                    and not waiter.future.cancelled()
                    and waiter.future.result() is True
                ):
                    self._finish_request(loop, clock(), status=None, started=False)
                else:
                    self._remove_waiter(waiter, loop)
                raise

            if not admitted:
                await self.reject(send, max(0.0, self.next_allowed - clock()))
                return

        started = False
        status = None

        async def observe(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                if status == 429:
                    cooldown = 0
                    for name, value in message.get("headers", ()):
                        if name.lower() == b"retry-after":
                            cooldown = retry_after_delay(value)
                            break
                    self._on_upstream_429(loop, clock(), cooldown)
            await send(message)

        try:
            if yield_before_app:
                await asyncio.sleep(0)
            started = True
            await self.app(scope, receive, observe)
        finally:
            self._finish_request(loop, clock(), status=status, started=started)
