"""Runs PDF downloads off the web server's request loop, a few at a time.

Why this exists (Dec 18 2026 outage): the site runs as one uvicorn worker with one asyncio
loop. The ``/api/pdf/*`` handlers were ``async def`` but did their database lookups, the
download telemetry write and, for bonds, a live BSE/Yahoo fundamentals fetch for the
issuer (``evaluate_5_pillar_credit_posture`` -> ``get_stock_fundamentals``) directly on
that loop. A crawler walking many different ISINs missed the fundamentals cache every
time, so each request froze the loop for seconds: Render's logs went silent for about a
minute at a time, ``/health`` stopped answering, and the 15-second timeouts only fired
once the loop came back. A build that did time out also kept running in the background
after it had given its slot back, on the same thread pool that serves every page.

This module fixes all three:

- the whole download (lookups, telemetry, build, watermark) runs as one job on a
  dedicated thread pool, never on the loop and never on the pool the pages use;
- a slot is held until the job's thread actually finishes, so a timed-out build still
  counts, and at most ``PDF_MAX_CONCURRENT`` builds run at once;
- when every slot is busy, a request waits up to ``PDF_QUEUE_WAIT_SECONDS`` for one and
  otherwise gets :class:`PdfBusyError` (the router answers 503 with ``Retry-After``).

The router (``web/routers/dossier.py``) builds the one shared :class:`PdfJobRunner`.

Standard library only, so it can be unit-tested without the web stack.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from core.runtime import SLOW_AI_LOOKUPS_ALLOWED

logger = logging.getLogger("equity_research.web.pdf_jobs")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    try:
        value = float(raw) if raw.strip() else default
    except ValueError:
        logger.warning("Ignoring non-numeric %s=%r; using %s", name, raw, default)
        value = default
    return value if value > 0 else default


def _env_int(name: str, default: int) -> int:
    return max(1, int(_env_float(name, float(default))))


# Whole-download budget: lookups + build + watermark. Prep used to run outside the
# timeout (on the loop); it is inside now, so the default leaves room for a cold
# fundamentals fetch on a bond.
PDF_GENERATION_TIMEOUT_SECONDS = _env_float("PDF_GENERATION_TIMEOUT_SECONDS", 25.0)
PDF_MAX_CONCURRENT = _env_int("PDF_MAX_CONCURRENT", 3)
PDF_QUEUE_WAIT_SECONDS = _env_float("PDF_QUEUE_WAIT_SECONDS", 10.0)
PDF_BUSY_RETRY_AFTER_SECONDS = _env_int("PDF_BUSY_RETRY_AFTER_SECONDS", 15)

_SLOT_POLL_SECONDS = 0.05


class PdfBusyError(Exception):
    """Every PDF slot stayed busy for the whole queue wait."""

    def __init__(self, retry_after: int):
        super().__init__(f"All {PDF_MAX_CONCURRENT} PDF slots busy")
        self.retry_after = retry_after


class PdfTimeoutError(Exception):
    """The job did not finish within the timeout (its thread keeps its slot until done)."""

    def __init__(self, timeout: float):
        super().__init__(f"PDF job exceeded {timeout:.1f}s")
        self.timeout = timeout


class PdfJobRunner:
    """A bounded pool for PDF jobs whose slots follow the worker threads, not the requests."""

    def __init__(self, max_concurrent: int, queue_wait_seconds: float, retry_after_seconds: int):
        self.max_concurrent = max(1, int(max_concurrent))
        self.queue_wait_seconds = float(queue_wait_seconds)
        self.retry_after_seconds = int(retry_after_seconds)
        self._slots = threading.BoundedSemaphore(self.max_concurrent)
        self._in_flight = 0
        self._count_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_concurrent, thread_name_prefix="pdf-job"
        )

    @property
    def in_flight(self) -> int:
        with self._count_lock:
            return self._in_flight

    async def _acquire_slot(self) -> bool:
        """Waits for a free slot without blocking the loop; False once the queue wait runs out."""
        deadline = time.monotonic() + self.queue_wait_seconds
        while True:
            if self._slots.acquire(blocking=False):
                with self._count_lock:
                    self._in_flight += 1
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(_SLOT_POLL_SECONDS)

    def _release_slot(self) -> None:
        with self._count_lock:
            self._in_flight -= 1
        self._slots.release()

    def _run_and_release(self, label: str, fn: Callable[[], Any]) -> Any:
        started = time.monotonic()
        try:
            return fn()
        finally:
            elapsed = time.monotonic() - started
            self._release_slot()
            logger.info("pdf_job label=%s seconds=%.2f", label, elapsed)

    async def run(
        self,
        label: str,
        fn: Callable[..., Any],
        *args: Any,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> Any:
        """Runs ``fn(*args, **kwargs)`` on the PDF pool and returns its result.

        Raises :class:`PdfBusyError` when no slot frees up in time, :class:`PdfTimeoutError`
        when the job overruns ``timeout``, and re-raises whatever ``fn`` raised.
        """
        budget = PDF_GENERATION_TIMEOUT_SECONDS if timeout is None else timeout
        if not await self._acquire_slot():
            logger.warning(
                "pdf_job busy label=%s in_flight=%d waited=%.1fs",
                label, self.in_flight, self.queue_wait_seconds,
            )
            raise PdfBusyError(self.retry_after_seconds)

        ctx = contextvars.copy_context()
        # A PDF has a hard deadline, so per-name AI lookups (seconds each) are skipped inside it.
        ctx.run(SLOW_AI_LOOKUPS_ALLOWED.set, False)
        call = functools.partial(ctx.run, fn, *args, **kwargs)
        loop = asyncio.get_running_loop()
        try:
            job = loop.run_in_executor(
                self._executor, functools.partial(self._run_and_release, label, call)
            )
        except BaseException:
            self._release_slot()
            raise

        try:
            # asyncio.wait_for is looked up on the module at call time so tests can patch it.
            return await asyncio.wait_for(_await_shielded(job), timeout=budget)
        except asyncio.TimeoutError:
            job.add_done_callback(functools.partial(_log_orphan_outcome, label))
            raise PdfTimeoutError(budget) from None
        except asyncio.CancelledError:
            # The reader went away; the thread finishes on its own and frees its slot.
            job.add_done_callback(functools.partial(_log_orphan_outcome, label))
            raise


async def _await_shielded(job: "asyncio.Future[Any]") -> Any:
    # The thread cannot be stopped; shielding keeps a timeout from cancelling the future,
    # so the job's outcome can still be read and logged when it finishes.
    return await asyncio.shield(job)


def _log_orphan_outcome(label: str, job: "asyncio.Future[Any]") -> None:
    if job.cancelled():
        logger.warning("pdf_job label=%s finished after its request ended (cancelled)", label)
        return
    err = job.exception()
    if err is not None:
        logger.warning("pdf_job label=%s failed after its request ended: %r", label, err)
    else:
        logger.warning("pdf_job label=%s finished after its request ended", label)

