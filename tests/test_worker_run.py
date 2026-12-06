"""Chunk 3b: running one claimed step (ADR-0012): outcomes, heartbeat interruption, backoff, and
the VALIDATING_CONTEXT step end to end.

Written test-first against ADR-0012, not against the implementation. Every name from
``odin.worker`` is reached through the small adapter below, so a rename is a one-line change.

These tests use a file-backed SQLite database with one connection per session (NullPool). The
in-memory StaticPool fixture shares ONE connection between sessions, so the heartbeat's commit
would also commit the step's pending writes and hide exactly the bugs these tests look for.
"""

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from structlog.testing import capture_logs

from odin.config import Settings
from odin.db.models import Base, Repository, Task, TaskEvent, TaskTransition
from odin.domain.states import TaskState
from odin.github.app_auth import GitHubAppAuth, GitHubAppAuthError
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.services.tasks import record_event, transition
from tests.conftest import DEFAULT_REPO_FILES
from tests.test_intake_and_context import INSUFFICIENT, SUFFICIENT, ScriptedValidator

StepFn = Callable[[AsyncSession, Task, Any], Awaitable[None]]

# --- adapter: the only place that knows odin.worker's names -----------------------------------


def _worker() -> Any:
    import odin.worker as worker  # imported lazily so collection works before the code lands

    return worker


async def claim_next(sm: async_sessionmaker[AsyncSession], *, worker_id: str, now: datetime, lease: float) -> Any:
    async with sm() as s:
        return await _worker().claim_next(s, worker_id=worker_id, states=set(TaskState), now=now, lease_seconds=lease)


class _Deps:
    """WorkerDeps plus the clock the test injects (passed to run_claimed as ``now``)."""

    def __init__(self, deps: Any, clock: Callable[[], datetime]) -> None:
        self.deps = deps
        self.clock = clock


def make_deps(
    settings: Settings,
    *,
    validator: Any = None,
    auth: GitHubAppAuth | None = None,
    http: httpx.AsyncClient | None = None,
    clock: Callable[[], datetime] | None = None,
    github: Any = None,
    heartbeat_seconds: float | None = None,
) -> _Deps:
    w = _worker()
    if github is None and auth is not None and http is not None:
        github = w.app_github_resolver(auth, http)
    deps = w.WorkerDeps(
        settings=settings, github=github, context_validator=validator, heartbeat_seconds=heartbeat_seconds
    )
    return _Deps(deps, clock or (lambda: T0))


def custom_steps(state: TaskState, fn: StepFn) -> Any:
    """A registry with one step that does not need GitHub."""
    return {state: _worker().Step(fn, needs_github=False)}


def github_steps(state: TaskState, fn: StepFn) -> Any:
    """A registry with one step that needs GitHub (resolved before the step runs)."""
    return {state: _worker().Step(fn, needs_github=True)}


def outcome(name: str) -> Any:
    return _worker().Outcome[name]


def runner_module() -> Any:
    import odin.worker.runner as runner

    return runner


def invalid_repo_name(message: str) -> ValueError:
    """The ValueError subclass find_repo_installation raises for a malformed owner/repo."""
    import odin.github.app_auth as app_auth

    exc: ValueError = app_auth.InvalidRepoName(message)
    return exc


def default_steps() -> Any:
    return _worker().default_steps()


async def run_claimed(sm: async_sessionmaker[AsyncSession], claim: Any, steps: Any, deps: _Deps) -> Any:
    return await _worker().run_claimed(sm, claim, steps, deps.deps, deps.clock)


def asks_to_pause(result: Any) -> bool:
    return bool(getattr(result, "pause_seconds", None))


def pause_seconds(result: Any) -> float:
    return float(result.pause_seconds)


# --- fixtures & helpers -----------------------------------------------------------------------

T0 = datetime(2026, 12, 2, 19, 0, 0, tzinfo=UTC)
LEASE = 300.0
BASE, CAP, MAX, PAUSE = 30.0, 3600.0, 8, 300.0
API = "https://api.github.com"
FAKE_TOKEN = "ghs_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        github_webhook_secret=SecretStr("s"),
        api_token=SecretStr("t"),
        github_bot_login="odin-bot",
        worker_lease_seconds=LEASE,
        worker_max_attempts=MAX,
        worker_backoff_base_seconds=BASE,
        worker_backoff_cap_seconds=CAP,
        worker_app_pause_seconds=PAUSE,
    )


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'worker.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def seed(
    sm: async_sessionmaker[AsyncSession],
    *,
    state: TaskState = TaskState.VALIDATING_CONTEXT,
    full_name: str = "acme/shop",
    installation_id: int | None = 7,
    **cols: Any,
) -> int:
    async with sm() as s:
        repo = Repository(full_name=full_name, trigger_label="agent", installation_id=installation_id)
        s.add(repo)
        await s.flush()
        task = Task(repository_id=repo.id, issue_number=7, issue_title="Fix the cart", state=state, **cols)
        s.add(task)
        await s.commit()
        return task.id


