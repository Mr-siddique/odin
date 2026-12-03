"""QA (chunk 3c): adversarial tests for the worker loop, shutdown and the reminder job.

Tests marked ``xfail(strict=True)`` reproduce open findings; they flip to XPASS (and fail the
run) once fixed, so the marker must be removed with the fix.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from structlog.testing import capture_logs

import odin.worker.loop as loop_mod
import odin.worker.reminders as reminder_job
from odin.config import Settings
from odin.db.models import Base, Clarification, Repository, Task
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway
from odin.orchestrator.reminders import claim_reminder, schedule_reminders
from odin.services.tasks import transition
from odin.worker import Step, StepContext, Worker, WorkerDeps, run_reminders
from odin.worker.cli import check_clock, clock_skew_seconds
from tests.test_worker_reminders import Poster, http_error

T0 = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
DELAYS = (24, 48, 96)
STATE = TaskState.VALIDATING_CONTEXT
PG_URL = os.environ.get("ODIN_TEST_POSTGRES_URL", "")


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = dict(
        database_url="sqlite+aiosqlite://",
        github_webhook_secret=SecretStr("s"),
        worker_lease_seconds=300,
        worker_poll_seconds=0.01,
        worker_concurrency=2,
        worker_shutdown_grace_seconds=0.05,
        worker_reminder_interval_seconds=60,
        worker_app_pause_seconds=300,
        worker_backoff_base_seconds=30,
        worker_backoff_cap_seconds=3600,
        clarification_reminder_delays_hours=DELAYS,
    )
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def settings() -> Settings:
    return _settings()


async def _make_sqlite(tmp_path: Path) -> async_sessionmaker[AsyncSession]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'qa.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    maker = await _make_sqlite(tmp_path)
    yield maker
    await maker.kw["bind"].dispose()


async def seed(sm: async_sessionmaker[AsyncSession], n: int = 1, state: TaskState = STATE, **cols: Any) -> list[int]:
    async with sm() as s:
        repo = Repository(full_name="acme/shop", trigger_label="agent", installation_id=7)
        s.add(repo)
        await s.flush()
        tasks = [
            Task(
                repository_id=repo.id,
                issue_number=i + 1,
                issue_url=f"https://github.com/acme/shop/issues/{i + 1}",
                state=state,
                **cols,
            )
            for i in range(n)
        ]
        s.add_all(tasks)
        await s.flush()
        for t in tasks:
            s.add(Clarification(task_id=t.id, kind="question", github_comment_id=500 + t.id, body="q?"))
        await s.commit()
        return [t.id for t in tasks]


async def load(sm: async_sessionmaker[AsyncSession], task_id: int) -> Task:
    async with sm() as s:
        return (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()


def deps_for(settings: Settings, gh: Any) -> WorkerDeps:
    async def resolver(session: AsyncSession, repo: Repository) -> GitHubGateway:
        result: GitHubGateway = gh
        return result

    return WorkerDeps(settings=settings, github=resolver)


async def until(cond: Any) -> None:
    deadline = asyncio.get_running_loop().time() + 3.0
    while True:
        v = cond()
        if asyncio.iscoroutine(v):
            v = await v
        if v:
            return
        assert asyncio.get_running_loop().time() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


async def reply_then_new_question(sm: async_sessionmaker[AsyncSession], task_id: int, at: datetime) -> None:
    """A trusted reply (webhook) then the context step re-asking (new series), via the ORM."""
    async with sm() as s:
        task = await s.get(Task, task_id)
        assert task is not None
        await transition(s, task, TaskState.VALIDATING_CONTEXT, "reply")
        await s.commit()
    async with sm() as s:
        task = await s.get(Task, task_id)
        assert task is not None
        s.add(Clarification(task_id=task_id, kind="question", github_comment_id=777, body="q2?"))
        await transition(s, task, TaskState.WAITING_FOR_CONTEXT, "clarification requested")
        schedule_reminders(task, at, DELAYS)
        await s.commit()


# --- cadence: 1d / 2d / 4d, max 3, restart --------------------------------------------------------


async def test_series_is_1d_2d_4d_and_ends_after_third(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)
    gh = Poster()
    deps = deps_for(settings, gh)
    t = T0
    for n, gap in [(1, 48), (2, 96), (3, None)]:
        assert (await run_reminders(sm, deps, t - timedelta(seconds=1))).sent == 0, "not early"
        assert (await run_reminders(sm, deps, t)).sent == 1
        assert f"({n}/3)" in gh.posted[-1][1]
        task = await load(sm, tid)
        assert task.reminders_sent == n and task.version == 1
        if gap is None:
            assert task.next_reminder_at is None
        else:
            assert task.next_reminder_at is not None
            assert task.next_reminder_at.replace(tzinfo=UTC) == t + timedelta(hours=gap)
            t = t + timedelta(hours=gap)
    assert (await run_reminders(sm, deps, t + timedelta(days=365))).sent == 0
    assert len(gh.posted) == 3


async def test_transient_failure_on_third_then_retry_still_ends_series(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=2)
    # A pre-send failure (connection refused): provably not posted, so handed back.
    await run_reminders(sm, deps_for(settings, Poster(error=httpx.ConnectError("refused"))), T0)
    task = await load(sm, tid)
    assert task.reminders_sent == 2 and task.next_reminder_at is not None
    gh = Poster()
    assert (await run_reminders(sm, deps_for(settings, gh), T0 + timedelta(seconds=30))).sent == 1
    assert "(3/3)" in gh.posted[0][1]
    task = await load(sm, tid)
    assert task.reminders_sent == 3 and task.next_reminder_at is None


async def test_new_clarification_after_reply_restarts_at_1_of_3_linking_new_question(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=2)
    gh = Poster()
    assert (await run_reminders(sm, deps_for(settings, gh), T0)).sent == 1  # 3/3, series over
    await reply_then_new_question(sm, tid, T0 + timedelta(hours=1))
    task = await load(sm, tid)
    assert task.reminders_sent == 0
    due = T0 + timedelta(hours=25)
    assert (await run_reminders(sm, deps_for(settings, gh), due)).sent == 1
    assert "(1/3)" in gh.posted[-1][1] and "issuecomment-777" in gh.posted[-1][1]


async def test_permanent_failure_then_new_clarification_restarts(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)
    await run_reminders(sm, deps_for(settings, Poster(error=http_error(404))), T0)
    assert (await load(sm, tid)).next_reminder_at is None
    await reply_then_new_question(sm, tid, T0)
    gh = Poster()
    assert (await run_reminders(sm, deps_for(settings, gh), T0 + timedelta(hours=24))).sent == 1


# --- races ----------------------------------------------------------------------------------------


async def test_stale_claim_from_old_series_does_not_post_in_new_series(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Worker A claims reminder 1 of series 1 and stalls before its re-check. A reply + a new
    clarification start series 2; a day later worker B posts series-2 reminder 1. When A resumes,
    ``reminder_still_wanted`` only checks (state, reminders_sent == n), which match again."""
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)
    async with sm() as s:
        stale = await claim_reminder(s, tid, T0, DELAYS)
        await s.commit()
    assert stale is not None and stale.n == 1
    await reply_then_new_question(sm, tid, T0 + timedelta(minutes=5))
    gh_b = Poster()
    assert (await run_reminders(sm, deps_for(settings, gh_b), T0 + timedelta(days=1, minutes=5))).sent == 1

    gh_a = Poster()
    posted, _ = await reminder_job._deliver(sm, deps_for(settings, gh_a), stale, T0)
    assert posted == 0 and gh_a.posted == [], "A's old-series claim must not post a second (1/3)"


