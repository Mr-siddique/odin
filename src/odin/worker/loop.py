"""The worker process loop (ADR-0012, chunk 3c).

One ``Worker`` per process:

- runs up to ``worker_concurrency`` steps at once, and claims a task only when a slot is free
  (a claimed task that waits for a slot would burn its lease);
- sleeps ``worker_poll_seconds`` when nothing is claimable (shutdown wakes it);
- runs the reminder job every ``worker_reminder_interval_seconds``, outside the step slots;
- survives any exception from claiming, a step run or the reminder job (logged with the
  traceback, then a short back-off);
- on an APP_PAUSED result (or an App-wide reminder failure) stops claiming and sending reminders
  for ``pause_seconds``; in-flight steps continue;
- on ``request_shutdown()`` stops claiming, gives in-flight work ``worker_shutdown_grace_seconds``
  to finish, then cancels it (``run_claimed`` releases its lease on cancellation). If ``run()`` is
  cancelled (second signal), at any point including the drain, in-flight work is cancelled at once.
  Cancelled work gets ``cancel_wait_seconds`` to unwind; anything still running after that (a step
  that swallows ``CancelledError``) is logged at error level and abandoned, so shutdown is bounded.

The clock and the sleep are injectable so tests never wait in real time for polls or pauses.
"""

import asyncio
import contextlib
import os
import secrets
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from odin.worker.leases import Claim, as_utc, claim_next
from odin.worker.outcomes import RunResult
from odin.worker.reminders import ReminderTickResult, run_reminders
from odin.worker.runner import run_claimed
from odin.worker.steps import Clock, StepRegistry, WorkerDeps

log = structlog.get_logger()

Sleep = Callable[[float], Awaitable[None]]

# Pause after an unexpected error in the loop itself (claim query, DB down), so it never spins.
ERROR_BACKOFF_SECONDS = 5.0
# After cancelling in-flight work, how long it may take to unwind (release its lease): the grace
# period clamped to these bounds. Work still running after that is abandoned; its lease expires.
CANCEL_WAIT_MIN_SECONDS = 0.5
CANCEL_WAIT_MAX_SECONDS = 5.0


