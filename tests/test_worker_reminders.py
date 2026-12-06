"""Chunk 3c: the worker's reminder job (ADR-0008 delivery, ADR-0012).

At most once per reminder, version-neutral bookkeeping, nothing posted after a reply moved the
task on, and classified GitHub failures. File-backed SQLite with NullPool (one connection per
session), like the other worker tests; see memory.md.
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
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from structlog.testing import capture_logs

import odin.worker.reminders as reminder_job
from odin.config import Settings
from odin.db.models import Base, Clarification, Repository, Task, TaskEvent
from odin.domain.states import TaskState
from odin.github.app_auth import GitHubAppAuthError
from odin.github.client import GitHubGateway
from odin.orchestrator.reminders import claim_reminder, due_reminder_ids
from odin.services.tasks import transition
from odin.worker import WorkerDeps, run_reminders

T0 = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
DUE = T0 - timedelta(minutes=1)
BASE, CAP, PAUSE = 30.0, 3600.0, 300.0
DELAYS = (24, 48, 96)


def naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        github_webhook_secret=SecretStr("s"),
        worker_backoff_base_seconds=BASE,
        worker_backoff_cap_seconds=CAP,
        worker_app_pause_seconds=PAUSE,
        clarification_reminder_delays_hours=DELAYS,
    )


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reminders.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def seed_waiting(sm: async_sessionmaker[AsyncSession], n_tasks: int = 1, *, sent: int = 0) -> list[int]:
    async with sm() as s:
        repo = Repository(full_name="acme/shop", trigger_label="agent", installation_id=7)
        s.add(repo)
        await s.flush()
        ids = []
        for i in range(n_tasks):
            task = Task(
                repository_id=repo.id,
                issue_number=i + 1,
                issue_url=f"https://github.com/acme/shop/issues/{i + 1}",
                state=TaskState.WAITING_FOR_CONTEXT,
                reminders_sent=sent,
                next_reminder_at=DUE,
            )
            s.add(task)
            await s.flush()
            s.add(Clarification(task_id=task.id, kind="question", github_comment_id=500 + i, body="q?"))
            ids.append(task.id)
        await s.commit()
        return ids


async def load(sm: async_sessionmaker[AsyncSession], task_id: int) -> Task:
    async with sm() as s:
        return (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()


async def event_kinds(sm: async_sessionmaker[AsyncSession], task_id: int) -> list[str]:
    async with sm() as s:
        stmt = select(TaskEvent.kind).where(TaskEvent.task_id == task_id).order_by(TaskEvent.id)
        return list((await s.execute(stmt)).scalars())


async def reminder_rows(sm: async_sessionmaker[AsyncSession]) -> list[Clarification]:
    async with sm() as s:
        stmt = select(Clarification).where(Clarification.kind == "reminder").order_by(Clarification.id)
        return list((await s.execute(stmt)).scalars())


class Poster:
    """A GitHubGateway that records reminders; yields mid-POST so concurrent runners interleave."""

    def __init__(self, error: Exception | None = None) -> None:
        self.posted: list[tuple[int, str]] = []
        self.error = error

    async def get_issue_snapshot(self, repo_full_name: str, number: int) -> Any:
        raise AssertionError("not used")

    async def list_issue_comments(self, repo_full_name: str, number: int, *, since: Any = None) -> list[Any]:
        """Decision 28's look-before-posting: GitHub shows none of these (as if its listing lagged;
        ``tests/test_comment_dedup.py`` covers a listing that shows them)."""
        self.listings = getattr(self, "listings", 0) + 1
        return []

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        await asyncio.sleep(0.005)
        if self.error is not None:
            raise self.error
        self.posted.append((number, body))
        return 9000 + len(self.posted)


def deps_for(settings: Settings, gh: Any, *, before: Any = None) -> WorkerDeps:
    async def resolver(session: AsyncSession, repo: Repository) -> GitHubGateway:
        if before is not None:
            await before()
        result: GitHubGateway = gh
        return result

    return WorkerDeps(settings=settings, github=resolver)


def http_error(status: int, headers: dict[str, str] | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.github.com/repos/acme/shop/issues/1/comments")
    response = httpx.Response(status, headers=headers or {}, json={"message": "nope"}, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


# --- happy path -------------------------------------------------------------------------------


async def test_due_reminder_is_posted_and_series_advances(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    gh = Poster()
    result = await run_reminders(sm, deps_for(settings, gh), T0)

    assert result.sent == 1 and result.pause_seconds is None
    assert len(gh.posted) == 1
    assert "(1/3)" in gh.posted[0][1] and "issuecomment-500" in gh.posted[0][1]
    task = await load(sm, task_id)
    assert task.reminders_sent == 1
    assert naive(task.next_reminder_at) == naive(T0 + timedelta(hours=48))
    assert naive(task.last_prompted_at) == naive(T0)
    assert task.version == 1, "reminder bookkeeping must not bump Task.version"
    rows = await reminder_rows(sm)
    assert [r.github_comment_id for r in rows] == [9001]
    assert await event_kinds(sm, task_id) == ["context.reminder_posted"]

    # Nothing further is due at the same instant.
    assert (await run_reminders(sm, deps_for(settings, gh), T0)).sent == 0
    assert len(gh.posted) == 1


# --- no double sends ----------------------------------------------------------------------------


async def test_reminder_sent_exactly_once_with_two_concurrent_runners(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    ids = await seed_waiting(sm, n_tasks=4)
    gh_a, gh_b = Poster(), Poster()
    results = await asyncio.gather(
        run_reminders(sm, deps_for(settings, gh_a), T0), run_reminders(sm, deps_for(settings, gh_b), T0)
    )

    posted = sorted(n for n, _ in gh_a.posted + gh_b.posted)
    assert posted == [1, 2, 3, 4], "every reminder posted exactly once across both runners"
    assert sum(r.sent for r in results) == 4
    assert len(await reminder_rows(sm)) == 4
    for task_id in ids:
        task = await load(sm, task_id)
        assert task.reminders_sent == 1 and task.version == 1


async def test_second_claim_of_the_same_due_reminder_loses(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    async with sm() as a, sm() as b:
        assert await due_reminder_ids(a, T0, DELAYS) == [task_id]
        assert await due_reminder_ids(b, T0, DELAYS) == [task_id]  # both saw it due
        await b.commit()
        assert await claim_reminder(a, task_id, T0, DELAYS) is not None
        await a.commit()
        assert await claim_reminder(b, task_id, T0, DELAYS) is None
        await b.commit()


async def test_crash_after_posting_does_not_resend(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most once: if recording the posted reminder fails, it is not posted again."""
    [task_id] = await seed_waiting(sm)
    gh = Poster()

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("db went away")

    monkeypatch.setattr(reminder_job, "record_reminder_posted", boom)
    assert (await run_reminders(sm, deps_for(settings, gh), T0)).sent == 1
    monkeypatch.undo()
    assert (await run_reminders(sm, deps_for(settings, gh), T0 + timedelta(hours=1))).sent == 0
    assert len(gh.posted) == 1
    assert (await load(sm, task_id)).reminders_sent == 1


