"""Run one claimed task's step, with a heartbeat, cooperative cancellation and outcomes (ADR-0012).

Transactions, in order:

1. (if the step needs GitHub) a short one that resolves the client (``client_for``) and commits,
   so the ``repositories`` row lock is not held during slow work;
2. a short read: load the task, check it was not superseded, commit (ends the transaction, keeps
   the loaded task: ``expire_on_commit=False``);
3. the step's own, autobegun by its first statement after its slow work: run the step, flush (the
   ORM's ``Task.version`` check for a dirty row), then release the lease guarded by owner AND the
   version the row must have now (catches supersession of a step that never dirtied the row),
   reset failure bookkeeping, commit. A step that writes outside the DB (a GitHub comment) first
   calls ``services.tasks.ensure_not_superseded``; ``TaskSuperseded`` maps to SUPERSEDED;
4. on failure, a NEW one, after (3) rolled back, that records the outcome and releases the lease.
   If even that fails, BOOKKEEPING_FAILED is returned and the lease is left to expire.

``run_claimed`` returns a RunResult for every outcome; it only raises ``CancelledError``
(shutdown) or a non-Exception ``BaseException``.

Meanwhile a heartbeat renews the lease in its own short transactions and cancels the step if the
task was superseded or the lease lost. Nothing here ever runs a webhook's work or holds a
transaction open across a step's slow calls, provided the step does its slow work before its
first write (rule in ``worker.steps``).
"""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from odin.agents.usage import AgentUsage, UsageSink, usage_sink
from odin.db.models import Task, TaskEvent
from odin.domain.backoff import retry_delay_seconds
from odin.domain.pricing import ModelPrice
from odin.domain.states import TaskState
from odin.failures import Phase, classify_failure, describe_error
from odin.github.client import GitHubGateway
from odin.sandbox.gateway import GatewayUsage, GatewayUsageSink
from odin.services.budget import record_usage, task_spend
from odin.services.checkpoints import (
    CHECKPOINT_KIND,
    CheckpointRefused,
    CheckpointSink,
    checkpoint_payload,
    checkpoint_scope,
    checkpoint_sink,
    load_checkpoint,
)
from odin.services.findings import load_loop_context
from odin.services.tasks import TaskSuperseded, is_superseded, record_event, transition
from odin.worker.leases import Claim, as_utc, release_lease, renew_lease
from odin.worker.outcomes import Outcome, RunResult
from odin.worker.steps import LOOP_STATES, Clock, Step, StepContext, StepRegistry, WorkerConfigError, WorkerDeps

log = structlog.get_logger()

Sessionmaker = async_sessionmaker[AsyncSession]


class _LeaseLost(Exception):
    pass


@dataclass
class _StepState:
    cancel_reason: Outcome | None = None
    # Set just before the final release+commit: from then on the heartbeat never cancels the
    # step (the COMMIT may already be durable before the coroutine resumes to set ``committed``).
    committing: bool = False
    committed: bool = False


def _as_clock(now: Clock | datetime) -> Clock:
    if isinstance(now, datetime):
        fixed = now
        return lambda: fixed
    return now


def _check_claim(task: Task | None, claim: Claim) -> Task:
    """The task as claimed, or raise: changed by someone else, or no longer ours."""
    if task is None or task.version != claim.version or task.state is not claim.state:
        raise TaskSuperseded
    if task.lease_owner != claim.worker_id:
        raise _LeaseLost
    return task


async def run_claimed(
    sessionmaker: Sessionmaker,
    claim: Claim,
    steps: StepRegistry,
    deps: WorkerDeps,
    now: Clock | datetime,
) -> RunResult:
    """Run the step registered for ``claim.state`` and record the outcome. Always ends the lease.

    ``now`` is the injected clock (a callable returning an aware UTC datetime); a plain datetime
    is a frozen clock. If this coroutine itself is cancelled (shutdown), the step is cancelled,
    the lease released best-effort, and the cancellation propagates.
    """
    clock = _as_clock(now)
    # Conservative start of the lease the heartbeat must keep alive (the claim set it slightly earlier).
    started = as_utc(clock())
    step = steps.get(claim.state)
    if step is None:
        await _release(sessionmaker, claim)
        log.warning("worker.no_step", task_id=claim.task_id, state=claim.state)
        return RunResult(claim.task_id, Outcome.SKIPPED)

    try:
        github = await _resolve_github(sessionmaker, claim, step, deps) if step.needs_github else None
    except TaskSuperseded:
        return await _superseded(sessionmaker, claim)
    except _LeaseLost:
        return await _lease_lost(sessionmaker, claim)
    except asyncio.CancelledError:
        await asyncio.shield(_release(sessionmaker, claim))
        raise
    except Exception as exc:
        return await _record_failure(sessionmaker, claim, exc, "github", deps, clock)

    ctx = StepContext(
        claim=claim,
        settings=deps.settings,
        clock=clock,
        github=github,
        context_validator=deps.context_validator,
        developer=deps.developer,
    )
    return await _run_step(sessionmaker, claim, step, ctx, deps, clock, started)


