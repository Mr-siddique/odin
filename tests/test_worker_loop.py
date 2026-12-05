"""Chunk 3c: the worker process loop, shutdown and CLI wiring (ADR-0012).

No real signals and no real waits for polls or pauses: the clock and sleep are injected, and
shutdown is requested directly. File-backed SQLite with NullPool, like the other worker tests.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from structlog.testing import capture_logs

import odin.worker.loop as loop_mod
from odin.config import Settings
from odin.db.models import Base, Clarification, Repository, Task
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway
from odin.services.tasks import transition
from odin.worker import Claim, Outcome, RunResult, Step, StepContext, Worker, WorkerDeps, make_worker_id
from odin.worker.cli import check_clock, clock_skew_seconds, max_clock_skew_seconds, serve, worker_steps
from tests.test_intake_and_context import SUFFICIENT, ScriptedValidator

T0 = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
LEASE = 300.0
STATE = TaskState.VALIDATING_CONTEXT


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        github_webhook_secret=SecretStr("s"),
        worker_lease_seconds=LEASE,
        worker_poll_seconds=0.01,
        worker_concurrency=2,
        worker_shutdown_grace_seconds=0.05,
        worker_reminder_interval_seconds=60,
        worker_app_pause_seconds=300,
    )


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'loop.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def seed(sm: async_sessionmaker[AsyncSession], n: int, state: TaskState = STATE, **cols: Any) -> list[int]:
    async with sm() as s:
        repo = Repository(full_name="acme/shop", trigger_label="agent", installation_id=7)
        s.add(repo)
        await s.flush()
        tasks = [Task(repository_id=repo.id, issue_number=i + 1, state=state, **cols) for i in range(n)]
        s.add_all(tasks)
        await s.commit()
        return [t.id for t in tasks]


async def load_all(sm: async_sessionmaker[AsyncSession]) -> list[Task]:
    async with sm() as s:
        return list((await s.execute(select(Task).order_by(Task.id))).scalars())


async def until(cond: Callable[[], Awaitable[bool]] | Callable[[], bool]) -> None:
    deadline = asyncio.get_running_loop().time() + 3.0
    while True:
        value = cond()
        if isinstance(value, Awaitable):
            value = await value
        if value:
            return
        assert asyncio.get_running_loop().time() < deadline, "condition not reached in time"
        await asyncio.sleep(0.005)


def finish_step(gate: asyncio.Event | None = None, running: list[int] | None = None) -> dict[TaskState, Step]:
    """A step (no GitHub) that optionally waits on ``gate``, then moves the task to READY_TO_START."""
    peak = running if running is not None else [0, 0]  # [current, max]

    async def run(session: AsyncSession, task: Task, ctx: StepContext) -> None:
        peak[0] += 1
        peak[1] = max(peak[1], peak[0])
        try:
            if gate is not None:
                await gate.wait()
            await transition(session, task, TaskState.READY_TO_START, "test step done")
        finally:
            peak[0] -= 1

    return {STATE: Step(run, needs_github=False)}


class FakeTime:
    """Injected clock + sleep: sleeping advances the clock instantly (and yields)."""

    def __init__(self) -> None:
        self.now = T0
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[], None] | None = None

    def clock(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
        if self.on_sleep is not None:
            self.on_sleep()
        await asyncio.sleep(0.001)


# --- registry -------------------------------------------------------------------------------------


def test_step_registry_excludes_validating_context_without_validator(settings: Settings) -> None:
    async def resolver(session: AsyncSession, repo: Repository) -> GitHubGateway:
        raise AssertionError

    with capture_logs() as logs:
        steps = worker_steps(WorkerDeps(settings=settings, github=resolver))
    assert TaskState.VALIDATING_CONTEXT not in steps
    # Without developer dependencies the sandbox steps are dropped too (ADR-0017, ADR-0018, ADR-0019).
    assert steps == {}
    assert [e.get("state") for e in logs if e["event"] == "worker.step_disabled"] == [
        "VALIDATING_CONTEXT",
        "READY_TO_START",
        "IMPLEMENTING",
        "FIXING",
        "QA_IN_PROGRESS",
        "REVIEW_IN_PROGRESS",
        "APPROVED",
    ]

    with_validator = worker_steps(
        WorkerDeps(settings=settings, github=resolver, context_validator=ScriptedValidator(SUFFICIENT))
    )
    assert TaskState.VALIDATING_CONTEXT in with_validator
    # A step that needs GitHub is never registered without a resolver.
    assert worker_steps(WorkerDeps(settings=settings, context_validator=ScriptedValidator(SUFFICIENT))) == {}


def test_worker_id_is_host_pid_random() -> None:
    a, b = make_worker_id(), make_worker_id()
    assert a != b
    host, pid, rand = a.split(":")
    assert host and pid == str(os.getpid()) and len(rand) == 8


# --- concurrency ----------------------------------------------------------------------------------


async def test_concurrency_limit_respected_and_no_claim_without_a_free_slot(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await seed(sm, 5)
    gate = asyncio.Event()
    running = [0, 0]
    worker = Worker(sm, WorkerDeps(settings=settings), finish_step(gate, running), worker_id="w1")
    runner = asyncio.create_task(worker.run())

    await until(lambda: running[0] == 2)
    await asyncio.sleep(0.05)  # several poll intervals: still no third claim
    leased = [t for t in await load_all(sm) if t.lease_owner is not None]
    assert len(leased) == 2, "a task is claimed only when a slot is free"
    assert running == [2, 2]

    gate.set()

    async def all_done() -> bool:
        return all(t.state is TaskState.READY_TO_START for t in await load_all(sm))

    await until(all_done)
    worker.request_shutdown()
    await asyncio.wait_for(runner, 2)
    assert running[1] == 2
    assert all(t.lease_owner is None for t in await load_all(sm))


# --- resilience -----------------------------------------------------------------------------------


async def test_loop_survives_exceptions_from_claim_and_run(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = await seed(sm, 2)
    real_claim, real_run = loop_mod.claim_next, loop_mod.run_claimed
    calls = {"claim": 0, "run": 0}

    async def flaky_claim(*args: Any, **kwargs: Any) -> Claim | None:
        calls["claim"] += 1
        if calls["claim"] == 1:
            raise RuntimeError("db blip")
        return await real_claim(*args, **kwargs)

    async def flaky_run(*args: Any, **kwargs: Any) -> RunResult:
        calls["run"] += 1
        if calls["run"] == 1:
            raise RuntimeError("bug in run_claimed")
        return await real_run(*args, **kwargs)

    monkeypatch.setattr(loop_mod, "claim_next", flaky_claim)
    monkeypatch.setattr(loop_mod, "run_claimed", flaky_run)
    fake = FakeTime()
    deps = WorkerDeps(settings=settings)
    worker = Worker(sm, deps, finish_step(), worker_id="w1", clock=fake.clock, sleep=fake.sleep)

    async def second_done() -> bool:
        return (await load_all(sm))[1].state is TaskState.READY_TO_START

    with capture_logs() as logs:
        runner = asyncio.create_task(worker.run())
        await until(second_done)
        worker.request_shutdown()
        await asyncio.wait_for(runner, 2)

    events = [e["event"] for e in logs]
    assert "worker.loop_error" in events and "worker.run_crashed" in events
    assert loop_mod.ERROR_BACKOFF_SECONDS in fake.sleeps, "backs off after a loop error"
    tasks = await load_all(sm)
    assert tasks[0].id == first and tasks[0].state is STATE  # crashed run: lease left to expire
    assert tasks[1].id == second


async def test_app_paused_stops_claiming_for_pause_seconds(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(sm, 2)
    settings = settings.model_copy(update={"worker_concurrency": 1})
    fake = FakeTime()
    claims: list[datetime] = []
    real_claim = loop_mod.claim_next

    async def recording_claim(*args: Any, **kwargs: Any) -> Claim | None:
        claim = await real_claim(*args, **kwargs)
        if claim is not None:
            claims.append(kwargs["now"])
        return claim

    async def paused_run(sm_: Any, claim: Claim, *args: Any, **kwargs: Any) -> RunResult:
        if len(claims) == 1:
            return RunResult(claim.task_id, Outcome.APP_PAUSED, "401", pause_seconds=300)
        return RunResult(claim.task_id, Outcome.SUCCEEDED)

    monkeypatch.setattr(loop_mod, "claim_next", recording_claim)
    monkeypatch.setattr(loop_mod, "run_claimed", paused_run)
    deps = WorkerDeps(settings=settings)
    worker = Worker(sm, deps, finish_step(), worker_id="w1", clock=fake.clock, sleep=fake.sleep)
    fake.on_sleep = lambda: worker.request_shutdown() if len(claims) >= 2 else None

    with capture_logs() as logs:
        await asyncio.wait_for(worker.run(), 2)

    assert claims[0] == T0
    assert claims[1] == T0 + timedelta(seconds=300), "no claim during the pause, claiming resumes after it"
    assert 300 in fake.sleeps
    paused = [e for e in logs if e["event"] == "worker.paused"]
    assert len(paused) == 1 and paused[0]["pause_seconds"] == 300


# --- shutdown -------------------------------------------------------------------------------------


async def test_shutdown_lets_in_flight_step_finish_within_grace(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await seed(sm, 1)
    settings = settings.model_copy(update={"worker_shutdown_grace_seconds": 2.0})
    gate = asyncio.Event()
    running = [0, 0]
    worker = Worker(sm, WorkerDeps(settings=settings), finish_step(gate, running), worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await until(lambda: running[0] == 1)

    worker.request_shutdown()
    await asyncio.sleep(0.02)
    assert not runner.done(), "waits for the in-flight step"
    gate.set()
    await asyncio.wait_for(runner, 2)
    [task] = await load_all(sm)
    assert task.state is TaskState.READY_TO_START and task.lease_owner is None


async def test_shutdown_cancels_after_grace_and_releases_lease(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await seed(sm, 1)
    never = asyncio.Event()
    running = [0, 0]
    worker = Worker(sm, WorkerDeps(settings=settings), finish_step(never, running), worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await until(lambda: running[0] == 1)
    assert (await load_all(sm))[0].lease_owner == "w1"

    with capture_logs() as logs:
        worker.request_shutdown()
        await asyncio.wait_for(runner, 2)  # grace is 0.05s

    assert running[0] == 0, "the step was cancelled"
    [task] = await load_all(sm)
    assert task.state is STATE, "nothing committed"
    assert task.lease_owner is None and task.lease_expires_at is None, "lease released on cancellation"
    assert "worker.cancelling" in [e["event"] for e in logs]


async def test_cancelling_run_cancels_in_flight_at_once_and_releases_lease(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The forced path (second signal cancels the main task): no grace period."""
    await seed(sm, 1)
    settings = settings.model_copy(update={"worker_shutdown_grace_seconds": 60})
    running = [0, 0]
    worker = Worker(sm, WorkerDeps(settings=settings), finish_step(asyncio.Event(), running), worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await until(lambda: running[0] == 1)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, 2)
    [task] = await load_all(sm)
    assert task.lease_owner is None


