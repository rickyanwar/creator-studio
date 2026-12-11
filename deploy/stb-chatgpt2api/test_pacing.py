import asyncio
import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
if PACKAGE_DIR not in sys.path:
    sys.path.insert(0, PACKAGE_DIR)

import pacing  # noqa: E402
from pacing import RequestPacer, retry_after_delay  # noqa: E402


def make_scope(method="POST", path="/v1/chat/completions", scope_type="http"):
    return {
        "type": scope_type,
        "method": method,
        "path": path,
        "headers": [],
    }


async def call_asgi(app, scope=None, chunks=None):
    scope = scope or make_scope()
    incoming = list(chunks or [{"type": "http.request", "body": b"{}", "more_body": False}])
    sent = []

    async def receive():
        if incoming:
            return incoming.pop(0)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    return sent


def parse_response(messages):
    start = next(m for m in messages if m["type"] == "http.response.start")
    headers = {k.lower(): v for k, v in start.get("headers", ())}
    body = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    return start["status"], headers, body


class TestRetryAfterDelay(unittest.TestCase):
    def test_integer_and_http_date_parsing(self):
        self.assertEqual(retry_after_delay(b"15"), 15)
        self.assertEqual(retry_after_delay(b" 0 "), 0)
        self.assertEqual(retry_after_delay(b"invalid"), 0)

        future_dt = datetime.now(timezone.utc) + timedelta(seconds=10)
        http_date = format_datetime(future_dt, usegmt=True).encode("ascii")
        delay = retry_after_delay(http_date)
        self.assertGreater(delay, 7.0)
        self.assertLessEqual(delay, 11.0)

        past_dt = datetime.now(timezone.utc) - timedelta(seconds=10)
        past_date = format_datetime(past_dt, usegmt=True).encode("ascii")
        self.assertEqual(retry_after_delay(past_date), 0)