async def test_release_racing_a_reply_leaves_no_schedule_on_a_non_waiting_task(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The 3rd reminder's claim sets next_reminder_at = NULL. A reply webhook loads the task then
    (sees NULL). The POST fails transiently and release_reminder writes next_reminder_at = retry_at.
    The webhook's transition sets next_reminder_at = None, which equals the loaded value, so the ORM
    writes nothing: a VALIDATING task keeps a live schedule and reminders_sent = 2."""
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=2)
    async with sm() as s:
        claim = await claim_reminder(s, tid, T0, DELAYS)
        await s.commit()
    assert claim is not None and claim.n == 3
    async with sm() as webhook:
        task = await webhook.get(Task, tid)
        assert task is not None and task.next_reminder_at is None
        await webhook.commit()
        # The reminder POST is rate limited (rejected, so provably not posted): hand it back.
        await reminder_job._failed(sm, deps_for(settings, None), claim, http_error(429), T0)
        await transition(webhook, task, TaskState.VALIDATING_CONTEXT, "trusted reply")
        await webhook.commit()
    task = await load(sm, tid)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert task.next_reminder_at is None, f"stale schedule left on a non-waiting task: {task.next_reminder_at}"


async def test_transition_clears_reminder_retry_count_written_after_the_webhook_loaded(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Review N1: a webhook loads the waiting task (attempts = 0), then a rejected reminder POST
    counts a retry (attempts = 1) via a Core UPDATE. The webhook's transition must still give the
    next state a fresh retry budget, not inherit the reminder's failures."""
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)
    async with sm() as s:
        claim = await claim_reminder(s, tid, T0, DELAYS)
        await s.commit()
    assert claim is not None
    async with sm() as webhook:
        task = await webhook.get(Task, tid)
        assert task is not None and task.attempts == 0
        await webhook.commit()
        await reminder_job._failed(sm, deps_for(settings, None), claim, http_error(429), T0)
        assert (await load(sm, tid)).attempts == 1
        await transition(webhook, task, TaskState.VALIDATING_CONTEXT, "trusted reply")
        await webhook.commit()
    task = await load(sm, tid)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert (task.attempts, task.last_error, task.not_before) == (0, None, None)


