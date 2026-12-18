"""PDF download jobs run off the request loop, a few at a time, and keep their slot until done.

Regression cover for the Dec 18 2026 outage, when bond PDF downloads did their lookups and a
live fundamentals fetch on the single request loop and froze the site for about a minute at a
time. The module under test imports only the standard library.
"""
import asyncio
import contextvars
import os
import threading
import time
import unittest

os.environ.setdefault("TESTING", "1")

from web.pdf_jobs import PdfBusyError, PdfJobRunner, PdfTimeoutError

REQUEST_ID = contextvars.ContextVar("request_id", default=None)


def _runner(max_concurrent=2, queue_wait=0.2, retry_after=15):
    return PdfJobRunner(max_concurrent=max_concurrent, queue_wait_seconds=queue_wait,
                        retry_after_seconds=retry_after)


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class TestPdfJobRunner(unittest.TestCase):
    def test_returns_job_result_and_frees_slot(self):
        runner = _runner()
        result = asyncio.run(runner.run("debt:INE1", lambda a, b=0: a + b, 2, b=3, timeout=2))
        self.assertEqual(result, 5)
        self.assertEqual(runner.in_flight, 0)

    def test_job_errors_pass_through_and_free_slot(self):
        runner = _runner()

        def boom():
            raise LookupError("not found")

        with self.assertRaises(LookupError):
            asyncio.run(runner.run("debt:missing", boom, timeout=2))
        self.assertEqual(runner.in_flight, 0)

    def test_request_loop_keeps_answering_while_a_job_runs(self):
        """The outage: lookups ran on the loop, so nothing else (health checks included) was served."""
        runner = _runner()

        def slow_lookup_and_build():
            time.sleep(0.5)   # stands in for a cold BSE/Yahoo fetch plus the build
            return b"%PDF"

        async def scenario():
            ticks = 0
            job = asyncio.ensure_future(runner.run("debt:INE2", slow_lookup_and_build, timeout=5))
            while not job.done():
                ticks += 1
                await asyncio.sleep(0.02)
            return await job, ticks

        result, ticks = asyncio.run(scenario())
        self.assertEqual(result, b"%PDF")
        self.assertGreaterEqual(ticks, 10, "the loop should keep running other work during a job")

    def test_timeout_raises_but_slot_stays_taken_until_thread_ends(self):
        runner = _runner(max_concurrent=1, queue_wait=0.05)
        release = threading.Event()

        def stuck_build():
            release.wait(5)
            return b"%PDF"

        with self.assertRaises(PdfTimeoutError):
            asyncio.run(runner.run("debt:INE3", stuck_build, timeout=0.1))
        # The request has given up, but the thread is still building, so the slot is still held.
        self.assertEqual(runner.in_flight, 1)
        with self.assertRaises(PdfBusyError):
            asyncio.run(runner.run("debt:INE4", lambda: b"%PDF", timeout=1))

        release.set()
        self.assertTrue(_wait_until(lambda: runner.in_flight == 0))
        self.assertEqual(asyncio.run(runner.run("debt:INE4", lambda: b"%PDF", timeout=1)), b"%PDF")

    def test_never_more_than_max_concurrent_jobs_at_once(self):
        runner = _runner(max_concurrent=2, queue_wait=3.0)
        lock = threading.Lock()
        state = {"now": 0, "peak": 0}

        def build():
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return b"%PDF"

        async def burst():
            return await asyncio.gather(*(runner.run(f"debt:{i}", build, timeout=5) for i in range(8)))

        results = asyncio.run(burst())
        self.assertEqual(results, [b"%PDF"] * 8)
        self.assertEqual(state["peak"], 2)
        self.assertEqual(runner.in_flight, 0)

    def test_busy_error_carries_retry_after(self):
        runner = _runner(max_concurrent=1, queue_wait=0.05, retry_after=12)
        release = threading.Event()

        async def scenario():
            first = asyncio.ensure_future(runner.run("debt:A", lambda: release.wait(5) and b"%PDF", timeout=5))
            await asyncio.sleep(0.05)
            try:
                await runner.run("debt:B", lambda: b"%PDF", timeout=5)
            finally:
                release.set()
                await first

        with self.assertRaises(PdfBusyError) as ctx:
            asyncio.run(scenario())
        self.assertEqual(ctx.exception.retry_after, 12)

    def test_waiting_request_gets_a_slot_once_one_frees(self):
        runner = _runner(max_concurrent=1, queue_wait=2.0)

        async def scenario():
            first = asyncio.ensure_future(runner.run("debt:A", lambda: time.sleep(0.2) or b"A", timeout=5))
            await asyncio.sleep(0.02)
            second = await runner.run("debt:B", lambda: b"B", timeout=5)
            return await first, second

        self.assertEqual(asyncio.run(scenario()), (b"A", b"B"))

    def test_request_context_reaches_the_job_thread(self):
        runner = _runner()

        async def scenario():
            REQUEST_ID.set("req-42")
            return await runner.run("equity:INFY", REQUEST_ID.get, timeout=2)

        self.assertEqual(asyncio.run(scenario()), "req-42")

    def test_patched_wait_for_timeout_maps_to_pdf_timeout(self):
        """The router's 504 tests patch asyncio.wait_for; the runner must look it up at call time."""
        from unittest.mock import patch

        async def fake_wait_for(coro, timeout=None):
            if hasattr(coro, "close"):
                coro.close()
            raise asyncio.TimeoutError()

        runner = _runner()
        with patch("asyncio.wait_for", side_effect=fake_wait_for):
            with self.assertRaises(PdfTimeoutError):
                asyncio.run(runner.run("fund:1", lambda: b"%PDF", timeout=2))
        self.assertTrue(_wait_until(lambda: runner.in_flight == 0))


if __name__ == "__main__":
    unittest.main()