# --- reminders in the loop ------------------------------------------------------------------------


async def test_loop_runs_reminder_job_with_no_steps_registered(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed(
        sm, 1, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0 - timedelta(minutes=1), reminders_sent=0
    )
    posted: list[str] = []

    class Gh:
        async def list_issue_comments(self, repo_full_name: str, number: int, *, since: Any = None) -> list[Any]:
            return []

        async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
            posted.append(body)
            return 1

    async def resolver(session: AsyncSession, repo: Repository) -> Any:
        return Gh()

    fake = FakeTime()
    deps = WorkerDeps(settings=settings, github=resolver)
    worker = Worker(sm, deps, worker_steps(deps), worker_id="w1", clock=fake.clock, sleep=fake.sleep)
    fake.on_sleep = lambda: worker.request_shutdown() if posted else None
    await asyncio.wait_for(worker.run(), 2)

    assert len(posted) == 1
    async with sm() as s:
        assert (await s.execute(select(Clarification.task_id))).scalars().all() == [task_id]


# --- clock skew & CLI -----------------------------------------------------------------------------


async def test_clock_skew_check(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    engine = sm.kw["bind"]
    now = datetime.now(UTC)
    assert abs(await clock_skew_seconds(engine, now)) < 2
    assert abs(await clock_skew_seconds(engine, now + timedelta(seconds=100)) - 100) < 2
    limit = max_clock_skew_seconds(settings)
    assert limit == LEASE / 6
    assert await check_clock(engine, settings, now)
    assert not await check_clock(engine, settings, now + timedelta(seconds=limit + 5))


async def test_serve_fails_fast_without_github_app(settings: Settings) -> None:
    unconfigured = settings.model_copy(update={"github_app_id": "", "github_app_client_id": ""})
    with capture_logs() as logs:
        code = await serve(unconfigured, install_signal_handlers=False)
    assert code == 2
    [event] = [e for e in logs if e["event"] == "worker.github_app_not_configured"]
    assert "ODIN_GITHUB_APP" in event["error"]


async def test_serve_runs_and_shuts_down_cleanly(tmp_path: Path, settings: Settings) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "app.pem"
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    db = tmp_path / "serve.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    configured = settings.model_copy(
        update={
            "database_url": f"sqlite+aiosqlite:///{db}",
            "github_app_id": "12345",
            "github_app_private_key_path": str(pem),
            "anthropic_api_key": SecretStr(""),
        }
    )
    seen: list[Worker] = []

    def stop_soon(worker: Worker) -> None:
        seen.append(worker)
        asyncio.get_running_loop().call_later(0.05, worker.request_shutdown)

    with capture_logs() as logs:
        code = await asyncio.wait_for(serve(configured, install_signal_handlers=False, on_worker=stop_soon), 5)
    assert code == 0 and len(seen) == 1
    events = [e["event"] for e in logs]
    assert "worker.step_disabled" in events  # no ContextValidator yet
    assert events.index("worker.started") < events.index("worker.stopped")


async def test_clock_skew_excludes_slow_connection_setup(tmp_path: Path) -> None:
    """L3: the worker clock is read around the query, after connecting, so a slow connect is not
    mistaken for skew (SQLite's CURRENT_TIMESTAMP truncates to the second, hence < 1.5)."""
    import time

    from sqlalchemy import event

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'slow.db'}", poolclass=NullPool)
    event.listen(engine.sync_engine, "connect", lambda *a: time.sleep(2.0))
    try:
        assert abs(await clock_skew_seconds(engine)) < 1.5
    finally:
        await engine.dispose()