class TestRequestPacer(unittest.IsolatedAsyncioTestCase):
    async def test_default_one_slot_serializes_requests_and_enforces_gap(self):
        active = 0
        max_active = 0
        events = []

        async def upstream(scope, receive, send):
            nonlocal active, max_active
            loop_time = asyncio.get_running_loop().time
            active += 1
            max_active = max(max_active, active)
            start_t = loop_time()
            await asyncio.sleep(0.03)
            end_t = loop_time()
            events.append((start_t, end_t))
            active -= 1
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        pacer = RequestPacer(upstream, 0.12, 1.0)
        r1, r2 = await asyncio.wait_for(
            asyncio.gather(call_asgi(pacer), call_asgi(pacer)),
            timeout=2.0,
        )
        self.assertEqual(parse_response(r1)[0], 200)
        self.assertEqual(parse_response(r2)[0], 200)
        self.assertEqual(max_active, 1)
        self.assertGreaterEqual(events[1][0] - events[0][1], 0.10)

    async def test_four_parallel_calls_in_same_wave(self):
        active = 0
        max_active = 0
        all_entered = asyncio.Event()
        release = asyncio.Event()

        async def upstream(scope, receive, send):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            if active == 4:
                all_entered.set()
            await asyncio.wait_for(release.wait(), timeout=2.0)
            active -= 1
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"wave1"})

        pacer = RequestPacer(upstream, 0.12, 1.0, max_concurrency=4, max_pending=16)
        tasks = [asyncio.create_task(call_asgi(pacer)) for _ in range(4)]
        await asyncio.wait_for(all_entered.wait(), timeout=1.0)
        self.assertEqual(max_active, 4)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)
        for res in results:
            status, _, body = parse_response(res)
            self.assertEqual(status, 200)
            self.assertEqual(body, b"wave1")

    async def test_fifth_waits_for_full_wave_drain_and_gap_no_refill(self):
        wave1_entered = 0
        all_four_in = asyncio.Event()
        r1_done = asyncio.Event()
        hold_others = asyncio.Event()
        drain_time = None
        fifth_start = None

        async def upstream(scope, receive, send):
            nonlocal wave1_entered, drain_time, fifth_start
            loop_time = asyncio.get_running_loop().time
            req = await receive()
            idx = int(req["body"].decode())
            if idx <= 4:
                wave1_entered += 1
                if wave1_entered == 4:
                    all_four_in.set()
                await asyncio.wait_for(all_four_in.wait(), timeout=1.0)
                if idx == 1:
                    await send({"type": "http.response.start", "status": 200, "headers": []})
                    await send({"type": "http.response.body", "body": b"1"})
                    r1_done.set()
                    return
                await asyncio.wait_for(hold_others.wait(), timeout=2.0)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": req["body"]})
                if idx == 4:
                    drain_time = max(drain_time or 0.0, loop_time())
                else:
                    drain_time = max(drain_time or 0.0, loop_time())
            else:
                fifth_start = loop_time()
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"5"})

        pacer = RequestPacer(upstream, 0.15, 2.0, max_concurrency=4, max_pending=16)
        t1_to_4 = [
            asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": str(i).encode(), "more_body": False}])
            )
            for i in range(1, 5)
        ]
        await asyncio.wait_for(all_four_in.wait(), timeout=1.0)
        await asyncio.wait_for(r1_done.wait(), timeout=1.0)

        # R1 finished, leaving only 3 in-flight, but wave 1 was full (4 admitted) and must NOT refill.
        t5 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"5", "more_body": False}])
        )
        await asyncio.sleep(0.05)
        self.assertIsNone(fifth_start)

        hold_others.set()
        await asyncio.wait_for(asyncio.gather(*t1_to_4), timeout=2.0)
        res5 = await asyncio.wait_for(t5, timeout=2.0)
        self.assertEqual(parse_response(res5)[0], 200)
        self.assertIsNotNone(drain_time)
        self.assertIsNotNone(fifth_start)
        self.assertGreaterEqual(fifth_start - drain_time, 0.13)

    async def test_streaming_keeps_wave_open_until_stream_terminates(self):
        stream_started = asyncio.Event()
        finish_stream = asyncio.Event()
        stream_ended_at = None
        second_started_at = None

        async def upstream(scope, receive, send):
            nonlocal stream_ended_at, second_started_at
            loop_time = asyncio.get_running_loop().time
            req = await receive()
            if req["body"] == b"stream":
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"part1-", "more_body": True})
                stream_started.set()
                await asyncio.wait_for(finish_stream.wait(), timeout=2.0)
                await send({"type": "http.response.body", "body": b"part2", "more_body": False})
                stream_ended_at = loop_time()
            else:
                second_started_at = loop_time()
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"next"})

        pacer = RequestPacer(upstream, 0.12, 2.0, max_concurrency=1, max_pending=4)
        t1 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"stream", "more_body": False}])
        )
        await asyncio.wait_for(stream_started.wait(), timeout=1.0)
        t2 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"next", "more_body": False}])
        )
        await asyncio.sleep(0.05)
        self.assertIsNone(second_started_at)

        finish_stream.set()
        res1, res2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=2.0)
        self.assertEqual(parse_response(res1)[2], b"part1-part2")
        self.assertEqual(parse_response(res2)[2], b"next")
        self.assertGreaterEqual(second_started_at - stream_ended_at, 0.10)

    async def test_overflow_returns_local_429_and_immediate_does_not_spend_pending(self):
        two_active = asyncio.Event()
        release = asyncio.Event()
        count = 0

        async def upstream(scope, receive, send):
            nonlocal count
            count += 1
            if count == 2:
                two_active.set()
            await asyncio.wait_for(release.wait(), timeout=2.0)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        pacer = RequestPacer(upstream, 0.05, 2.0, max_concurrency=2, max_pending=2)
        active_tasks = [asyncio.create_task(call_asgi(pacer)) for _ in range(2)]
        await asyncio.wait_for(two_active.wait(), timeout=1.0)

        # Two queued tasks fill max_pending=2; active tasks must not have consumed pending capacity.
        queued_tasks = [asyncio.create_task(call_asgi(pacer)) for _ in range(2)]
        await asyncio.sleep(0.02)

        overflow_res = await asyncio.wait_for(call_asgi(pacer), timeout=1.0)
        status, headers, body = parse_response(overflow_res)
        self.assertEqual(status, 429)
        self.assertEqual(headers[b"content-type"], b"application/json")
        self.assertGreaterEqual(int(headers[b"retry-after"]), 1)
        self.assertEqual(
            json.loads(body.decode()),
            {"error": {"type": "rate_limit_error", "message": "The pilot gateway is busy."}},
        )

        release.set()
        results = await asyncio.wait_for(asyncio.gather(*(active_tasks + queued_tasks)), timeout=2.0)
        for res in results:
            self.assertEqual(parse_response(res)[0], 200)

        # Also verify max_pending=0 admits immediately when idle and rejects when full.
        gate = asyncio.Event()

        async def gated(scope, receive, send):
            await asyncio.wait_for(gate.wait(), timeout=2.0)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        zero_pending = RequestPacer(gated, 0.05, 1.0, max_concurrency=1, max_pending=0)
        t_first = asyncio.create_task(call_asgi(zero_pending))
        await asyncio.sleep(0.02)
        t_second = await asyncio.wait_for(call_asgi(zero_pending), timeout=1.0)
        self.assertEqual(parse_response(t_second)[0], 429)
        gate.set()
        self.assertEqual(parse_response(await asyncio.wait_for(t_first, timeout=1.0))[0], 200)

    async def test_fifo_ordering_for_waiting_requests(self):
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        order = []

        async def upstream(scope, receive, send):
            req = await receive()
            tag = req["body"].decode()
            order.append(tag)
            if tag == "0":
                first_entered.set()
                await asyncio.wait_for(release_first.wait(), timeout=2.0)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": req["body"]})

        pacer = RequestPacer(upstream, 0.02, 2.0, max_concurrency=1, max_pending=16)
        t0 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"0", "more_body": False}])
        )
        await asyncio.wait_for(first_entered.wait(), timeout=1.0)

        waiters = []
        for i in range(1, 5):
            waiters.append(
                asyncio.create_task(
                    call_asgi(pacer, chunks=[{"type": "http.request", "body": str(i).encode(), "more_body": False}])
                )
            )
            await asyncio.sleep(0.01)

        release_first.set()
        await asyncio.wait_for(asyncio.gather(t0, *waiters), timeout=2.0)
        self.assertEqual(order, ["0", "1", "2", "3", "4"])

    async def test_queue_wait_timeout_and_impossible_cooldown_reject_without_waiting(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def upstream(scope, receive, send):
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=2.0)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        pacer = RequestPacer(upstream, 0.05, 0.12, max_concurrency=1, max_pending=4)
        t1 = asyncio.create_task(call_asgi(pacer))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        res2 = await asyncio.wait_for(call_asgi(pacer), timeout=1.0)
        self.assertEqual(parse_response(res2)[0], 429)

        release.set()
        self.assertEqual(parse_response(await asyncio.wait_for(t1, timeout=1.0))[0], 200)
        await asyncio.sleep(0.07)
        res3 = await asyncio.wait_for(call_asgi(pacer), timeout=1.0)
        self.assertEqual(parse_response(res3)[0], 200)

        # Observed cooldown impossible while waiting: waiter rejects immediately upon wave drain,
        # without waiting out either its full deadline or the cooldown.
        w1_entered = asyncio.Event()
        w1_release = asyncio.Event()

        async def drain_upstream(scope, receive, send):
            w1_entered.set()
            await asyncio.wait_for(w1_release.wait(), timeout=2.0)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        pacer2 = RequestPacer(drain_upstream, 0.6, 0.25, max_concurrency=1, max_pending=4)
        loop_time = asyncio.get_running_loop().time
        w1 = asyncio.create_task(call_asgi(pacer2))
        await asyncio.wait_for(w1_entered.wait(), timeout=1.0)
        t_start = loop_time()
        w2 = asyncio.create_task(call_asgi(pacer2))
        await asyncio.sleep(0.02)
        w1_release.set()
        res_w2 = await asyncio.wait_for(w2, timeout=0.15)
        elapsed = loop_time() - t_start
        self.assertEqual(parse_response(res_w2)[0], 429)
        self.assertLess(elapsed, 0.15)
        await asyncio.wait_for(w1, timeout=1.0)

        # Observed cooldown impossible on arrival: rejects immediately.
        t_arrive = loop_time()
        res_w3 = await asyncio.wait_for(call_asgi(pacer2), timeout=0.15)
        self.assertEqual(parse_response(res_w3)[0], 429)
        self.assertLess(loop_time() - t_arrive, 0.1)

    async def test_upstream_429_closes_wave_immediately_and_honors_integer_retry_after(self):
        r1_429_sent = asyncio.Event()
        r2_entered = asyncio.Event()
        r2_release = asyncio.Event()
        t_429 = None
        r3_started_at = None

        async def upstream(scope, receive, send):
            nonlocal t_429, r3_started_at
            loop_time = asyncio.get_running_loop().time
            req = await receive()
            tag = req["body"].decode()
            if tag == "1":
                await asyncio.wait_for(r2_entered.wait(), timeout=1.0)
                t_429 = loop_time()
                await send({
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [(b"retry-after", b"1")],
                })
                await send({"type": "http.response.body", "body": b"limited"})
                r1_429_sent.set()
            elif tag == "2":
                r2_entered.set()
                await asyncio.wait_for(r2_release.wait(), timeout=2.0)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"r2-ok"})
            else:
                r3_started_at = loop_time()
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"r3-ok"})

        pacer = RequestPacer(upstream, 0.1, 2.0, max_concurrency=4, max_pending=16)
        t1 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"1", "more_body": False}])
        )
        t2 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"2", "more_body": False}])
        )
        await asyncio.wait_for(r1_429_sent.wait(), timeout=1.0)
        await asyncio.wait_for(r2_entered.wait(), timeout=1.0)

        # Wave 1 only admitted 2 of 4 slots, yet 429 closed admission immediately.
        t3 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"3", "more_body": False}])
        )
        await asyncio.sleep(0.05)
        self.assertIsNone(r3_started_at)

        # R2 finishes cleanly after 0.2s while Retry-After (1s from t_429) continues to hold R3.
        await asyncio.sleep(0.15)
        r2_release.set()
        res1, res2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=1.0)
        self.assertEqual(parse_response(res1)[0], 429)
        self.assertEqual(parse_response(res2)[0], 200)
        self.assertEqual(parse_response(res2)[2], b"r2-ok")

        res3 = await asyncio.wait_for(t3, timeout=2.0)
        self.assertEqual(parse_response(res3)[0], 200)
        self.assertIsNotNone(r3_started_at)
        self.assertGreaterEqual(r3_started_at - t_429, 0.95)
        self.assertLess(r3_started_at - t_429, 1.25)

    async def test_upstream_429_http_date_rejects_impossible_waiter_early(self):
        r1_429_sent = asyncio.Event()
        r2_release = asyncio.Event()
        r2_entered = asyncio.Event()
        future_http_date = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=5),
            usegmt=True,
        ).encode("ascii")

        async def upstream(scope, receive, send):
            req = await receive()
            if req["body"] == b"1":
                await asyncio.wait_for(r2_entered.wait(), timeout=1.0)
                await send({
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [(b"retry-after", future_http_date)],
                })
                await send({"type": "http.response.body", "body": b"limited"})
                r1_429_sent.set()
            else:
                r2_entered.set()
                await asyncio.wait_for(r2_release.wait(), timeout=2.0)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"r2-ok"})

        pacer = RequestPacer(upstream, 0.1, 0.5, max_concurrency=4, max_pending=16)
        t1 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"1", "more_body": False}])
        )
        t2 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"2", "more_body": False}])
        )
        await asyncio.wait_for(r1_429_sent.wait(), timeout=1.0)
        await asyncio.wait_for(r2_entered.wait(), timeout=1.0)

        loop_time = asyncio.get_running_loop().time
        start_t = loop_time()
        res3 = await asyncio.wait_for(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"3", "more_body": False}]),
            timeout=0.2,
        )
        self.assertEqual(parse_response(res3)[0], 429)
        self.assertLess(loop_time() - start_t, 0.15)

        r2_release.set()
        res1, res2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=1.0)
        self.assertEqual(parse_response(res1)[0], 429)
        self.assertEqual(parse_response(res2)[0], 200)

    async def test_401_403_only_wave_has_no_cooldown_mixed_wave_has_cooldown(self):
        wave1_in = 0
        wave1_ready = asyncio.Event()
        w2_200_done = asyncio.Event()
        w2_both_in = 0
        w2_ready = asyncio.Event()

        async def upstream(scope, receive, send):
            nonlocal wave1_in, w2_both_in
            req = await receive()
            tag, code_s = req["body"].decode().split(":")
            code = int(code_s)
            if tag == "w1":
                wave1_in += 1
                if wave1_in == 2:
                    wave1_ready.set()
                await asyncio.wait_for(wave1_ready.wait(), timeout=1.0)
            elif tag == "w2":
                w2_both_in += 1
                if w2_both_in == 2:
                    w2_ready.set()
                await asyncio.wait_for(w2_ready.wait(), timeout=1.0)
                if code == 401:
                    # Ensure 200 finishes BEFORE 401 in the same wave.
                    await asyncio.wait_for(w2_200_done.wait(), timeout=1.0)
            await send({"type": "http.response.start", "status": code, "headers": []})
            await send({"type": "http.response.body", "body": b"resp"})
            if tag == "w2" and code == 200:
                w2_200_done.set()

        pacer = RequestPacer(upstream, 0.25, 1.0, max_concurrency=2, max_pending=8)
        loop_time = asyncio.get_running_loop().time

        # Wave 1: 401 and 403 exclusively -> no cooldown.
        r1, r2 = await asyncio.wait_for(
            asyncio.gather(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"w1:401", "more_body": False}]),
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"w1:403", "more_body": False}]),
            ),
            timeout=1.0,
        )
        self.assertEqual(parse_response(r1)[0], 401)
        self.assertEqual(parse_response(r2)[0], 403)

        t_before_w2 = loop_time()
        r3, r4 = await asyncio.wait_for(
            asyncio.gather(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"w2:200", "more_body": False}]),
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"w2:401", "more_body": False}]),
            ),
            timeout=1.0,
        )
        self.assertLess(loop_time() - t_before_w2, 0.1)
        self.assertEqual(parse_response(r3)[0], 200)
        self.assertEqual(parse_response(r4)[0], 401)

        # Wave 2 had a 200 finish before 401 -> Wave 3 must still wait interval_seconds (0.25s).
        t_after_w2 = loop_time()
        r5 = await asyncio.wait_for(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"w3:200", "more_body": False}]),
            timeout=1.0,
        )
        self.assertEqual(parse_response(r5)[0], 200)
        self.assertGreaterEqual(loop_time() - t_after_w2, 0.22)

    async def test_cancellations_and_errors_release_pending_and_active_capacity(self):
        r1_started = asyncio.Event()
        r1_release = asyncio.Event()
        r2_stream_started = asyncio.Event()
        r2_hang = asyncio.Event()

        async def upstream(scope, receive, send):
            req = await receive()
            tag = req["body"].decode()
            if tag == "r1":
                r1_started.set()
                await asyncio.wait_for(r1_release.wait(), timeout=2.0)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"r1"})
            elif tag == "r2":
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"chunk", "more_body": True})
                r2_stream_started.set()
                await r2_hang.wait()
            elif tag == "boom":
                raise RuntimeError("upstream failed")
            else:
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": req["body"]})

        pacer = RequestPacer(upstream, 0.05, 2.0, max_concurrency=2, max_pending=1)
        t1 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r1", "more_body": False}])
        )
        t2 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r2", "more_body": False}])
        )
        await asyncio.wait_for(r1_started.wait(), timeout=1.0)
        await asyncio.wait_for(r2_stream_started.wait(), timeout=1.0)

        # Fill the single pending slot with t3, then cancel t3.
        t3 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r3", "more_body": False}])
        )
        await asyncio.sleep(0.02)
        t3.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t3

        # Pending capacity must now be available for t4.
        t4 = asyncio.create_task(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r4", "more_body": False}])
        )
        await asyncio.sleep(0.02)

        # Cancel active streaming t2 and finish t1 -> wave must drain and admit t4.
        t2.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t2
        r1_release.set()

        res1, res4 = await asyncio.wait_for(asyncio.gather(t1, t4), timeout=2.0)
        self.assertEqual(parse_response(res1)[0], 200)
        self.assertEqual(parse_response(res4)[2], b"r4")

        # Verify upstream exception releases active capacity too.
        await asyncio.sleep(0.06)
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"boom", "more_body": False}]),
                timeout=1.0,
            )
        await asyncio.sleep(0.06)
        res_after = await asyncio.wait_for(
            call_asgi(pacer, chunks=[{"type": "http.request", "body": b"after", "more_body": False}]),
            timeout=1.0,
        )
        self.assertEqual(parse_response(res_after)[2], b"after")

    async def test_passthrough_and_unbuffered_streaming(self):
        seen = []

        async def upstream(scope, receive, send):
            seen.append((scope["type"], scope.get("method"), scope.get("path")))
            if scope["type"] != "http":
                return
            chunk1 = await receive()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"a:" + chunk1.get("body", b""), "more_body": True})
            chunk2 = await receive()
            await send({"type": "http.response.body", "body": b"|b:" + chunk2.get("body", b""), "more_body": False})

        pacer = RequestPacer(upstream, 5.0, 0.1, max_concurrency=1, max_pending=0)

        # Put pacer into a 5s cooldown via an upstream 429 on POST /v1/chat/completions.
        async def rate_limited(scope, receive, send):
            await send({"type": "http.response.start", "status": 429, "headers": [(b"retry-after", b"5")]})
            await send({"type": "http.response.body", "body": b"limit"})

        pacer.app = rate_limited
        res_429 = await asyncio.wait_for(call_asgi(pacer), timeout=1.0)
        self.assertEqual(parse_response(res_429)[0], 429)

        # Switch app to streaming verifier and verify passthrough routes ignore the active cooldown.
        pacer.app = upstream
        for method, path, s_type in [
            ("GET", "/v1/models", "http"),
            ("OPTIONS", "/v1/chat/completions", "http"),
            ("POST", "/health", "http"),
            ("POST", "/v1", "http"),
            ("GET", "/ws", "websocket"),
        ]:
            res = await asyncio.wait_for(
                call_asgi(
                    pacer,
                    scope=make_scope(method=method, path=path, scope_type=s_type),
                    chunks=[
                        {"type": "http.request", "body": b"x", "more_body": True},
                        {"type": "http.request", "body": b"y", "more_body": False},
                    ],
                ),
                timeout=0.5,
            )
            if s_type == "http":
                self.assertEqual(parse_response(res)[2], b"a:x|b:y")

        self.assertEqual(
            seen,
            [
                ("http", "GET", "/v1/models"),
                ("http", "OPTIONS", "/v1/chat/completions"),
                ("http", "POST", "/health"),
                ("http", "POST", "/v1"),
                ("websocket", "GET", "/ws"),
            ],
        )

        # Also verify unbuffered request/response streaming on a paced POST /v1/ route.
        pacer_stream = RequestPacer(upstream, 0.05, 1.0, max_concurrency=1, max_pending=1)
        sent_messages = []
        in_queue = asyncio.Queue()
        await in_queue.put({"type": "http.request", "body": b"first", "more_body": True})

        async def receive():
            return await asyncio.wait_for(in_queue.get(), timeout=1.0)

        first_chunk_arrived = asyncio.Event()

        async def send(msg):
            sent_messages.append(msg)
            if msg["type"] == "http.response.body" and msg.get("more_body"):
                first_chunk_arrived.set()

        task = asyncio.create_task(pacer_stream(make_scope(), receive, send))
        await asyncio.wait_for(first_chunk_arrived.wait(), timeout=1.0)
        # First response chunk arrived BEFORE second request chunk was even produced!
        self.assertEqual(sent_messages[-1]["body"], b"a:first")
        await in_queue.put({"type": "http.request", "body": b"second", "more_body": False})
        await asyncio.wait_for(task, timeout=1.0)
        self.assertEqual(parse_response(sent_messages)[2], b"a:first|b:second")

    def _install_controlled_clock(self, loop):
        orig_time = loop.time
        orig_call_at = loop.call_at
        orig_slow_duration = loop.slow_callback_duration
        state = {"offset": 0.0, "timers": []}

        class _HeldTimer:
            def __init__(self, when, callback, args):
                self.when = when
                self.callback = callback
                self.args = args
                self.cancelled = False

            def cancel(self):
                self.cancelled = True

            def fire(self):
                if not self.cancelled:
                    self.callback(*self.args)

        def fake_time():
            return orig_time() + state["offset"]

        def fake_call_at(when, callback, *args, context=None):
            if getattr(callback, "__name__", None) == "_on_timer":
                handle = _HeldTimer(when, callback, args)
                state["timers"].append(handle)
                return handle
            return orig_call_at(when, callback, *args, context=context)

        class _ClockContext:
            def __init__(self):
                self._time_patch = patch.object(loop, "time", side_effect=fake_time)
                self._call_at_patch = patch.object(loop, "call_at", side_effect=fake_call_at)

            def __enter__(self):
                loop.slow_callback_duration = 100.0
                self._time_patch.__enter__()
                self._call_at_patch.__enter__()
                return state

            def __exit__(self, exc_type, exc, tb):
                self._call_at_patch.__exit__(exc_type, exc, tb)
                self._time_patch.__exit__(exc_type, exc, tb)
                loop.slow_callback_duration = orig_slow_duration

        return state, _ClockContext()

    async def test_new_arrival_when_due_timer_not_yet_run_dispatches_fifo_and_frees_pending(self):
        loop = asyncio.get_running_loop()
        state, clock_ctx = self._install_controlled_clock(loop)

        with clock_ctx:
            # Part A: max_concurrency=1, max_pending=1
            order = []
            r2_entered = asyncio.Event()
            r2_release = asyncio.Event()

            async def upstream_serial(scope, receive, send):
                req = await receive()
                tag = req["body"].decode()
                order.append(tag)
                if tag == "r2":
                    r2_entered.set()
                    await asyncio.wait_for(r2_release.wait(), timeout=2.0)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": req["body"]})

            pacer = RequestPacer(upstream_serial, 5.0, 20.0, max_concurrency=1, max_pending=1)
            res1 = await asyncio.wait_for(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r1", "more_body": False}]),
                timeout=1.0,
            )
            self.assertEqual(parse_response(res1)[0], 200)

            t2 = asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r2", "more_body": False}])
            )
            await asyncio.sleep(0)
            self.assertEqual(len(pacer._waiters), 1)
            self.assertEqual(len(state["timers"]), 1)
            due_timer = state["timers"][-1]

            # Before next_allowed, bounded pending capacity still rejects overflow.
            state["offset"] = 1.0
            overflow = await asyncio.wait_for(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"overflow", "more_body": False}]),
                timeout=1.0,
            )
            self.assertEqual(parse_response(overflow)[0], 429)
            self.assertFalse(due_timer.cancelled)

            # Cross next_allowed without firing due_timer, then send r3.
            state["offset"] = 5.1
            t3 = asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r3", "more_body": False}])
            )
            await asyncio.wait_for(r2_entered.wait(), timeout=1.0)
            self.assertEqual(order, ["r1", "r2"])
            self.assertEqual(pacer._active, 1)
            self.assertEqual(len(pacer._waiters), 1)

            r2_release.set()
            res2 = await asyncio.wait_for(t2, timeout=1.0)
            self.assertEqual(parse_response(res2)[2], b"r2")

            # Advance past wave 2 cooldown and fire the newly scheduled timer for r3.
            state["offset"] = 10.2
            state["timers"][-1].fire()
            res3 = await asyncio.wait_for(t3, timeout=1.0)
            self.assertEqual(parse_response(res3)[2], b"r3")
            self.assertEqual(order, ["r1", "r2", "r3"])
            self.assertEqual(pacer._active, 0)
            self.assertEqual(len(pacer._waiters), 0)

            # Part B: max_concurrency=2 dispatches queued FIFO wave ahead of new arrival.
            state["offset"] = 0.0
            state["timers"].clear()
            order_wave = []
            wave2_entered = 0
            wave2_ready = asyncio.Event()
            wave2_release = asyncio.Event()

            async def upstream_wave(scope, receive, send):
                nonlocal wave2_entered
                req = await receive()
                tag = req["body"].decode()
                order_wave.append(tag)
                if tag in ("w2", "w3"):
                    wave2_entered += 1
                    if wave2_entered == 2:
                        wave2_ready.set()
                    await asyncio.wait_for(wave2_release.wait(), timeout=2.0)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": req["body"]})

            pacer_wave = RequestPacer(upstream_wave, 5.0, 20.0, max_concurrency=2, max_pending=4)
            await asyncio.wait_for(
                call_asgi(pacer_wave, chunks=[{"type": "http.request", "body": b"w1", "more_body": False}]),
                timeout=1.0,
            )
            tw2 = asyncio.create_task(
                call_asgi(pacer_wave, chunks=[{"type": "http.request", "body": b"w2", "more_body": False}])
            )
            await asyncio.sleep(0)
            tw3 = asyncio.create_task(
                call_asgi(pacer_wave, chunks=[{"type": "http.request", "body": b"w3", "more_body": False}])
            )
            await asyncio.sleep(0)
            self.assertEqual(len(pacer_wave._waiters), 2)

            state["offset"] = 5.1
            tw4 = asyncio.create_task(
                call_asgi(pacer_wave, chunks=[{"type": "http.request", "body": b"w4", "more_body": False}])
            )
            await asyncio.wait_for(wave2_ready.wait(), timeout=1.0)
            self.assertEqual(order_wave[0], "w1")
            self.assertEqual(set(order_wave[1:3]), {"w2", "w3"})
            self.assertEqual(pacer_wave._active, 2)
            self.assertEqual(len(pacer_wave._waiters), 1)

            wave2_release.set()
            res_w2, res_w3 = await asyncio.wait_for(asyncio.gather(tw2, tw3), timeout=1.0)
            self.assertEqual(parse_response(res_w2)[0], 200)
            self.assertEqual(parse_response(res_w3)[0], 200)

            state["offset"] = 10.2
            state["timers"][-1].fire()
            res_w4 = await asyncio.wait_for(tw4, timeout=1.0)
            self.assertEqual(parse_response(res_w4)[2], b"w4")
            self.assertEqual(order_wave[3], "w4")
            self.assertEqual(pacer_wave._active, 0)
            self.assertEqual(len(pacer_wave._waiters), 0)

    async def test_waiter_cancellation_when_due_timer_not_yet_run_dispatches_remaining_fifo(self):
        loop = asyncio.get_running_loop()
        state, clock_ctx = self._install_controlled_clock(loop)

        with clock_ctx:
            order = []

            async def upstream(scope, receive, send):
                req = await receive()
                order.append(req["body"].decode())
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": req["body"]})

            pacer = RequestPacer(upstream, 5.0, 20.0, max_concurrency=1, max_pending=4)
            res1 = await asyncio.wait_for(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r1", "more_body": False}]),
                timeout=1.0,
            )
            self.assertEqual(parse_response(res1)[0], 200)

            t2 = asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r2", "more_body": False}])
            )
            t3 = asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r3", "more_body": False}])
            )
            await asyncio.sleep(0)
            self.assertEqual(len(pacer._waiters), 2)
            self.assertEqual(len(state["timers"]), 1)

            # Cross next_allowed while due timer has not run, then cancel the first queued waiter.
            state["offset"] = 5.1
            t2.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await t2

            res3 = await asyncio.wait_for(t3, timeout=1.0)
            self.assertEqual(parse_response(res3)[2], b"r3")
            self.assertEqual(order, ["r1", "r3"])
            self.assertEqual(pacer._active, 0)
            self.assertEqual(len(pacer._waiters), 0)

    async def test_delayed_timer_rejects_expired_waiter_before_granting_slot(self):
        loop = asyncio.get_running_loop()
        state, clock_ctx = self._install_controlled_clock(loop)

        with clock_ctx:
            seen = []

            async def upstream(scope, receive, send):
                req = await receive()
                seen.append(req["body"].decode())
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": req["body"]})

            pacer = RequestPacer(upstream, 5.0, 6.0, max_concurrency=1, max_pending=4)
            await asyncio.wait_for(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r1", "more_body": False}]),
                timeout=1.0,
            )

            # r2 queues at t=0 (deadline t+6.0), r3 queues at t=4.0 (deadline t+10.0).
            t2 = asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r2", "more_body": False}])
            )
            await asyncio.sleep(0)
            state["offset"] = 4.0
            t3 = asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r3", "more_body": False}])
            )
            await asyncio.sleep(0)
            self.assertEqual(len(pacer._waiters), 2)
            w2, w3 = pacer._waiters[0], pacer._waiters[1]
            delayed_timer = state["timers"][-1]

            # Delayed timer runs after w2's deadline (t+6.5 > t+6.0) but before w3's (t+10.0).
            state["offset"] = 6.5
            delayed_timer.fire()
            self.assertTrue(w2.future.done())
            self.assertIs(w2.future.result(), False)
            self.assertTrue(w3.future.done())
            self.assertIs(w3.future.result(), True)
            self.assertEqual(pacer._active, 1)
            self.assertEqual(len(pacer._waiters), 0)

            res2, res3 = await asyncio.wait_for(asyncio.gather(t2, t3), timeout=1.0)
            self.assertEqual(parse_response(res2)[0], 429)
            self.assertEqual(parse_response(res3)[0], 200)
            self.assertEqual(parse_response(res3)[2], b"r3")
            self.assertEqual(seen, ["r1", "r3"])
            self.assertEqual(pacer._active, 0)
            self.assertEqual(len(pacer._waiters), 0)

            # Single expired waiter leaves zero active or pending leaks when delayed timer runs.
            state["offset"] = 12.0
            state["timers"].clear()
            await asyncio.wait_for(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r4", "more_body": False}]),
                timeout=1.0,
            )
            t5 = asyncio.create_task(
                call_asgi(pacer, chunks=[{"type": "http.request", "body": b"r5", "more_body": False}])
            )
            await asyncio.sleep(0)
            w5 = pacer._waiters[0]
            delayed_timer_2 = state["timers"][-1]
            state["offset"] = 18.5
            delayed_timer_2.fire()
            self.assertTrue(w5.future.done())
            self.assertIs(w5.future.result(), False)
            self.assertEqual(pacer._active, 0)
            self.assertEqual(len(pacer._waiters), 0)
            res5 = await asyncio.wait_for(t5, timeout=1.0)
            self.assertEqual(parse_response(res5)[0], 429)
            self.assertEqual(seen, ["r1", "r3", "r4"])