async def seed_and_claim(sm: async_sessionmaker[AsyncSession], *, lease: float = LEASE, **kw: Any) -> tuple[int, Any]:
    task_id = await seed(sm, **kw)
    claim = await claim_next(sm, worker_id="w1", now=T0, lease=lease)
    assert claim is not None and claim.task_id == task_id
    return task_id, claim


async def load(sm: async_sessionmaker[AsyncSession], task_id: int) -> Task:
    async with sm() as s:
        return (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()


async def events(sm: async_sessionmaker[AsyncSession], task_id: int) -> list[TaskEvent]:
    async with sm() as s:
        stmt = select(TaskEvent).where(TaskEvent.task_id == task_id).order_by(TaskEvent.id)
        return list((await s.execute(stmt)).scalars())


async def kinds(sm: async_sessionmaker[AsyncSession], task_id: int) -> list[str]:
    return [e.kind for e in await events(sm, task_id)]


async def bump_version(sm: async_sessionmaker[AsyncSession], task_id: int) -> None:
    """What a trusted issue edit does to a task: an ORM change that bumps Task.version."""
    async with sm() as s:
        task = (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()
        task.context_revision += 1
        await s.commit()


def assert_released(task: Task) -> None:
    assert task.lease_owner is None and task.lease_expires_at is None


def raising(exc: BaseException) -> StepFn:
    async def step(session: AsyncSession, task: Task, ctx: Any) -> None:
        task.issue_title = "written by failing step"
        record_event(session, task, "step.marker")
        raise exc

    return step


def http_error(status: int, headers: dict[str, str] | None = None, message: str = "nope") -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"{API}/repos/acme/shop/issues/7")
    response = httpx.Response(status, headers=headers or {}, json={"message": message}, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


# --- success ----------------------------------------------------------------------------------


async def test_success_applies_transition_resets_attempts_and_releases(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(
        sm, attempts=3, not_before=T0 - timedelta(minutes=1), last_error="RuntimeError: old"
    )
    seen: list[Any] = []

    async def step(session: AsyncSession, task: Task, ctx: Any) -> None:
        seen.append(ctx)
        await transition(session, task, TaskState.READY_TO_START, "looks good")

    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))

    assert len(seen) == 1
    assert result.outcome == outcome("SUCCEEDED")
    assert not asks_to_pause(result)
    task = await load(sm, task_id)
    assert task.state is TaskState.READY_TO_START
    assert (task.attempts, task.not_before, task.last_error) == (0, None, None)
    assert_released(task)


async def test_superseded_before_step_starts_skips_step_and_releases(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)
    await bump_version(sm, task_id)  # a webhook lands between claim and run
    called = False

    async def step(session: AsyncSession, task: Task, ctx: Any) -> None:
        nonlocal called
        called = True

    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))
    assert result.outcome == outcome("SUPERSEDED")
    assert not called
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.attempts == 0
    assert_released(task)


# --- superseded: StaleDataError at commit -----------------------------------------------------


async def test_stale_data_at_commit_discards_step_and_records_superseded(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm, attempts=2)

    async def step(session: AsyncSession, task: Task, ctx: Any) -> None:
        await bump_version(sm, task_id)  # the webhook commits while the step is in flight
        task.issue_title = "written by stale step"
        record_event(session, task, "step.marker")
        await transition(session, task, TaskState.READY_TO_START, "stale verdict")

    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))
    assert result.outcome == outcome("SUPERSEDED")

    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert task.issue_title == "Fix the cart"
    assert task.context_revision == 1, "the webhook's change must survive"
    assert task.attempts == 2, "supersession is not a failure"
    assert_released(task)
    got = await kinds(sm, task_id)
    assert "worker.superseded" in got and "step.marker" not in got
    assert "step.retry" not in got


# --- superseded / lost lease: detected by the heartbeat, step cancelled ------------------------