async def test_reply_during_post_is_the_documented_residual_window(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """ADR-0008 documents this: a reply landing during the POST itself is followed by the reminder.
    Assert it stays bounded to exactly that one reminder and the task still moves on."""
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)

    class ReplyDuringPost(Poster):
        async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
            async with sm() as s:
                task = await s.get(Task, tid)
                assert task is not None
                await transition(s, task, TaskState.VALIDATING_CONTEXT, "reply")
                await s.commit()
            return await super().create_issue_comment(repo_full_name, number, body)

    gh = ReplyDuringPost()
    assert (await run_reminders(sm, deps_for(settings, gh), T0)).sent == 1
    task = await load(sm, tid)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.version == 2
    assert (await run_reminders(sm, deps_for(settings, Poster()), T0 + timedelta(days=30))).sent == 0


async def test_webhook_loaded_before_claim_commits_after_without_stale_data(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Same as the dev's test but the webhook holds its session open across claim+release (retry)."""
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)
    async with sm() as webhook:
        task = await webhook.get(Task, tid)
        assert task is not None
        await webhook.commit()
        await run_reminders(sm, deps_for(settings, Poster(error=http_error(502))), T0)  # claim+release
        await transition(webhook, task, TaskState.VALIDATING_CONTEXT, "reply")
        await webhook.commit()
    task = await load(sm, tid)
    assert task.version == 2 and task.state is TaskState.VALIDATING_CONTEXT


# --- loop: reminder job resilience, shutdown, pause ---------------------------------------------