async def _resolve_github(sessionmaker: Sessionmaker, claim: Claim, step: Step, deps: WorkerDeps) -> GitHubGateway:
    if deps.github is None:
        raise WorkerConfigError(f"the {claim.state} step needs GitHub but no resolver is configured")
    async with sessionmaker() as session:
        task = _check_claim(await session.get(Task, claim.task_id, populate_existing=True), claim)
        github = await deps.github(session, task.repository)
        await session.commit()
    return github


async def _run_step(
    sessionmaker: Sessionmaker,
    claim: Claim,
    step: Step,
    ctx: StepContext,
    deps: WorkerDeps,
    clock: Clock,
    started: datetime,
) -> RunResult:
    state = _StepState()
    stop = asyncio.Event()
    prices = deps.settings.price_table()

    async def body() -> None:
        # expire_on_commit=False whatever the sessionmaker says: the commit below must keep the
        # task (and its eagerly loaded repository) usable without lazy loads (MissingGreenlet).
        async with sessionmaker(expire_on_commit=False) as session:
            task = _check_claim(await session.get(Task, claim.task_id, populate_existing=True), claim)
            # The task's spend so far (ADR-0016), read here so the step needs no query before its
            # slow work. Usage recorded later in this step is not included: agents that make
            # several calls track their own spend on top (the LLM gateway does).
            # And what an earlier attempt of this step saved before failing (ADR-0017).
            scope = await checkpoint_scope(session, task.id)
            step_ctx = replace(
                ctx,
                task_spend_usd=await task_spend(session, task.id, prices),
                checkpoint=await load_checkpoint(session, task.id, claim.state, scope),
                # Earlier QA rounds for the developer <-> QA loop (ADR-0018).
                loop=await load_loop_context(session, task.id) if claim.state in LOOP_STATES else None,
            )
            # End the read transaction before the step's slow work (LLM, GitHub): no connection
            # sits idle in a transaction for minutes. Correctness does not need it: the ORM flush
            # is version-checked and the release below is guarded by owner AND version. The
            # step's own statements autobegin a new transaction (READ COMMITTED on Postgres).
            await session.commit()
            with (
                usage_sink(_usage_recorder(sessionmaker, claim, prices)),
                checkpoint_sink(_checkpoint_recorder(sessionmaker, claim, scope, clock)),
            ):
                await step.run(session, task, step_ctx)
            await session.flush()  # StaleDataError here if the step dirtied the row and a webhook won
            # The version the row must have now: ours after our own UPDATE, else the claimed one.
            expected = inspect(task).attrs.version.loaded_value
            if not isinstance(expected, int):
                log.warning("worker.version_unverifiable", task_id=claim.task_id)  # step expired the task
                raise TaskSuperseded
            state.committing = True
            released = await release_lease(
                session,
                task_id=claim.task_id,
                worker_id=claim.worker_id,
                reset_failures=True,
                expected_version=expected,
            )
            if not released:
                await session.rollback()
                row = (await session.execute(select(Task.lease_owner).where(Task.id == claim.task_id))).one_or_none()
                if row is None or row.lease_owner != claim.worker_id:
                    raise _LeaseLost
                raise TaskSuperseded  # version or state changed under us
            await session.commit()
            state.committed = True

    step_task = asyncio.create_task(body(), name=f"odin-step-{claim.task_id}")
    heartbeat = asyncio.create_task(_heartbeat(sessionmaker, claim, deps, clock, started, stop, step_task, state))
    try:
        await asyncio.wait({step_task})
    except asyncio.CancelledError:
        step_task.cancel()
        stop.set()
        await asyncio.gather(step_task, heartbeat, return_exceptions=True)
        if not state.committed:
            await asyncio.shield(_release(sessionmaker, claim))
        raise
    stop.set()
    await asyncio.gather(heartbeat, return_exceptions=True)

    if state.committed:
        log.info("worker.step_succeeded", task_id=claim.task_id, state=claim.state, worker_id=claim.worker_id)
        return RunResult(claim.task_id, Outcome.SUCCEEDED)
    if step_task.cancelled():
        if state.cancel_reason is Outcome.LEASE_LOST:
            return await _lease_lost(sessionmaker, claim)
        return await _superseded(sessionmaker, claim)
    exc = step_task.exception()
    assert exc is not None
    if isinstance(exc, TaskSuperseded | StaleDataError):
        return await _superseded(sessionmaker, claim)
    if isinstance(exc, _LeaseLost):
        return await _lease_lost(sessionmaker, claim)
    if not isinstance(exc, Exception):  # KeyboardInterrupt / SystemExit from the step
        raise exc
    return await _record_failure(sessionmaker, claim, exc, "step", deps, clock)