class BlockingStep:
    """Writes to the session (unflushed), then waits forever until cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self._forever = asyncio.Event()

    async def __call__(self, session: AsyncSession, task: Task, ctx: Any) -> None:
        task.issue_title = "written by cancelled step"
        record_event(session, task, "step.marker")
        self.started.set()
        try:
            await self._forever.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


async def test_heartbeat_detects_supersession_and_cancels_step(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    settings.worker_lease_seconds = 0.3
    task_id, claim = await seed_and_claim(sm, lease=0.3, attempts=1)
    step = BlockingStep()
    runner = asyncio.create_task(
        run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))
    )
    await asyncio.wait_for(step.started.wait(), 5)
    await bump_version(sm, task_id)
    result = await asyncio.wait_for(runner, 5)  # without cancellation this would hang forever

    assert result.outcome == outcome("SUPERSEDED")
    assert step.cancelled.is_set()
    task = await load(sm, task_id)
    assert task.issue_title == "Fix the cart" and task.state is TaskState.VALIDATING_CONTEXT
    assert task.attempts == 1
    assert_released(task)
    got = await kinds(sm, task_id)
    assert "worker.superseded" in got and "step.marker" not in got


async def test_heartbeat_renews_lease_while_step_runs(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.worker_lease_seconds = 0.3
    task_id, claim = await seed_and_claim(sm, lease=0.3)
    step = BlockingStep()
    now = [T0]
    renewed_late = asyncio.Event()
    real_renew = runner_module().renew_lease

    async def watching_renew(session: AsyncSession, **kw: Any) -> Any:
        ok = await real_renew(session, **kw)
        if ok and kw["now"] == T0 + timedelta(seconds=100):
            renewed_late.set()
        return ok

    monkeypatch.setattr(runner_module(), "renew_lease", watching_renew)
    deps = make_deps(settings, clock=lambda: now[0])
    runner = asyncio.create_task(run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), deps))
    await asyncio.wait_for(step.started.wait(), 5)
    now[0] = T0 + timedelta(seconds=100)
    await asyncio.wait_for(renewed_late.wait(), 5)
    await asyncio.sleep(0.05)  # let the renewal's transaction commit
    assert not step.cancelled.is_set() and not runner.done()
    task = await load(sm, task_id)
    assert task.lease_owner == "w1"
    assert naive(task.lease_expires_at) == naive(T0 + timedelta(seconds=100.3))
    assert task.version == claim.version, "renewals must not bump Task.version"
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner


async def test_lost_lease_cancels_step(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    settings.worker_lease_seconds = 0.3
    task_id, claim = await seed_and_claim(sm, lease=0.3)
    step = BlockingStep()
    runner = asyncio.create_task(
        run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))
    )
    await asyncio.wait_for(step.started.wait(), 5)
    async with sm() as s:  # another worker took the task over (Core UPDATE: version untouched)
        await s.execute(update(Task).where(Task.id == task_id).values(lease_owner="w2"))
        await s.commit()
    result = await asyncio.wait_for(runner, 5)

    assert result.outcome == outcome("LEASE_LOST")
    assert step.cancelled.is_set()
    task = await load(sm, task_id)
    assert task.issue_title == "Fix the cart" and task.state is TaskState.VALIDATING_CONTEXT
    assert task.lease_owner == "w2", "release is guarded by owner: never free another worker's lease"
    got = await kinds(sm, task_id)
    assert "worker.lease_lost" in got and "step.marker" not in got and "worker.superseded" not in got


# --- transient errors: backoff ----------------------------------------------------------------


def backoff(attempts_after: int, retry_after: float | None = None) -> timedelta:
    return timedelta(seconds=min(CAP, max(retry_after or 0, BASE * 2 ** (attempts_after - 1))))


TRANSIENT_CASES = [
    pytest.param(GitHubAppAuthError("exchange failed: 503", status_code=503, transient=True), 0, 30, id="auth-503"),
    pytest.param(
        GitHubAppAuthError("rate limited", status_code=403, transient=True, retry_after=120.0),
        0,
        120,
        id="auth-retry_after-wins",
    ),
    pytest.param(
        GitHubAppAuthError("rate limited", status_code=429, transient=True, retry_after=5.0),
        3,
        240,
        id="auth-backoff-beats-small-retry_after",
    ),
    pytest.param(http_error(502), 0, 30, id="http-502"),
    # Lead decision: a 401 from a REST call (the client already refreshed the token once) is
    # transient, not app-wide. Only a GitHubAppAuthError 401 (App JWT rejected) pauses the App.
    pytest.param(http_error(401, message="Bad credentials"), 0, 30, id="http-401-rest-call"),
    pytest.param(http_error(429, {"retry-after": "90"}), 0, 90, id="http-429-retry-after"),
    pytest.param(http_error(500), 4, 480, id="http-500-fifth-attempt"),
    pytest.param(httpx.ConnectError("connection refused"), 0, 30, id="transport-error"),
    pytest.param(httpx.ReadTimeout("timed out"), 1, 60, id="transport-timeout"),
    pytest.param(RuntimeError("boom"), 0, 30, id="unexpected-runtime-error"),
    pytest.param(KeyError("verdict"), 2, 120, id="unexpected-key-error"),
]


@pytest.mark.parametrize(("exc", "prior", "delay"), TRANSIENT_CASES)
async def test_transient_error_backs_off(
    sm: async_sessionmaker[AsyncSession], settings: Settings, exc: Exception, prior: int, delay: float
) -> None:
    task_id, claim = await seed_and_claim(sm, attempts=prior)

    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings))

    assert result.outcome == outcome("RETRY")
    assert not asks_to_pause(result)
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert task.attempts == prior + 1
    assert naive(task.not_before) == naive(T0 + timedelta(seconds=delay))
    assert task.last_error and type(exc).__name__ in task.last_error
    assert task.issue_title == "Fix the cart", "the failed step's own changes must be rolled back"
    assert_released(task)
    got = await kinds(sm, task_id)
    assert "step.retry" in got and "step.marker" not in got


@pytest.mark.parametrize(
    ("exc", "prior"),
    [
        pytest.param(http_error(503), 9, id="exponential-capped"),
        pytest.param(
            GitHubAppAuthError("slow down", status_code=403, transient=True, retry_after=99999.0),
            0,
            id="retry_after-capped",
        ),
    ],
)
async def test_backoff_is_capped(
    sm: async_sessionmaker[AsyncSession], settings: Settings, exc: Exception, prior: int
) -> None:
    settings.worker_max_attempts = 50
    task_id, claim = await seed_and_claim(sm, attempts=prior)
    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings))
    assert result.outcome == outcome("RETRY")
    task = await load(sm, task_id)
    assert task.attempts == prior + 1
    assert naive(task.not_before) == naive(T0 + timedelta(seconds=CAP))


async def test_unexpected_value_error_from_step_is_transient_not_blocked(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    # Only a ValueError from find_repo_installation is permanent; any other one is "unexpected".
    task_id, claim = await seed_and_claim(sm)
    result = await run_claimed(
        sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(ValueError("bad"))), make_deps(settings)
    )
    assert result.outcome == outcome("RETRY")
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.attempts == 1
    assert "step.retry" in await kinds(sm, task_id)


# --- max attempts -----------------------------------------------------------------------------


async def test_reaching_max_attempts_fails_task(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    settings.worker_max_attempts = 3
    task_id, claim = await seed_and_claim(sm, attempts=2)
    result = await run_claimed(
        sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(RuntimeError("boom"))), make_deps(settings)
    )
    assert result.outcome == outcome("FAILED")
    task = await load(sm, task_id)
    assert task.state is TaskState.FAILED
    # transition() resets the bookkeeping (lead decision), so FAILED must write it afterwards.
    assert task.attempts == settings.worker_max_attempts == 3
    assert task.last_error and "RuntimeError" in task.last_error
    assert_released(task)
    assert "step.failed" in await kinds(sm, task_id)
    async with sm() as s:
        to_states = list(
            (await s.execute(select(TaskTransition.to_state).where(TaskTransition.task_id == task_id))).scalars()
        )
    assert to_states[-1] is TaskState.FAILED, "FAILED must go through transition() (G1)"


async def test_one_below_max_attempts_still_retries(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    settings.worker_max_attempts = 3
    task_id, claim = await seed_and_claim(sm, attempts=1)
    result = await run_claimed(
        sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(RuntimeError("boom"))), make_deps(settings)
    )
    assert result.outcome == outcome("RETRY")
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.attempts == 2
    assert "step.failed" not in await kinds(sm, task_id)


# --- permanent per-task errors -> BLOCKED ------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(http_error(404, message="Not Found"), id="http-404"),
        pytest.param(http_error(422, message="Validation Failed"), id="http-422"),
        pytest.param(http_error(403, message="Resource not accessible by integration"), id="http-403-not-rate-limit"),
        pytest.param(GitHubAppAuthError("App not installed", status_code=404), id="auth-404"),
    ],
)
async def test_permanent_error_blocks_task(
    sm: async_sessionmaker[AsyncSession], settings: Settings, exc: Exception
) -> None:
    task_id, claim = await seed_and_claim(
        sm, attempts=3, not_before=T0 - timedelta(minutes=1), last_error="RuntimeError: earlier"
    )
    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings))
    assert result.outcome == outcome("BLOCKED")
    assert not asks_to_pause(result)
    task = await load(sm, task_id)
    assert task.state is TaskState.BLOCKED
    # Lead decision: BLOCKED resets the retry budget, so a human re-trigger starts clean.
    assert task.attempts == 0 and task.not_before is None
    assert task.last_error and type(exc).__name__ in task.last_error, "the BLOCKED row keeps why"
    assert task.issue_title == "Fix the cart"
    assert_released(task)
    got = await kinds(sm, task_id)
    assert "step.blocked" in got and "step.retry" not in got and "step.marker" not in got
    async with sm() as s:
        tr = (
            (
                await s.execute(
                    select(TaskTransition).where(TaskTransition.task_id == task_id).order_by(TaskTransition.id.desc())
                )
            )
            .scalars()
            .first()
        )
    assert tr is not None and tr.to_state is TaskState.BLOCKED and tr.reason, "BLOCKED needs a reason"


# --- app-wide errors -> pause -----------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(GitHubAppAuthError("App JWT rejected: HTTP 401", status_code=401), id="auth-401"),
        pytest.param(GitHubAppAuthError("Set ODIN_GITHUB_APP_ID"), id="config-error-no-status"),
    ],
)
async def test_app_wide_error_pauses_without_touching_state(
    sm: async_sessionmaker[AsyncSession], settings: Settings, exc: Exception
) -> None:
    task_id, claim = await seed_and_claim(sm, attempts=1)
    with capture_logs() as logs:
        result = await run_claimed(
            sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings)
        )

    assert result.outcome == outcome("APP_PAUSED")
    assert asks_to_pause(result) and pause_seconds(result) == PAUSE
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert naive(task.not_before) == naive(T0 + timedelta(seconds=PAUSE))
    assert task.issue_title == "Fix the cart"
    assert_released(task)
    got = await kinds(sm, task_id)
    assert "step.blocked" not in got and "step.failed" not in got
    assert any(e["event"] == "worker.app_auth_failed" and e["log_level"] == "critical" for e in logs), logs


# --- secrets & truncation ---------------------------------------------------------------------


def _all_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _all_strings(v)]
    if isinstance(value, list | tuple):
        return [s for v in value for s in _all_strings(v)]
    return []


async def test_last_error_is_truncated_and_token_past_the_cut_never_stored(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)
    exc = RuntimeError("x" * 700 + f" Authorization: token {FAKE_TOKEN}")
    await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings))
    task = await load(sm, task_id)
    assert task.last_error is not None and len(task.last_error) <= 500
    assert "RuntimeError" in task.last_error
    assert FAKE_TOKEN not in task.last_error
    for event in await events(sm, task_id):
        for text in _all_strings(event.payload):
            assert len(text) <= 500, f"{event.kind} payload string too long"
            assert FAKE_TOKEN not in text


async def test_token_like_string_inside_the_kept_part_is_redacted(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)
    exc = RuntimeError(f"request failed with token {FAKE_TOKEN}")
    await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings))
    task = await load(sm, task_id)
    assert task.last_error is not None and FAKE_TOKEN not in task.last_error
    for event in await events(sm, task_id):
        assert all(FAKE_TOKEN not in t for t in _all_strings(event.payload))


# --- the VALIDATING_CONTEXT step through the real registry and client_for ----------------------


@pytest.fixture(scope="module")
def private_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()


REPO_FILES = DEFAULT_REPO_FILES


class FakeGitHubHttp:
    """Serves token exchange, the issue, its comments and comment creation over MockTransport."""

    def __init__(self, exchange_status: int = 201) -> None:
        self.exchange_status = exchange_status
        self.requests: list[httpx.Request] = []
        self.posted: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path, request.method
        if method == "POST" and path.endswith("/access_tokens"):
            if self.exchange_status >= 300:
                return httpx.Response(self.exchange_status, json={"message": "Bad credentials"})
            return httpx.Response(201, json={"token": "ghs_fake", "expires_at": "2099-01-01T00:00:00Z"})
        if method == "GET" and path == "/repos/acme/shop/issues/7":
            return httpx.Response(
                200,
                json={
                    "title": "Fix the cart",
                    "body": "The cart icon should show the item count.",
                    "user": {"login": "alice"},
                    "labels": [{"name": "agent"}],
                    "html_url": "https://github.com/acme/shop/issues/7",
                },
            )
        if method == "GET" and path == "/repos/acme/shop/issues/7/comments":
            return httpx.Response(200, json=[])
        if method == "GET" and path == "/repos/acme/shop/pulls":  # the stale-PR backstop (ADR-0020)
            return httpx.Response(200, json=[])
        if method == "GET" and path == "/repos/acme/shop/contents":  # agent-readiness gate (ADR-0015)
            return httpx.Response(200, json=[{"name": "AGENTS.md", "path": "AGENTS.md", "type": "file", "size": 900}])
        repo_file = REPO_FILES.get(path.removeprefix("/repos/acme/shop/contents/"))
        if method == "GET" and repo_file is not None:  # the repository's sandbox files (ADR-0021)
            name = path.removeprefix("/repos/acme/shop/contents/")
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "path": name,
                    "size": len(repo_file),
                    "encoding": "base64",
                    "content": base64.b64encode(repo_file).decode(),
                },
            )
        if method == "POST" and path == "/repos/acme/shop/issues/7/comments":
            self.posted.append(json.loads(request.content)["body"])
            return httpx.Response(201, json={"id": 555})
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> FakeGitHubHttp:
    """Route every httpx.AsyncClient (even one the worker builds itself) to the fake."""
    fake = FakeGitHubHttp()
    real_init = httpx.AsyncClient.__init__

    def patched_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(fake)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
    return fake


def github_deps(settings: Settings, pem: str, validator: Any) -> Any:
    http = httpx.AsyncClient()  # MockTransport via no_network
    auth = GitHubAppAuth(issuer="Iv23liTest", private_key_pem=pem, api_url=API, http=http, clock=lambda: T0.timestamp())
    return make_deps(settings, validator=validator, auth=auth, http=http)


async def test_context_step_sufficient_moves_to_ready_to_start(
    sm: async_sessionmaker[AsyncSession], settings: Settings, private_pem: str, no_network: FakeGitHubHttp
) -> None:
    task_id, claim = await seed_and_claim(sm)
    validator = ScriptedValidator(SUFFICIENT)
    result = await run_claimed(sm, claim, default_steps(), github_deps(settings, private_pem, validator))

    assert result.outcome == outcome("SUCCEEDED")
    assert not asks_to_pause(result)
    assert len(validator.seen) == 1 and validator.seen[0].body.startswith("The cart icon")
    task = await load(sm, task_id)
    assert task.state is TaskState.READY_TO_START
    assert task.requirements_version == 1
    assert task.attempts == 0
    assert_released(task)
    assert no_network.posted == []


async def test_context_step_insufficient_posts_question_and_waits(
    sm: async_sessionmaker[AsyncSession], settings: Settings, private_pem: str, no_network: FakeGitHubHttp
) -> None:
    task_id, claim = await seed_and_claim(sm)
    validator = ScriptedValidator(INSUFFICIENT)
    result = await run_claimed(sm, claim, default_steps(), github_deps(settings, private_pem, validator))
    assert result.outcome == outcome("SUCCEEDED")

    task = await load(sm, task_id)
    assert task.state is TaskState.WAITING_FOR_CONTEXT
    assert_released(task)
    assert len(no_network.posted) == 1
    assert CLARIFICATION_MARKER in no_network.posted[0] and "Which screen is affected?" in no_network.posted[0]


async def test_context_step_installation_lookup_value_error_blocks(
    sm: async_sessionmaker[AsyncSession], settings: Settings, private_pem: str, no_network: FakeGitHubHttp
) -> None:
    # No stored installation and a malformed full_name: find_repo_installation raises ValueError.
    task_id, claim = await seed_and_claim(sm, full_name="acme/shop/../evil", installation_id=None)
    validator = ScriptedValidator(SUFFICIENT)
    result = await run_claimed(sm, claim, default_steps(), github_deps(settings, private_pem, validator))
    assert result.outcome == outcome("BLOCKED")

    task = await load(sm, task_id)
    assert task.state is TaskState.BLOCKED
    assert validator.seen == []
    assert "step.blocked" in await kinds(sm, task_id)
    assert no_network.requests == [], "the malformed name must be refused before any HTTP request"


async def test_context_step_token_exchange_401_pauses_app(
    sm: async_sessionmaker[AsyncSession], settings: Settings, private_pem: str, no_network: FakeGitHubHttp
) -> None:
    no_network.exchange_status = 401
    task_id, claim = await seed_and_claim(sm)
    validator = ScriptedValidator(SUFFICIENT)
    with capture_logs() as logs:
        result = await run_claimed(sm, claim, default_steps(), github_deps(settings, private_pem, validator))

    assert result.outcome == outcome("APP_PAUSED") and asks_to_pause(result)
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert naive(task.not_before) == naive(T0 + timedelta(seconds=PAUSE))
    assert validator.seen == []
    assert any(e["event"] == "worker.app_auth_failed" and e["log_level"] == "critical" for e in logs)


# --- review fixes (chunk 3b senior review) ----------------------------------------------------


async def test_superseded_step_that_does_not_dirty_the_task_is_discarded(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    # The step writes only other rows (an event, a Clarification...), never the tasks row, so the
    # ORM version check alone would not catch the webhook that landed meanwhile.
    task_id, claim = await seed_and_claim(sm)

    async def step(session: AsyncSession, task: Task, ctx: Any) -> None:
        await bump_version(sm, task_id)  # trusted issue edit lands while the LLM is thinking
        record_event(session, task, "step.result_from_stale_context")

    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))

    assert result.outcome == outcome("SUPERSEDED")
    got = await kinds(sm, task_id)
    assert "step.result_from_stale_context" not in got
    assert "worker.superseded" in got
    assert_released(await load(sm, task_id))


async def test_db_error_during_failure_bookkeeping_returns_result_and_keeps_lease(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id, claim = await seed_and_claim(sm)

    def broken_record_event(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("INSERT INTO task_events ...", {}, Exception("connection closed mid-operation"))

    monkeypatch.setattr(runner_module(), "record_event", broken_record_event)
    with capture_logs() as logs:
        result = await run_claimed(
            sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(RuntimeError("LLM 500"))), make_deps(settings)
        )

    assert isinstance(result, _worker().RunResult), "run_claimed must not raise on a bookkeeping DB error"
    assert result.outcome == outcome("BOOKKEEPING_FAILED")
    task = await load(sm, task_id)
    # Lead decision: the lease is left to expire, so a deterministic failure cannot hot-loop
    # (re-claim, re-run the LLM, fail again) faster than once per lease period.
    assert task.lease_owner == "w1"
    assert naive(task.lease_expires_at) == naive(T0 + timedelta(seconds=LEASE))
    assert task.state is TaskState.VALIDATING_CONTEXT
    # The bookkeeping failure itself is logged at error level (not just the step's own exception).
    assert any(e.get("log_level") in {"error", "critical"} and "bookkeeping" in e["event"] for e in logs), logs


async def test_heartbeat_deadline_cancels_step_when_renewals_keep_failing(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.worker_lease_seconds = 0.3
    task_id, claim = await seed_and_claim(sm, lease=0.3)
    attempts = 0

    async def failing_renew(*args: Any, **kwargs: Any) -> bool:
        nonlocal attempts
        attempts += 1
        raise OperationalError("UPDATE tasks ...", {}, Exception("database unreachable"))

    monkeypatch.setattr(runner_module(), "renew_lease", failing_renew)
    now = [T0]
    step = BlockingStep()
    runner = asyncio.create_task(
        run_claimed(
            sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings, clock=lambda: now[0])
        )
    )
    await asyncio.wait_for(step.started.wait(), 5)
    now[0] = T0 + timedelta(seconds=1)  # a full lease period since the last successful renewal
    result = await asyncio.wait_for(runner, 5)  # without the deadline this would hang forever

    assert attempts >= 1
    assert step.cancelled.is_set()
    assert result.outcome == outcome("LEASE_LOST")
    task = await load(sm, task_id)
    assert task.issue_title == "Fix the cart"
    assert "step.marker" not in await kinds(sm, task_id)


async def test_heartbeat_does_not_cancel_once_commit_has_begun(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The step's COMMIT (which also released the lease) is durable, but its coroutine resumes late
    # (a busy event loop). A heartbeat in that window finds no lease; it must not cancel.
    task_id, claim = await seed_and_claim(sm)
    real_commit = AsyncSession.commit

    async def slow_commit(self: AsyncSession) -> None:
        await real_commit(self)
        if self.info.get("is_step"):
            await asyncio.sleep(0.1)

    monkeypatch.setattr(AsyncSession, "commit", slow_commit)

    async def step(session: AsyncSession, task: Task, ctx: Any) -> None:
        session.info["is_step"] = True
        await transition(session, task, TaskState.READY_TO_START, "ok")

    result = await run_claimed(
        sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings, heartbeat_seconds=0.01)
    )

    assert result.outcome == outcome("SUCCEEDED")
    task = await load(sm, task_id)
    assert task.state is TaskState.READY_TO_START
    assert_released(task)
    assert "worker.lease_lost" not in await kinds(sm, task_id)


SECRETS = [
    pytest.param(
        "eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJJdjIzbGlUZXN0In0.c2lnbmF0dXJlLXNpZ25hdHVyZS1zaWc",
        "failed with {secret} attached",
        id="bare-jwt",
    ),
    pytest.param("0123456789abcdef0123456789abcdef01234567", "Authorization: token {secret}", id="token-40-hex"),
    pytest.param("ghs_abcDEF0123456789abcDEF0123456789wxyz", "header was tok_{secret} oops", id="glued-ghs"),
]


@pytest.mark.parametrize(("secret", "template"), SECRETS)
async def test_secret_shapes_are_redacted(
    sm: async_sessionmaker[AsyncSession], settings: Settings, secret: str, template: str
) -> None:
    task_id, claim = await seed_and_claim(sm)
    exc = RuntimeError(template.format(secret=secret))
    await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings))
    task = await load(sm, task_id)
    assert task.last_error is not None and "RuntimeError" in task.last_error
    assert secret not in task.last_error
    for event in await events(sm, task_id):
        assert all(secret not in t for t in _all_strings(event.payload)), event.kind


def resolver_raising(exc: Exception) -> Any:
    async def resolve(session: AsyncSession, repo: Repository) -> Any:
        raise exc

    return resolve


async def _never_called(session: AsyncSession, task: Task, ctx: Any) -> None:
    raise AssertionError("the step must not run when GitHub resolution failed")


async def test_invalid_repo_name_from_installation_lookup_blocks(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)
    deps = make_deps(settings, github=resolver_raising(invalid_repo_name("repository must be a plain 'owner/repo'")))
    result = await run_claimed(sm, claim, github_steps(TaskState.VALIDATING_CONTEXT, _never_called), deps)
    assert result.outcome == outcome("BLOCKED")
    assert (await load(sm, task_id)).state is TaskState.BLOCKED
    assert "step.blocked" in await kinds(sm, task_id)


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(ValueError("unexpected"), id="plain-value-error"),
        pytest.param(json.JSONDecodeError("Expecting value", "<html>", 0), id="json-decode-error"),
    ],
)
async def test_other_value_errors_while_resolving_github_are_transient(
    sm: async_sessionmaker[AsyncSession], settings: Settings, exc: Exception
) -> None:
    task_id, claim = await seed_and_claim(sm)
    deps = make_deps(settings, github=resolver_raising(exc))
    result = await run_claimed(sm, claim, github_steps(TaskState.VALIDATING_CONTEXT, _never_called), deps)
    assert result.outcome == outcome("RETRY")
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.attempts == 1
    assert "step.retry" in await kinds(sm, task_id)


async def test_json_decode_error_from_step_is_transient(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)
    exc = json.JSONDecodeError("Expecting value", "<html>", 0)
    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(exc)), make_deps(settings))
    assert result.outcome == outcome("RETRY")
    assert (await load(sm, task_id)).attempts == 1


async def test_unexpected_exception_is_logged_with_exc_info(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    _, claim = await seed_and_claim(sm)
    with capture_logs() as logs:
        result = await run_claimed(
            sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, raising(RuntimeError("boom"))), make_deps(settings)
        )
    assert result.outcome == outcome("RETRY")
    assert any(e.get("exc_info") for e in logs), logs


async def test_lease_lost_at_commit_time_discards_step(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)

    async def step(session: AsyncSession, task: Task, ctx: Any) -> None:
        async with sm() as other:  # another worker took the task over (lease expired meanwhile)
            await other.execute(update(Task).where(Task.id == task_id).values(lease_owner="w2"))
            await other.commit()
        task.issue_title = "written after losing the lease"
        await transition(session, task, TaskState.READY_TO_START, "too late")

    result = await run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))

    assert result.outcome == outcome("LEASE_LOST")
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.issue_title == "Fix the cart"
    assert task.lease_owner == "w2"
    assert "worker.lease_lost" in await kinds(sm, task_id)


async def test_shutdown_cancellation_releases_lease(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    task_id, claim = await seed_and_claim(sm)
    step = BlockingStep()
    runner = asyncio.create_task(
        run_claimed(sm, claim, custom_steps(TaskState.VALIDATING_CONTEXT, step), make_deps(settings))
    )
    await asyncio.wait_for(step.started.wait(), 5)
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner

    assert step.cancelled.is_set()
    task = await load(sm, task_id)
    assert_released(task)
    assert task.issue_title == "Fix the cart" and task.state is TaskState.VALIDATING_CONTEXT
    assert "step.marker" not in await kinds(sm, task_id)


async def test_missing_github_resolver_is_app_wide_pause(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)
    with capture_logs() as logs:
        result = await run_claimed(sm, claim, default_steps(), make_deps(settings, validator=ScriptedValidator()))
    assert result.outcome == outcome("APP_PAUSED") and pause_seconds(result) == PAUSE
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert naive(task.not_before) == naive(T0 + timedelta(seconds=PAUSE))
    assert_released(task)
    assert any(e["event"] == "worker.app_auth_failed" and e["log_level"] == "critical" for e in logs), logs


async def test_state_without_registered_step_is_skipped_and_released(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, claim = await seed_and_claim(sm)
    result = await run_claimed(sm, claim, {}, make_deps(settings))
    assert result.outcome == outcome("SKIPPED")
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.attempts == 0
    assert_released(task)