# --- process exit with abandoned steps (M1) ------------------------------------------------------


class _HardExit(Exception):
    pass


def _run_main(monkeypatch: pytest.MonkeyPatch, settings: Settings, abandoned: int, code: int) -> list[int]:
    from odin.worker import cli

    exits: list[int] = []

    class FakeWorker:
        def __init__(self) -> None:
            self.abandoned = 0

    async def fake_serve(settings: Settings, *, on_worker: Callable[[Any], None], **kw: Any) -> int:
        worker = FakeWorker()
        on_worker(worker)
        worker.abandoned = abandoned  # as Worker._cancel sets it when a step ignored cancellation
        return code

    def fake_exit(status: int) -> None:
        exits.append(status)
        raise _HardExit

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "configure_logging", lambda level: None)
    monkeypatch.setattr(cli, "serve", fake_serve)
    monkeypatch.setattr(cli.os, "_exit", fake_exit)
    with pytest.raises((_HardExit, SystemExit)) as raised:
        cli.main()
    if isinstance(raised.value, SystemExit):
        assert raised.value.code == code
    return exits


def test_main_hard_exits_when_the_worker_abandoned_a_step(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    """asyncio's own shutdown would wait forever for a task that ignores cancellation, so main()
    flushes the logs and calls os._exit before the event loop closes."""
    assert _run_main(monkeypatch, settings, abandoned=1, code=0) == [1]


def test_main_exits_normally_when_nothing_was_abandoned(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    assert _run_main(monkeypatch, settings, abandoned=0, code=0) == []


async def test_worker_reports_abandoned_steps(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    await seed(sm, 1)
    started, release = asyncio.Event(), asyncio.Event()

    async def stubborn(session: AsyncSession, task: Task, ctx: StepContext) -> None:
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    worker = Worker(sm, WorkerDeps(settings=settings), {STATE: Step(stubborn, needs_github=False)}, worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await asyncio.wait_for(started.wait(), 2)
    with capture_logs() as logs:
        worker.request_shutdown()
        await asyncio.wait_for(runner, 2)
    try:
        assert worker.abandoned == 1
        assert "worker.cancel_timed_out" in [e["event"] for e in logs if e["log_level"] == "error"]
    finally:
        release.set()
        await asyncio.gather(*worker._inflight, return_exceptions=True)