# --- a reply wins --------------------------------------------------------------------------------


async def _reply_moves_task_on(sm: async_sessionmaker[AsyncSession], task_id: int) -> None:
    """What the webhook does for a trusted reply: an ORM transition, committed."""
    async with sm() as s:
        task = await s.get(Task, task_id)
        assert task is not None
        await transition(s, task, TaskState.VALIDATING_CONTEXT, "trusted reply", actor="someone")
        await s.commit()


async def test_no_reminder_when_task_left_waiting_between_selection_and_claim(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    async with sm() as s:
        assert await due_reminder_ids(s, T0, DELAYS) == [task_id]
        await s.commit()
    await _reply_moves_task_on(sm, task_id)
    async with sm() as s:
        assert await claim_reminder(s, task_id, T0, DELAYS) is None


async def test_no_reminder_when_task_left_waiting_between_claim_and_send(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    gh = Poster()

    async def reply_arrives() -> None:  # runs after the claim committed, before the POST
        await _reply_moves_task_on(sm, task_id)

    result = await run_reminders(sm, deps_for(settings, gh, before=reply_arrives), T0)
    assert result.sent == 0 and gh.posted == []
    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert task.next_reminder_at is None  # cleared by the transition, not resurrected
    assert await reminder_rows(sm) == []


async def test_reminder_bookkeeping_does_not_break_a_concurrent_webhook_commit(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    async with sm() as webhook:
        task = await webhook.get(Task, task_id)  # the webhook loads the task...
        assert task is not None and task.version == 1
        await webhook.commit()  # (end SQLite's read snapshot; Postgres READ COMMITTED behaves alike)

        # ...the reminder job claims, posts and records in between...
        assert (await run_reminders(sm, deps_for(settings, Poster()), T0)).sent == 1

        # ...then the webhook commits its ORM change. A version bump above would raise StaleDataError.
        await transition(webhook, task, TaskState.VALIDATING_CONTEXT, "trusted reply", actor="someone")
        await webhook.commit()

    task = await load(sm, task_id)
    assert task.state is TaskState.VALIDATING_CONTEXT and task.version == 2
    assert task.next_reminder_at is None


# --- GitHub failures ---------------------------------------------------------------------------


async def test_transient_pre_send_error_leaves_reminder_due_later(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    failing = Poster(error=httpx.ConnectError("connection refused"))
    result = await run_reminders(sm, deps_for(settings, failing), T0)

    assert result.sent == 0 and result.pause_seconds is None
    task = await load(sm, task_id)
    assert task.reminders_sent == 0, "the reminder was handed back"
    assert naive(task.next_reminder_at) == naive(T0 + timedelta(seconds=BASE))
    assert task.version == 1
    assert task.attempts == 1 and task.last_error is not None and "ConnectError" in task.last_error
    assert await event_kinds(sm, task_id) == [], "no TaskEvent per retry"

    gh = Poster()
    assert (await run_reminders(sm, deps_for(settings, gh), T0 + timedelta(seconds=BASE - 1))).sent == 0
    assert (await run_reminders(sm, deps_for(settings, gh), T0 + timedelta(seconds=BASE))).sent == 1
    assert "(1/3)" in gh.posted[0][1]
    task = await load(sm, task_id)
    assert task.attempts == 0 and task.last_error is None, "a posted reminder resets the failure budget"


async def test_rate_limit_retry_after_is_capped(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    [task_id] = await seed_waiting(sm)
    failing = Poster(error=http_error(429, {"retry-after": "999999"}))
    await run_reminders(sm, deps_for(settings, failing), T0)
    task = await load(sm, task_id)
    assert naive(task.next_reminder_at) == naive(T0 + timedelta(seconds=CAP))


async def test_permanent_github_error_stops_the_series(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    result = await run_reminders(sm, deps_for(settings, Poster(error=http_error(404))), T0)
    assert result.sent == 0 and result.pause_seconds is None
    task = await load(sm, task_id)
    assert task.state is TaskState.WAITING_FOR_CONTEXT, "still waiting for a reply; no timeout"
    assert task.next_reminder_at is None
    assert await event_kinds(sm, task_id) == ["context.reminder_stopped"]
    assert (await run_reminders(sm, deps_for(settings, Poster()), T0 + timedelta(days=30))).sent == 0


async def test_app_wide_auth_failure_pauses_and_hands_reminder_back(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    first, second = await seed_waiting(sm, n_tasks=2)

    async def app_rejected() -> None:
        raise GitHubAppAuthError("installation token exchange failed with HTTP 401", status_code=401)

    gh = Poster()
    result = await run_reminders(sm, deps_for(settings, gh, before=app_rejected), T0)
    assert result.pause_seconds == PAUSE and result.sent == 0
    task = await load(sm, first)
    assert task.reminders_sent == 0
    assert naive(task.next_reminder_at) == naive(T0 + timedelta(seconds=PAUSE))
    untouched = await load(sm, second)
    assert untouched.reminders_sent == 0 and naive(untouched.next_reminder_at) == naive(DUE), "tick stopped"
    assert gh.posted == []


# --- ambiguous POST failures: never re-sent (H1) ------------------------------------------------


class PostsThenFails(Poster):
    """GitHub created the comment, but the response was lost (or unusable)."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.after_post_error = error

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        await super().create_issue_comment(repo_full_name, number, body)
        raise self.after_post_error


async def test_read_timeout_after_github_created_the_comment_is_not_resent(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    gh = PostsThenFails(httpx.ReadTimeout("timed out"))
    with capture_logs() as logs:
        result = await run_reminders(sm, deps_for(settings, gh), T0)
    assert result.sent == 0
    assert "reminder.outcome_unknown" in [e["event"] for e in logs]
    task = await load(sm, task_id)
    assert task.reminders_sent == 1, "consumed, not handed back"
    assert naive(task.next_reminder_at) == naive(T0 + timedelta(hours=48)), "next one scheduled as if posted"
    assert task.version == 1
    assert await event_kinds(sm, task_id) == ["context.reminder_outcome_unknown"]

    # Later ticks (well past any retry backoff) never post (1/3) again; the series carries on.
    gh.after_post_error = None  # type: ignore[assignment]
    ok = Poster()
    for later in (T0 + timedelta(seconds=BASE), T0 + timedelta(hours=1), T0 + timedelta(hours=47)):
        assert (await run_reminders(sm, deps_for(settings, ok), later)).sent == 0
    assert (await run_reminders(sm, deps_for(settings, ok), T0 + timedelta(hours=48))).sent == 1
    bodies = [b for _, b in gh.posted + ok.posted]
    assert sum("(1/3)" in b for b in bodies) == 1 and "(2/3)" in ok.posted[0][1]


@pytest.mark.parametrize(
    "error",
    [
        http_error(502),
        http_error(504),
        httpx.RemoteProtocolError("server disconnected"),
        httpx.WriteTimeout("write timed out"),
        KeyError("id"),  # response body without an id
    ],
    ids=["502", "504", "remote-protocol", "write-timeout", "unparseable-response"],
)
async def test_5xx_or_unreadable_response_on_post_consumes_the_reminder(
    sm: async_sessionmaker[AsyncSession], settings: Settings, error: Exception
) -> None:
    [task_id] = await seed_waiting(sm)
    await run_reminders(sm, deps_for(settings, Poster(error=error)), T0)
    task = await load(sm, task_id)
    assert task.reminders_sent == 1 and naive(task.next_reminder_at) == naive(T0 + timedelta(hours=48))
    gh = Poster()
    assert (await run_reminders(sm, deps_for(settings, gh), T0 + timedelta(hours=1))).sent == 0
    assert gh.posted == []


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("refused"), httpx.ConnectTimeout("connect timed out"), http_error(429), http_error(401)],
    ids=["connect-error", "connect-timeout", "429", "rest-401"],
)
async def test_failures_before_github_could_create_the_comment_hand_it_back(
    sm: async_sessionmaker[AsyncSession], settings: Settings, error: Exception
) -> None:
    [task_id] = await seed_waiting(sm)
    await run_reminders(sm, deps_for(settings, Poster(error=error)), T0)
    task = await load(sm, task_id)
    assert task.reminders_sent == 0 and task.attempts == 1


# --- bounded retries (M2) -------------------------------------------------------------------------


async def test_pre_send_retries_back_off_exponentially_then_stop_the_series(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    settings = settings.model_copy(update={"worker_max_attempts": 4})
    [task_id] = await seed_waiting(sm)
    failing = Poster(error=httpx.ConnectError("refused"))
    now = T0
    delays = []
    for attempt in (1, 2, 3):
        await run_reminders(sm, deps_for(settings, failing), now)
        task = await load(sm, task_id)
        assert task.attempts == attempt and task.reminders_sent == 0
        assert task.next_reminder_at is not None
        due = task.next_reminder_at.replace(tzinfo=UTC)
        delays.append((due - now).total_seconds())
        now = due
    assert delays == [BASE, 2 * BASE, 4 * BASE]
    await run_reminders(sm, deps_for(settings, failing), now)  # 4th consecutive failure: give up
    task = await load(sm, task_id)
    assert task.next_reminder_at is None and task.state is TaskState.WAITING_FOR_CONTEXT
    assert await event_kinds(sm, task_id) == ["context.reminder_stopped"], "one event, not one per retry"
    assert (await run_reminders(sm, deps_for(settings, Poster()), now + timedelta(days=30))).sent == 0


async def test_stop_event_only_when_the_stop_matched_a_row(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """L2: a permanent failure handled after a reply moved the task on records nothing."""
    [task_id] = await seed_waiting(sm)
    async with sm() as s:
        claim = await claim_reminder(s, task_id, T0, DELAYS)
        await s.commit()
    assert claim is not None
    await _reply_moves_task_on(sm, task_id)
    await reminder_job._failed(sm, deps_for(settings, None), claim, http_error(404), T0)
    await reminder_job._failed(sm, deps_for(settings, None), claim, httpx.ConnectError("x"), T0)
    assert await event_kinds(sm, task_id) == []
    assert (await load(sm, task_id)).next_reminder_at is None


# --- shutdown (L1) --------------------------------------------------------------------------------


async def test_reminder_job_stops_between_reminders_when_shutting_down(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    await seed_waiting(sm, n_tasks=3)
    gh = Poster()
    result = await run_reminders(sm, deps_for(settings, gh), T0, stopping=lambda: len(gh.posted) >= 1)
    assert result.sent == 1 and len(gh.posted) == 1


async def test_cancellation_before_the_post_hands_the_reminder_back(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    [task_id] = await seed_waiting(sm)
    entered = asyncio.Event()

    async def hang() -> None:  # resolving the client, after the claim committed
        entered.set()
        await asyncio.Event().wait()

    gh = Poster()
    job = asyncio.create_task(run_reminders(sm, deps_for(settings, gh, before=hang), T0))
    await asyncio.wait_for(entered.wait(), 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    task = await load(sm, task_id)
    assert task.reminders_sent == 0 and naive(task.next_reminder_at) == naive(T0), "due again at once"
    assert task.attempts == 0 and gh.posted == []


# --- real concurrency (Postgres only) ------------------------------------------------------------

PG_URL = os.environ.get("ODIN_TEST_POSTGRES_URL", "")


@pytest.mark.skipif(not PG_URL, reason="set ODIN_TEST_POSTGRES_URL to a scratch Postgres database")
async def test_concurrent_reminder_runners_on_postgres_send_each_once(settings: Settings) -> None:
    schema = f"odin_reminder_test_{uuid.uuid4().hex[:8]}"
    admin = create_async_engine(PG_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        PG_URL, pool_size=12, max_overflow=0, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        pg_sm = async_sessionmaker(engine, expire_on_commit=False)
        await seed_waiting(pg_sm, n_tasks=30)
        posters = [Poster() for _ in range(8)]
        await asyncio.gather(*(run_reminders(pg_sm, deps_for(settings, p), T0) for p in posters))
        posted = sorted(n for p in posters for n, _ in p.posted)
        assert posted == list(range(1, 31))
        async with pg_sm() as s:
            rows = (await s.execute(select(Task.reminders_sent, Task.version))).all()
        assert {(r.reminders_sent, r.version) for r in rows} == {(1, 1)}
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()