async def _heartbeat(
    sessionmaker: Sessionmaker,
    claim: Claim,
    deps: WorkerDeps,
    clock: Clock,
    started: datetime,
    stop: asyncio.Event,
    step_task: "asyncio.Task[None]",
    state: _StepState,
) -> None:
    """Every ``lease_seconds / 3``: renew the lease; cancel the step if superseded or lease lost.

    A renewal that keeps failing (DB down, lock wait) is retried, but once a full lease has passed
    since the last successful renewal the lease must be assumed lost and the step is cancelled.
    On Postgres each beat runs with ``lock_timeout`` = the interval, so it never queues forever
    behind a row lock.
    """
    lease_seconds = deps.settings.worker_lease_seconds
    interval = deps.heartbeat_seconds if deps.heartbeat_seconds is not None else lease_seconds / 3
    lock_timeout_ms = max(1, int(interval * 1000))
    last_ok = started
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        if state.committing:
            return
        beat = as_utc(clock())
        renewed: bool | None
        superseded = False
        try:
            async with sessionmaker() as session:
                if session.get_bind().dialect.name == "postgresql":
                    await session.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout_ms}ms'"))
                renewed = await renew_lease(
                    session, task_id=claim.task_id, worker_id=claim.worker_id, now=beat, lease_seconds=lease_seconds
                )
                superseded = await is_superseded(session, claim.task_id, claim.version)
                await session.commit()
            if renewed:
                last_ok = beat
        except Exception:
            log.warning("worker.heartbeat_failed", task_id=claim.task_id, exc_info=True)
            renewed = None
        if stop.is_set() or state.committing or state.committed:
            return
        if renewed is None:
            if as_utc(clock()) < last_ok + timedelta(seconds=lease_seconds):
                continue  # a blip: the lease is still valid, try again next beat
            reason = Outcome.LEASE_LOST
        elif not renewed:
            reason = Outcome.LEASE_LOST
        elif superseded:
            reason = Outcome.SUPERSEDED
        else:
            continue
        state.cancel_reason = reason
        if step_task.cancel():
            log.info("worker.step_cancelled", task_id=claim.task_id, reason=reason, worker_id=claim.worker_id)
        return


async def _release(sessionmaker: Sessionmaker, claim: Claim) -> None:
    try:
        async with sessionmaker() as session:
            await release_lease(session, task_id=claim.task_id, worker_id=claim.worker_id)
            await session.commit()
    except Exception as exc:
        # The lease expires on its own; never let cleanup mask the real outcome.
        log.warning("worker.release_failed", task_id=claim.task_id, error=type(exc).__name__)


def _event(claim: Claim, kind: str, **payload: object) -> TaskEvent:
    return TaskEvent(
        task_id=claim.task_id,
        kind=kind,
        payload={"worker_id": claim.worker_id, "state": claim.state.value, "claimed_version": claim.version} | payload,
    )


def _usage_recorder(sessionmaker: Sessionmaker, claim: Claim, prices: Mapping[str, ModelPrice]) -> UsageSink:
    """Agent token usage, written in its own short transaction as soon as it is reported (ADR-0013):
    tokens are billed whether or not the step's result is later kept, superseded or rolled back.
    Inserting an event row never touches the ``tasks`` row, so it cannot conflict with webhooks."""

    async def record(usage: AgentUsage) -> None:
        # Every new event carries its dollar cost (ADR-0016); an unpriced model keeps None and is
        # priced conservatively on read (``services.budget.event_cost``). Gateway records reported
        # twice are recorded once (``record_usage``).
        context = {"worker_id": claim.worker_id, "state": claim.state.value, "claimed_version": claim.version}
        async with sessionmaker() as session:
            await record_usage(session, claim.task_id, usage, prices, context)
            await session.commit()

    return record