async def test_reminder_job_crash_does_not_stop_the_loop_and_next_tick_runs(
    sm: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(worker_reminder_interval_seconds=0.02)
    calls = {"n": 0}

    async def flaky(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db blip in reminder job")
        return reminder_job.ReminderTickResult()

    monkeypatch.setattr(loop_mod, "run_reminders", flaky)
    worker = Worker(sm, deps_for(settings, Poster()), {}, worker_id="w1")
    with capture_logs() as logs:
        runner = asyncio.create_task(worker.run())
        await until(lambda: calls["n"] >= 3)
        worker.request_shutdown()
        await asyncio.wait_for(runner, 2)
    assert "worker.reminders_crashed" in [e["event"] for e in logs]


async def test_reminder_tick_in_flight_at_shutdown_is_cancelled_after_grace(
    sm: async_sessionmaker[AsyncSession],
) -> None:
    settings = _settings(worker_shutdown_grace_seconds=0.05)
    [tid] = await seed(sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)
    entered = asyncio.Event()

    class Hang(Poster):
        async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
            entered.set()
            await asyncio.Event().wait()
            return 1

    worker = Worker(sm, deps_for(settings, Hang()), {}, worker_id="w1", clock=lambda: T0 + timedelta(seconds=1))
    runner = asyncio.create_task(worker.run())
    await asyncio.wait_for(entered.wait(), 2)
    worker.request_shutdown()
    await asyncio.wait_for(runner, 2)
    task = await load(sm, tid)
    # At most once: the claim stays advanced, nothing recorded, nothing will be re-sent.
    assert task.reminders_sent == 1 and task.version == 1


async def test_shutdown_during_long_pause_returns_promptly(
    sm: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(worker_app_pause_seconds=3600)
    await seed(sm, 1)

    async def paused_run(sm_: Any, claim: Any, *a: Any, **k: Any) -> Any:
        from odin.worker import Outcome, RunResult

        return RunResult(claim.task_id, Outcome.APP_PAUSED, "401", pause_seconds=3600)

    monkeypatch.setattr(loop_mod, "run_claimed", paused_run)

    async def noop(session: AsyncSession, task: Task, ctx: StepContext) -> None:
        return None

    worker = Worker(sm, WorkerDeps(settings=settings), {STATE: Step(noop, needs_github=False)}, worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await until(lambda: worker._paused_until is not None)
    worker.request_shutdown()
    await asyncio.wait_for(runner, 1)


async def test_idle_loop_does_not_busy_spin_when_claim_keeps_failing(
    sm: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    async def broken(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        raise RuntimeError("db down")

    monkeypatch.setattr(loop_mod, "claim_next", broken)
    monkeypatch.setattr(loop_mod, "ERROR_BACKOFF_SECONDS", 0.05)

    async def noop(session: AsyncSession, task: Task, ctx: StepContext) -> None:
        return None

    worker = Worker(sm, WorkerDeps(settings=_settings()), {STATE: Step(noop, needs_github=False)}, worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await asyncio.sleep(0.3)
    worker.request_shutdown()
    await asyncio.wait_for(runner, 2)
    assert calls["n"] <= 8, f"claim attempted {calls['n']} times in 0.3s with a 0.05s backoff"


@pytest.mark.parametrize(
    "bad",
    [
        {"worker_poll_seconds": 0},  # idle loop would hammer the DB
        {"worker_shutdown_grace_seconds": -1},  # asyncio.wait(timeout<0)
        {"worker_reminder_interval_seconds": 0},
        {"worker_lease_seconds": 0},
        {"worker_concurrency": 0},
        {"worker_max_attempts": 0},
        {"worker_backoff_base_seconds": 0},
        {"worker_backoff_cap_seconds": -5},
        {"worker_app_pause_seconds": 0},
    ],
)
def test_settings_reject_values_that_make_the_loop_spin_or_never_drain(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _settings(**bad)
    assert _settings(worker_shutdown_grace_seconds=0).worker_shutdown_grace_seconds == 0


async def test_second_signal_during_drain_cancels_in_flight_and_releases_lease(
    sm: async_sessionmaker[AsyncSession],
) -> None:
    """ADR-0012: 'A second signal cancels the main task: in-flight steps are cancelled at once
    (leases still released).' The second signal nearly always arrives while run() is in _drain()
    (the loop exits right after the first), which is outside the CancelledError handler."""
    settings = _settings(worker_shutdown_grace_seconds=60)
    await seed(sm, 1)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def long_step(session: AsyncSession, task: Task, ctx: StepContext) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    worker = Worker(sm, WorkerDeps(settings=settings), {STATE: Step(long_step, needs_github=False)}, worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await asyncio.wait_for(started.wait(), 2)
    worker.request_shutdown()  # first signal
    await asyncio.sleep(0.05)  # run() is now inside _drain()
    runner.cancel()  # second signal → main_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runner, 2)
    leaked = [t for t in worker._inflight if not t.done()]
    try:
        assert cancelled.is_set() and not leaked, f"{len(leaked)} step task(s) still running after run() returned"
        async with sm() as s:
            owner = (await s.execute(select(Task.lease_owner))).scalar_one()
        assert owner is None, "lease still held"
    finally:
        for t in leaked:
            t.cancel()
        await asyncio.gather(*leaked, return_exceptions=True)


async def test_shutdown_is_bounded_even_if_a_step_ignores_cancellation(
    sm: async_sessionmaker[AsyncSession],
) -> None:
    settings = _settings(worker_shutdown_grace_seconds=0.05)
    await seed(sm, 1)
    started = asyncio.Event()
    release = asyncio.Event()

    async def stubborn(session: AsyncSession, task: Task, ctx: StepContext) -> None:
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue  # e.g. a library that catches BaseException and retries

    worker = Worker(sm, WorkerDeps(settings=settings), {STATE: Step(stubborn, needs_github=False)}, worker_id="w1")
    runner = asyncio.create_task(worker.run())
    await asyncio.wait_for(started.wait(), 2)
    worker.request_shutdown()
    try:
        done, _ = await asyncio.wait({runner}, timeout=1.0)
        assert done, "run() still draining 20x past the grace period"
    finally:
        release.set()
        await asyncio.wait_for(runner, 2)


# --- CLI ------------------------------------------------------------------------------------------


@pytest.fixture
def app_key(tmp_path: Path) -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "app.pem"
    pem.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return str(pem)


async def test_serve_unparseable_database_url_does_not_leak_password(app_key: str) -> None:
    """A valid App config, so serve() reaches make_engine with the bad URL."""
    from odin.worker import cli

    settings = _settings(
        database_url="postgresql+asyncpg://odin:Sup3rS3cretPW@localhost:notaport/odin",
        github_app_id="1",
        github_app_private_key_path=app_key,
    )
    with capture_logs() as logs, pytest.raises(ValueError) as raised:
        await cli.serve(settings, install_signal_handlers=False)
    assert "Sup3rS3cretPW" not in str(raised.value) and "Sup3rS3cretPW" not in repr(logs)


async def test_serve_unreachable_database_does_not_leak_password(app_key: str) -> None:
    """Reaches the clock check and the reminder job's DB errors (both log the exception)."""
    from odin.worker import cli

    settings = _settings(
        database_url="postgresql+asyncpg://odin:Sup3rS3cretPW@127.0.0.1:1/odin",
        github_app_id="1",
        github_app_private_key_path=app_key,
    )

    def stop_soon(worker: Worker) -> None:
        asyncio.get_running_loop().call_later(0.3, worker.request_shutdown)

    with capture_logs() as logs:
        code = await asyncio.wait_for(cli.serve(settings, install_signal_handlers=False, on_worker=stop_soon), 10)
    assert code == 0
    events = [e["event"] for e in logs]
    assert "worker.clock_check_failed" in events and "worker.reminders_crashed" in events
    assert "Sup3rS3cretPW" not in repr(logs)


# --- Postgres -------------------------------------------------------------------------------------


@pytest.fixture
async def pg_sm() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    if not PG_URL:
        pytest.skip("set ODIN_TEST_POSTGRES_URL")
    schema = f"odin_qa3c_{uuid.uuid4().hex[:8]}"
    admin = create_async_engine(PG_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        PG_URL, pool_size=12, max_overflow=0, connect_args={"server_settings": {"search_path": schema}}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def test_pg_series_and_naive_vs_aware_now(pg_sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    [tid] = await seed(pg_sm, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)
    gh = Poster()
    # Naive now (as a careless caller might pass) is normalised by run_reminders.
    assert (await run_reminders(pg_sm, deps_for(settings, gh), T0.replace(tzinfo=None))).sent == 1
    # A non-UTC aware now is the same instant.
    ist = T0 + timedelta(hours=48)
    ist = ist.astimezone(__import__("zoneinfo").ZoneInfo("Asia/Kolkata"))
    assert (await run_reminders(pg_sm, deps_for(settings, gh), ist - timedelta(seconds=1))).sent == 0
    assert (await run_reminders(pg_sm, deps_for(settings, gh), ist)).sent == 1
    task = await load(pg_sm, tid)
    assert task.reminders_sent == 2 and task.version == 1


async def test_pg_reply_webhook_racing_many_reminder_runners(
    pg_sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    ids = await seed(pg_sm, 20, state=TaskState.WAITING_FOR_CONTEXT, next_reminder_at=T0, reminders_sent=0)

    async def webhook(tid: int) -> None:
        async with pg_sm() as s:
            task = await s.get(Task, tid)
            assert task is not None
            await asyncio.sleep(0.002)
            await transition(s, task, TaskState.VALIDATING_CONTEXT, "reply")
            await s.commit()  # must never raise StaleDataError

    posters = [Poster() for _ in range(6)]
    await asyncio.gather(
        *(run_reminders(pg_sm, deps_for(settings, p), T0) for p in posters), *(webhook(t) for t in ids[::2])
    )
    posted = [n for p in posters for n, _ in p.posted]
    assert len(posted) == len(set(posted)), "a reminder was posted twice"
    async with pg_sm() as s:
        rows = (await s.execute(select(Task.id, Task.state, Task.version, Task.next_reminder_at))).all()
    for r in rows:
        if r.id in ids[::2]:
            assert r.state is TaskState.VALIDATING_CONTEXT and r.version == 2 and r.next_reminder_at is None
        else:
            assert r.version == 1


async def test_pg_clock_check(pg_sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    engine = pg_sm.kw["bind"]
    now = datetime.now(UTC)
    assert abs(await clock_skew_seconds(engine, now)) < 2
    assert not await check_clock(engine, settings, now + timedelta(seconds=60))
    assert await check_clock(engine, settings, now)