def make_worker_id() -> str:
    """``hostname:pid:random``: stable for the process, unique across restarts and hosts."""
    return f"{socket.gethostname()[:200]}:{os.getpid()}:{secrets.token_hex(4)}"


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Worker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        deps: WorkerDeps,
        steps: StepRegistry,
        *,
        worker_id: str | None = None,
        clock: Clock = _utcnow,
        sleep: Sleep | None = None,
        reminders: bool = True,
    ) -> None:
        settings = deps.settings
        self.worker_id = worker_id or make_worker_id()
        self._sm = sessionmaker
        self._deps = deps
        self._steps = steps
        self._states = frozenset(steps)
        self._clock = clock
        self._sleep_fn = sleep
        self._concurrency = settings.worker_concurrency
        self._poll = settings.worker_poll_seconds
        self._grace = settings.worker_shutdown_grace_seconds
        self._cancel_wait = min(max(self._grace, CANCEL_WAIT_MIN_SECONDS), CANCEL_WAIT_MAX_SECONDS)
        self._reminder_interval = settings.worker_reminder_interval_seconds
        self._reminders = reminders and deps.github is not None
        self._shutdown = asyncio.Event()
        self._inflight: set[asyncio.Task[RunResult]] = set()
        self._reminder_task: asyncio.Task[ReminderTickResult] | None = None
        self._next_reminder_tick: datetime | None = None
        self._paused_until: datetime | None = None
        # Tasks still running after cancellation timed out (they ignored CancelledError). The
        # process must exit without waiting for them (``cli.main``).
        self.abandoned = 0

    # --- public ----------------------------------------------------------------------------

    @property
    def stopping(self) -> bool:
        return self._shutdown.is_set()

    def request_shutdown(self) -> None:
        """Stop claiming; ``run()`` then drains in-flight work and returns."""
        if not self._shutdown.is_set():
            log.info("worker.shutdown_requested", worker_id=self.worker_id, in_flight=len(self._inflight))
        self._shutdown.set()

    async def run(self) -> None:
        log.info(
            "worker.started",
            worker_id=self.worker_id,
            concurrency=self._concurrency,
            states=sorted(s.value for s in self._states),
            reminders=self._reminders,
        )
        try:
            while not self._shutdown.is_set():
                try:
                    await self._iteration()
                except Exception:
                    log.exception("worker.loop_error", worker_id=self.worker_id)
                    await self._sleep(ERROR_BACKOFF_SECONDS)
            await self._drain()
        except asyncio.CancelledError:
            # Forced exit (second signal, usually during the drain) or our caller was cancelled:
            # no (more) grace period.
            await self._cancel(self._pending())
            raise
        log.info("worker.stopped", worker_id=self.worker_id)

    # --- one iteration ---------------------------------------------------------------------

    async def _iteration(self) -> None:
        self._reap()
        now = self._now()
        if self._paused_until is not None and now < self._paused_until:
            await self._sleep((self._paused_until - now).total_seconds())
            return
        self._maybe_start_reminders(now)
        if len(self._inflight) >= self._concurrency:
            await self._wait_for_slot()
            return
        claim = await self._claim(now)
        if claim is None:
            await self._sleep(self._poll)
            return
        task = asyncio.create_task(self._run(claim), name=f"odin-run-{claim.task_id}")
        self._inflight.add(task)

    async def _claim(self, now: datetime) -> Claim | None:
        if not self._states:
            return None
        async with self._sm() as session:
            return await claim_next(
                session,
                worker_id=self.worker_id,
                states=self._states,
                now=now,
                lease_seconds=self._deps.settings.worker_lease_seconds,
            )

    async def _run(self, claim: Claim) -> RunResult:
        return await run_claimed(self._sm, claim, self._steps, self._deps, self._clock)

    def _maybe_start_reminders(self, now: datetime) -> None:
        if not self._reminders or (self._reminder_task is not None and not self._reminder_task.done()):
            return
        if self._next_reminder_tick is not None and now < self._next_reminder_tick:
            return
        self._next_reminder_tick = now + timedelta(seconds=self._reminder_interval)
        self._reminder_task = asyncio.create_task(
            run_reminders(self._sm, self._deps, now, stopping=lambda: self.stopping), name="odin-reminders"
        )

    async def _wait_for_slot(self) -> None:
        """Until a step finishes, shutdown is requested, or one poll interval passes (so the
        reminder job still gets started while every slot is busy with a long step)."""
        stop = asyncio.create_task(self._shutdown.wait())
        try:
            await asyncio.wait({*self._inflight, stop}, timeout=self._poll, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()

    # --- results ---------------------------------------------------------------------------

    def _reap(self) -> None:
        for task in [t for t in self._inflight if t.done()]:
            self._inflight.discard(task)
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None:
                log.error("worker.run_crashed", worker_id=self.worker_id, exc_info=exc)
                continue
            result = task.result()
            if result.pause_seconds:
                self._pause(result.pause_seconds, reason=f"task {result.task_id}: {result.error}")
        reminder = self._reminder_task
        if reminder is not None and reminder.done():
            self._reminder_task = None
            if reminder.cancelled():
                return
            exc = reminder.exception()
            if exc is not None:
                log.error("worker.reminders_crashed", worker_id=self.worker_id, exc_info=exc)
            elif reminder.result().pause_seconds:
                self._pause(reminder.result().pause_seconds or 0, reason="reminder job")

    def _pause(self, seconds: float, *, reason: str) -> None:
        until = self._now() + timedelta(seconds=seconds)
        if self._paused_until is None or until > self._paused_until:
            self._paused_until = until
        log.warning(
            "worker.paused",
            worker_id=self.worker_id,
            pause_seconds=seconds,
            paused_until=self._paused_until.isoformat(),
            reason=reason,
        )

    # --- shutdown --------------------------------------------------------------------------

    def _pending(self) -> set[asyncio.Task[RunResult] | asyncio.Task[ReminderTickResult]]:
        pending: set[asyncio.Task[RunResult] | asyncio.Task[ReminderTickResult]] = set(self._inflight)
        if self._reminder_task is not None:
            pending.add(self._reminder_task)
        return {t for t in pending if not t.done()}

    async def _drain(self) -> None:
        pending = self._pending()
        if pending:
            log.info("worker.draining", worker_id=self.worker_id, in_flight=len(pending), grace_seconds=self._grace)
            _, still = await asyncio.wait(pending, timeout=self._grace)
            if still:
                log.warning("worker.cancelling", worker_id=self.worker_id, count=len(still))
                await self._cancel(still)
        self._reap()

    async def _cancel(self, tasks: set[asyncio.Task[RunResult] | asyncio.Task[ReminderTickResult]]) -> None:
        """Cancel and wait (bounded) for the tasks to finish. run_claimed releases its lease
        (shielded) before the cancellation completes."""
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        done, stuck = await asyncio.wait(tasks, timeout=self._cancel_wait)
        for task in done:
            if not task.cancelled():
                task.exception()  # mark retrieved; _reap logs crashes when it runs
        if stuck:
            self.abandoned = len(stuck)
            # e.g. a library that catches BaseException. Don't hang shutdown: the lease expires.
            log.error(
                "worker.cancel_timed_out",
                worker_id=self.worker_id,
                wait_seconds=self._cancel_wait,
                tasks=sorted(t.get_name() for t in stuck),
            )

    # --- time ------------------------------------------------------------------------------

    def _now(self) -> datetime:
        return as_utc(self._clock())

    async def _sleep(self, seconds: float) -> None:
        if self._sleep_fn is not None:
            await self._sleep_fn(seconds)
            return
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._shutdown.wait(), timeout=seconds)