def _checkpoint_recorder(sessionmaker: Sessionmaker, claim: Claim, scope: int, clock: Clock) -> CheckpointSink:
    """Step checkpoints (``services.checkpoints``), each in its own short transaction like usage,
    so a failed step's retry can resume from it. Never writes the ``tasks`` row.

    Every write is claim-checked (QA-22 F1, review 22 M1): in the same transaction, the task row is
    read ``FOR UPDATE`` and must still be this claim's (lease owner, version, state) with an
    unexpired lease by this worker's clock; otherwise ``CheckpointRefused`` and nothing is written.
    The row lock keeps a concurrent claim or webhook from slipping in before the commit."""

    async def record(name: str, data: Mapping[str, Any]) -> None:
        payload = checkpoint_payload(name, data, state=claim.state, scope=scope)
        async with sessionmaker() as session:
            held = await session.execute(
                select(Task.id)
                .where(
                    Task.id == claim.task_id,
                    Task.lease_owner == claim.worker_id,
                    Task.version == claim.version,
                    Task.state == claim.state,
                    Task.lease_expires_at > as_utc(clock()),
                )
                .with_for_update()
            )
            if held.first() is None:
                await session.rollback()
                raise CheckpointRefused(f"task {claim.task_id} is no longer held by {claim.worker_id}")
            session.add(_event(claim, CHECKPOINT_KIND, **payload))
            await session.commit()

    return record


def gateway_usage_recorder(
    sessionmaker: Sessionmaker, prices: Mapping[str, ModelPrice], worker_id: str
) -> GatewayUsageSink:
    """The sandbox's ``GatewayUsageSink`` (review M3): a retired gateway's records become
    ``agent.usage`` events (idempotently, ``record_usage``) in one transaction, before the gateway is
    removed. Raises if they could not be written, so the sandbox keeps the gateway. Records of a
    task that no longer exists are dropped (logged): there is nothing left to budget."""

    async def record(task_id: int, run_id: str, records: Sequence[GatewayUsage]) -> None:
        context = {"worker_id": worker_id, "source": "gateway_drain"}
        async with sessionmaker() as session:
            if await session.get(Task, task_id) is None:
                log.warning("worker.gateway_usage_orphaned", task_id=task_id, run_id=run_id, records=len(records))
                return
            for usage in records:
                await record_usage(session, task_id, usage.as_agent_usage(), prices, context)
            await session.commit()

    return record


async def _superseded(sessionmaker: Sessionmaker, claim: Claim) -> RunResult:
    """The step's changes were rolled back; note it and release. Attempts are unchanged."""
    log.info("worker.superseded", task_id=claim.task_id, worker_id=claim.worker_id)
    try:
        async with sessionmaker() as session:
            session.add(_event(claim, "worker.superseded"))
            await release_lease(session, task_id=claim.task_id, worker_id=claim.worker_id)
            await session.commit()
    except Exception as exc:
        log.warning("worker.release_failed", task_id=claim.task_id, error=type(exc).__name__)
    return RunResult(claim.task_id, Outcome.SUPERSEDED)


async def _lease_lost(sessionmaker: Sessionmaker, claim: Claim) -> RunResult:
    """Someone else may own the task now: record it, touch nothing else."""
    log.warning("worker.lease_lost", task_id=claim.task_id, worker_id=claim.worker_id)
    try:
        async with sessionmaker() as session:
            session.add(_event(claim, "worker.lease_lost"))
            await session.commit()
    except Exception as exc:
        log.warning("worker.event_failed", task_id=claim.task_id, error=type(exc).__name__)
    return RunResult(claim.task_id, Outcome.LEASE_LOST)


async def _record_failure(
    sessionmaker: Sessionmaker, claim: Claim, exc: Exception, phase: Phase, deps: WorkerDeps, clock: Clock
) -> RunResult:
    """Write the failure bookkeeping in a fresh transaction (the step's has rolled back).

    Never raises an Exception: if the bookkeeping itself fails (e.g. the DB connection dropped),
    log it with the traceback and report BOOKKEEPING_FAILED.

    The lease is deliberately NOT released then. ``attempts`` / ``not_before`` were not written, so
    a released task would be claimable at once; a deterministic bookkeeping failure (say a
    constraint error) does not stop claiming, so that is a hot loop re-running LLM calls at full
    cost. Letting the lease expire gives a natural backoff of ``worker_lease_seconds``.
    """
    try:
        return await _write_failure(sessionmaker, claim, exc, phase, deps, clock)
    except StaleDataError:
        return await _superseded(sessionmaker, claim)
    except Exception:
        log.exception("worker.bookkeeping_failed", task_id=claim.task_id, worker_id=claim.worker_id)
        return RunResult(claim.task_id, Outcome.BOOKKEEPING_FAILED, describe_error(exc))