class TestStbPilotEnvWiring(unittest.TestCase):
    def _make_upstream_stubs(self):
        class FakeUpstreamHTTPError(RuntimeError):
            def __init__(
                self,
                context,
                status_code,
                body,
                retry_after=None,
                credential_scope="account",
            ):
                self.context = context
                self.status_code = status_code
                self.body = body
                self.retry_after = retry_after
                self.credential_scope = credential_scope
                super().__init__(f"{context} failed: status={status_code}, body={body}")

        def fake_openai_error_response(detail, status_code, *, headers=None):
            return {
                "status_code": status_code,
                "content": {
                    "error": {
                        "message": str(detail),
                        "type": "rate_limit_error" if status_code == 429 else "server_error",
                        "param": None,
                        "code": "rate_limit_exceeded" if status_code == 429 else "upstream_error",
                    }
                },
                "headers": headers,
            }

        def original_protocol_error_response(exc, status_code, sse):
            return {
                "status_code": status_code,
                "content": {"raw": str(exc), "sse": sse},
                "headers": None,
                "original": True,
            }

        helper_mod = types.ModuleType("utils.helper")
        helper_mod.UpstreamHTTPError = FakeUpstreamHTTPError
        utils_pkg = types.ModuleType("utils")
        utils_pkg.helper = helper_mod

        log_service_mod = types.ModuleType("services.log_service")
        log_service_mod.openai_error_response = fake_openai_error_response
        log_service_mod._protocol_error_response = original_protocol_error_response
        services_pkg = types.ModuleType("services")
        services_pkg.log_service = log_service_mod

        return {
            "services": services_pkg,
            "services.log_service": log_service_mod,
            "utils": utils_pkg,
            "utils.helper": helper_mod,
        }, original_protocol_error_response

    def _load_stb_pilot(self, env):
        recorded = []
        fake_app = types.SimpleNamespace(
            add_middleware=lambda cls, **kwargs: recorded.append((cls, kwargs))
        )
        fake_main = types.ModuleType("main")
        fake_main.app = fake_app
        upstream_stubs, original_builder = self._make_upstream_stubs()
        modules = {"main": fake_main, **upstream_stubs}
        sys.modules.pop("stb_pilot", None)
        with patch.dict(os.environ, env, clear=True), patch.dict(sys.modules, modules):
            import stb_pilot  # noqa: F401
        sys.modules.pop("stb_pilot", None)
        return recorded, upstream_stubs["services.log_service"], upstream_stubs["utils.helper"], original_builder

    def test_defaults_when_optional_env_vars_absent(self):
        recorded, log_service_mod, _, original_builder = self._load_stb_pilot({
            "PILOT_MIN_REQUEST_GAP_SECONDS": "8",
            "PILOT_MAX_QUEUE_WAIT_SECONDS": "12",
        })
        self.assertEqual(len(recorded), 1)
        cls, kwargs = recorded[0]
        self.assertIs(cls, pacing.RequestPacer)
        self.assertEqual(kwargs["interval_seconds"], 8.0)
        self.assertEqual(kwargs["max_wait_seconds"], 12.0)
        self.assertEqual(kwargs["max_concurrency"], 1)
        self.assertEqual(kwargs["max_pending"], 16)
        self.assertIsNot(log_service_mod._protocol_error_response, original_builder)

    def test_explicit_concurrency_and_pending_env_vars(self):
        recorded, _, _, _ = self._load_stb_pilot({
            "PILOT_MIN_REQUEST_GAP_SECONDS": "8",
            "PILOT_MAX_QUEUE_WAIT_SECONDS": "12",
            "PILOT_MAX_CONCURRENT_REQUESTS": "4",
            "PILOT_MAX_QUEUED_REQUESTS": "16",
        })
        self.assertEqual(len(recorded), 1)
        _, kwargs = recorded[0]
        self.assertEqual(kwargs["max_concurrency"], 4)
        self.assertEqual(kwargs["max_pending"], 16)

    def test_shim_preserves_account_429_sanitized_and_falls_back_otherwise(self):
        _, log_service_mod, helper_mod, original_builder = self._load_stb_pilot({
            "PILOT_MIN_REQUEST_GAP_SECONDS": "8",
            "PILOT_MAX_QUEUE_WAIT_SECONDS": "12",
        })
        UpstreamHTTPError = helper_mod.UpstreamHTTPError
        builder = log_service_mod._protocol_error_response

        # Account-scoped 429 with positive retry_after -> sanitized 429 + Retry-After.
        exc_429 = UpstreamHTTPError(
            "chat",
            429,
            {"error": {"message": "secret raw upstream body"}},
            retry_after=15,
            credential_scope="account",
        )
        res = builder(exc_429, 502, "openai")
        self.assertEqual(res["status_code"], 429)
        self.assertEqual(res["headers"], {"Retry-After": "15"})
        self.assertNotIn("secret raw upstream body", json.dumps(res["content"]))
        self.assertEqual(res["content"]["error"]["type"], "rate_limit_error")
        self.assertEqual(res["content"]["error"]["code"], "rate_limit_exceeded")

        # Account-scoped 429 without positive retry_after -> sanitized 429 without Retry-After.
        for delay in (None, 0):
            exc_no_ra = UpstreamHTTPError("chat", 429, "raw", retry_after=delay, credential_scope="account")
            res_no_ra = builder(exc_no_ra, 502, "openai")
            self.assertEqual(res_no_ra["status_code"], 429)
            self.assertIsNone(res_no_ra["headers"])
            self.assertNotIn("raw", json.dumps(res_no_ra["content"]))

        # Non-account scopes, non-429 status, other exceptions, and non-openai sse keep original builder.
        for exc, sse in [
            (UpstreamHTTPError("asset", 429, "raw", retry_after=10, credential_scope="signed_asset"), "openai"),
            (UpstreamHTTPError("public", 429, "raw", retry_after=10, credential_scope="public"), "openai"),
            (UpstreamHTTPError("chat", 500, "raw", retry_after=10, credential_scope="account"), "openai"),
            (RuntimeError("boom"), "openai"),
            (UpstreamHTTPError("chat", 429, "raw", retry_after=10, credential_scope="account"), "anthropic"),
        ]:
            fallback = builder(exc, 502, sse)
            self.assertEqual(fallback["status_code"], 502)
            self.assertTrue(fallback.get("original"))

        # Idempotent re-installation does not double-wrap.
        pacing.install_upstream_429_shim(log_service_mod, helper_mod)
        self.assertIs(log_service_mod._protocol_error_response, builder)
        self.assertIsNot(builder, original_builder)


class TestUpstream429ShimWithPacer(unittest.IsolatedAsyncioTestCase):
    async def test_shimmed_pre_response_429_triggers_pacer_cooldown(self):
        stubs, _ = TestStbPilotEnvWiring()._make_upstream_stubs()
        log_service_mod = stubs["services.log_service"]
        helper_mod = stubs["utils.helper"]
        pacing.install_upstream_429_shim(log_service_mod, helper_mod)

        r1_429_done = asyncio.Event()
        r2_entered = asyncio.Event()
        r2_release = asyncio.Event()
        t_429 = None
        r3_started_at = None

        async def upstream(scope, receive, send):
            nonlocal t_429, r3_started_at
            loop_time = asyncio.get_running_loop().time
            req = await receive()
            tag = req["body"].decode()
            if tag == "1":
                await asyncio.wait_for(r2_entered.wait(), timeout=1.0)
                t_429 = loop_time()
                exc = helper_mod.UpstreamHTTPError(
                    "chat", 429, {"detail": "raw upstream text"}, retry_after=1, credential_scope="account"
                )
                resp = log_service_mod._protocol_error_response(exc, 502, "openai")
                headers = [
                    (k.lower().encode("ascii"), v.encode("ascii"))
                    for k, v in (resp["headers"] or {}).items()
                ]
                await send({"type": "http.response.start", "status": resp["status_code"], "headers": headers})
                await send({"type": "http.response.body", "body": json.dumps(resp["content"]).encode()})
                r1_429_done.set()
            elif tag == "2":
                r2_entered.set()
                await asyncio.wait_for(r2_release.wait(), timeout=2.0)
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok2"})
            else:
                r3_started_at = loop_time()
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok3"})

        pacer = RequestPacer(upstream, 0.1, 2.0, max_concurrency=4, max_pending=16)
        t1 = asyncio.create_task(call_asgi(pacer, chunks=[{"type": "http.request", "body": b"1", "more_body": False}]))
        t2 = asyncio.create_task(call_asgi(pacer, chunks=[{"type": "http.request", "body": b"2", "more_body": False}]))
        await asyncio.wait_for(r1_429_done.wait(), timeout=1.0)
        await asyncio.wait_for(r2_entered.wait(), timeout=1.0)

        t3 = asyncio.create_task(call_asgi(pacer, chunks=[{"type": "http.request", "body": b"3", "more_body": False}]))
        await asyncio.sleep(0.05)
        self.assertIsNone(r3_started_at)

        r2_release.set()
        res1, res2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=1.0)
        status1, headers1, body1 = parse_response(res1)
        self.assertEqual(status1, 429)
        self.assertEqual(headers1[b"retry-after"], b"1")
        self.assertNotIn(b"raw upstream text", body1)
        self.assertEqual(parse_response(res2)[0], 200)

        res3 = await asyncio.wait_for(t3, timeout=2.0)
        self.assertEqual(parse_response(res3)[0], 200)
        self.assertIsNotNone(r3_started_at)
        self.assertGreaterEqual(r3_started_at - t_429, 0.95)


if __name__ == "__main__":
    unittest.main()