async def _write_failure(
    sessionmaker: Sessionmaker, claim: Claim, exc: Exception, phase: Phase, deps: WorkerDeps, clock: Clock
) -> RunResult:
    settings = deps.settings
    now = as_utc(clock())
    failure = classify_failure(exc, phase=phase, now=now.timestamp())
    if failure.unexpected:
        # Full traceback to the logs; the DB only ever gets the redacted, truncated description.
        log.error("worker.step_exception", task_id=claim.task_id, phase=phase, exc_info=exc)
    async with sessionmaker() as session:
        try:
            task = _check_claim(await session.get(Task, claim.task_id, populate_existing=True), claim)
        except TaskSuperseded:
            return await _superseded(sessionmaker, claim)
        except _LeaseLost:
            return await _lease_lost(sessionmaker, claim)

        task.last_error = failure.error
        result: RunResult
        if failure.kind == "app":
            pause = settings.worker_app_pause_seconds
            task.not_before = now + timedelta(seconds=pause)
            record_event(session, task, "worker.app_auth_failed", {"error": failure.error, "phase": phase})
            log.critical(
                "worker.app_auth_failed",
                task_id=claim.task_id,
                error=failure.error,
                pause_seconds=pause,
                worker_id=claim.worker_id,
            )
            result = RunResult(claim.task_id, Outcome.APP_PAUSED, failure.error, task.not_before, pause)
        elif failure.kind == "fatal":
            # A safety check failed (e.g. a credential in a clone's config, a tampered download):
            # never retried, and not BLOCKED either (a re-trigger must start fresh, ADR-0010).
            record_event(session, task, "step.fatal", {"error": failure.error, "phase": phase})
            await transition(
                session, task, TaskState.FAILED, f"{claim.state.value} step failed a safety check: {failure.error}"
            )
            task.last_error = failure.error
            log.error("worker.step_fatal", task_id=claim.task_id, error=failure.error)
            result = RunResult(claim.task_id, Outcome.FAILED, failure.error)
        elif failure.kind == "permanent":
            # transition() resets attempts/not_before, so a human re-trigger (ADR-0010) starts
            # with a clean retry budget. Keep the error on the row for whoever unblocks it.
            record_event(session, task, "step.blocked", {"error": failure.error, "phase": phase})
            await transition(session, task, TaskState.BLOCKED, f"{claim.state.value} step failed: {failure.error}")
            task.last_error = failure.error
            log.warning("worker.step_blocked", task_id=claim.task_id, error=failure.error)
            result = RunResult(claim.task_id, Outcome.BLOCKED, failure.error)
        else:
            task.attempts += 1
            payload = {"error": failure.error, "phase": phase, "attempts": task.attempts}
            if task.attempts >= settings.worker_max_attempts:
                final_attempts = task.attempts
                record_event(session, task, "step.failed", payload)
                await transition(
                    session,
                    task,
                    TaskState.FAILED,
                    f"{claim.state.value} step failed {final_attempts} times: {failure.error}",
                )
                # transition() resets the bookkeeping; the FAILED row keeps the final count.
                task.attempts = final_attempts
                task.last_error = failure.error
                log.error("worker.step_failed", task_id=claim.task_id, attempts=task.attempts, error=failure.error)
                result = RunResult(claim.task_id, Outcome.FAILED, failure.error)
            else:
                delay = retry_delay_seconds(
                    task.attempts,
                    base=settings.worker_backoff_base_seconds,
                    cap=settings.worker_backoff_cap_seconds,
                    retry_after=failure.retry_after,
                )
                task.not_before = now + timedelta(seconds=delay)
                record_event(
                    session,
                    task,
                    "step.retry",
                    payload | {"retry_after": failure.retry_after, "not_before": task.not_before.isoformat()},
                )
                log.warning("worker.step_retry", task_id=claim.task_id, attempts=task.attempts, delay_seconds=delay)
                result = RunResult(claim.task_id, Outcome.RETRY, failure.error, task.not_before)

        await session.flush()  # version check: StaleDataError if a webhook got there first
        await release_lease(session, task_id=claim.task_id, worker_id=claim.worker_id)
        await session.commit()
        return result
