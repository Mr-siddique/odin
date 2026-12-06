"""Chunk 3b: worker leases and the claim query (ADR-0012).

Written test-first against ADR-0012, not against the implementation. Every name from
``odin.worker`` is reached through the small adapter below, so a rename is a one-line change.
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from odin.db.models import Base, Repository, Task
from odin.domain.states import TaskState
from odin.services.tasks import transition
from tests.conftest import comment_payload, issue_payload, send_webhook

# --- adapter: the only place that knows odin.worker's names -----------------------------------


def _worker() -> Any:
    import odin.worker as worker  # imported lazily so collection works before the code lands

    return worker


async def claim_next(session: AsyncSession, *, worker_id: str, states: Any, now: datetime, lease_seconds: float) -> Any:
    return await _worker().claim_next(session, worker_id=worker_id, states=states, now=now, lease_seconds=lease_seconds)


async def renew_lease(
    session: AsyncSession, task_id: int, worker_id: str, *, now: datetime, lease_seconds: float
) -> Any:
    return await _worker().renew_lease(
        session, task_id=task_id, worker_id=worker_id, now=now, lease_seconds=lease_seconds
    )


async def release_lease(session: AsyncSession, task_id: int, worker_id: str) -> Any:
    return await _worker().release_lease(session, task_id=task_id, worker_id=worker_id)


def registered_states() -> set[TaskState]:
    return set(_worker().default_steps().keys())


# --- helpers ----------------------------------------------------------------------------------

T0 = datetime(2026, 12, 2, 19, 0, 0, tzinfo=UTC)
LEASE = 300.0
VALIDATING = {TaskState.VALIDATING_CONTEXT}


def naive(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo; compare everything as naive UTC."""
    if dt is None:
        return None
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


async def add_task(
    session: AsyncSession, repo: Repository, issue: int, state: TaskState = TaskState.VALIDATING_CONTEXT, **cols: Any
) -> Task:
    task = Task(repository_id=repo.id, issue_number=issue, state=state, **cols)
    session.add(task)
    await session.commit()
    return task


async def fresh(sessionmaker: async_sessionmaker[AsyncSession], task_id: int) -> Task:
    async with sessionmaker() as s:
        return (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()


# --- claim eligibility ------------------------------------------------------------------------


async def test_only_states_with_registered_step_are_claimed(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    await add_task(session, repo, 1, TaskState.PR_CREATED)
    await add_task(session, repo, 2, TaskState.WAITING_FOR_CONTEXT)
    await add_task(session, repo, 3, TaskState.BLOCKED)
    target = await add_task(session, repo, 4, TaskState.VALIDATING_CONTEXT)

    # Context validation (chunk 5), the developer (chunk 6b: READY_TO_START, IMPLEMENTING) and the
    # developer <-> QA loop (chunk 7: QA_IN_PROGRESS, FIXING) and the reviewer (chunk 8:
    # REVIEW_IN_PROGRESS) and the PR step (chunk 9: APPROVED). PR_CREATED is terminal.
    states = registered_states()
    assert states == VALIDATING | {
        TaskState.READY_TO_START,
        TaskState.IMPLEMENTING,
        TaskState.QA_IN_PROGRESS,
        TaskState.FIXING,
        TaskState.REVIEW_IN_PROGRESS,
        TaskState.APPROVED,
    }

    async with sessionmaker() as s:
        claim = await claim_next(s, worker_id="w1", states=states, now=T0, lease_seconds=LEASE)
        assert claim is not None and claim.task_id == target.id
        assert await claim_next(s, worker_id="w1", states=states, now=T0, lease_seconds=LEASE) is None

    for issue_task_id in (1, 2, 3):
        assert (await fresh(sessionmaker, issue_task_id)).lease_owner is None


async def test_live_lease_and_future_not_before_are_skipped(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    await add_task(session, repo, 1, lease_owner="other", lease_expires_at=T0 + timedelta(seconds=60))
    await add_task(session, repo, 2, not_before=T0 + timedelta(seconds=1))
    async with sessionmaker() as s:
        assert await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE) is None
    live = await fresh(sessionmaker, 1)
    assert live.lease_owner == "other"
    assert naive(live.lease_expires_at) == naive(T0 + timedelta(seconds=60))


async def test_expired_lease_is_reclaimable(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    task = await add_task(session, repo, 1, lease_owner="crashed", lease_expires_at=T0 - timedelta(seconds=1))
    async with sessionmaker() as s:
        claim = await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
    assert claim is not None and claim.task_id == task.id and claim.worker_id == "w1"
    row = await fresh(sessionmaker, task.id)
    assert row.lease_owner == "w1"
    assert naive(row.lease_expires_at) == naive(T0 + timedelta(seconds=LEASE))


async def test_past_not_before_is_eligible(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    task = await add_task(session, repo, 1, not_before=T0 - timedelta(seconds=1))
    async with sessionmaker() as s:
        claim = await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
    assert claim is not None and claim.task_id == task.id


async def test_claim_order_not_before_nulls_first_then_id(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    backed_off = await add_task(session, repo, 1, not_before=T0 - timedelta(minutes=10))
    null_low = await add_task(session, repo, 2)
    null_high = await add_task(session, repo, 3)
    order = []
    async with sessionmaker() as s:
        for _ in range(3):
            claim = await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
            assert claim is not None
            order.append(claim.task_id)
        assert await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE) is None
    assert order == [null_low.id, null_high.id, backed_off.id]


async def test_sequential_second_claim_of_same_task_gets_nothing(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    await add_task(session, repo, 1)
    # The shared in-memory connection cannot show real concurrency; see the Postgres test below.
    async with sessionmaker() as a, sessionmaker() as b:
        first = await claim_next(a, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
        second = await claim_next(b, worker_id="w2", states=VALIDATING, now=T0, lease_seconds=LEASE)
    assert first is not None and second is None


async def test_claim_returns_current_version_and_state_and_sets_lease(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    task = await add_task(session, repo, 1)
    task.issue_title = "edited once"
    await session.commit()
    task.issue_title = "edited twice"
    await session.commit()
    assert task.version == 3

    async with sessionmaker() as s:
        claim = await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
    assert claim is not None
    assert (claim.task_id, claim.version, claim.state, claim.worker_id) == (
        task.id,
        3,
        TaskState.VALIDATING_CONTEXT,
        "w1",
    )
    row = await fresh(sessionmaker, task.id)
    assert row.version == 3, "claiming must not bump Task.version"
    assert row.lease_owner == "w1"
    assert naive(row.lease_expires_at) == naive(T0 + timedelta(seconds=LEASE))


# --- lease writes never bump Task.version -----------------------------------------------------


async def test_lease_writes_do_not_bump_version_or_break_concurrent_orm_commit(
    sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    async with sessionmaker() as setup:
        task_id = (await add_task(setup, repo, 1)).id

    async with sessionmaker() as a:
        # Session A (a webhook) loads the task...
        task_a = (await a.execute(select(Task).where(Task.id == task_id))).scalar_one()
        assert task_a.version == 1

        # ...session B (the worker) claims, renews and releases it...
        async with sessionmaker() as b:
            claim = await claim_next(b, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
            assert claim is not None and claim.version == 1
        async with sessionmaker() as b:
            await renew_lease(b, task_id, "w1", now=T0 + timedelta(seconds=100), lease_seconds=LEASE)
            await b.commit()
        async with sessionmaker() as b:
            await release_lease(b, task_id, "w1")
            await b.commit()

        # ...then A commits an ORM change. A version bump by B would raise StaleDataError here.
        task_a.issue_title = "edited by webhook"
        await a.commit()

    row = await fresh(sessionmaker, task_id)
    assert row.issue_title == "edited by webhook"
    assert row.version == 2
    assert row.lease_owner is None and row.lease_expires_at is None


# --- renew / release are guarded by owner -----------------------------------------------------


async def test_renew_and_release_with_wrong_worker_change_nothing(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    task = await add_task(session, repo, 1)
    async with sessionmaker() as s:
        assert await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE) is not None
    expires = naive(T0 + timedelta(seconds=LEASE))

    async with sessionmaker() as s:
        renewed = await renew_lease(s, task.id, "intruder", now=T0 + timedelta(seconds=200), lease_seconds=LEASE)
        await s.commit()
    assert not renewed, "renewal by a non-owner must report that it updated nothing"
    row = await fresh(sessionmaker, task.id)
    assert (row.lease_owner, naive(row.lease_expires_at), row.version) == ("w1", expires, 1)

    async with sessionmaker() as s:
        await release_lease(s, task.id, "intruder")
        await s.commit()
    row = await fresh(sessionmaker, task.id)
    assert (row.lease_owner, naive(row.lease_expires_at), row.version) == ("w1", expires, 1)

    # The owner can renew...
    async with sessionmaker() as s:
        assert await renew_lease(s, task.id, "w1", now=T0 + timedelta(seconds=200), lease_seconds=LEASE)
        await s.commit()
    row = await fresh(sessionmaker, task.id)
    assert naive(row.lease_expires_at) == naive(T0 + timedelta(seconds=200 + LEASE))
    # ...and release.
    async with sessionmaker() as s:
        await release_lease(s, task.id, "w1")
        await s.commit()
    row = await fresh(sessionmaker, task.id)
    assert row.lease_owner is None and row.lease_expires_at is None and row.version == 1


# --- every transition() resets the retry bookkeeping (lead decision) --------------------------


async def test_transition_resets_retry_bookkeeping(
    session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    task = await add_task(
        session,
        repo,
        1,
        TaskState.VALIDATING_CONTEXT,
        attempts=3,
        not_before=T0 + timedelta(hours=1),
        last_error="RuntimeError: boom",
    )
    await transition(session, task, TaskState.WAITING_FOR_CONTEXT, "questions posted")
    await session.commit()
    row = await fresh(sessionmaker, task.id)
    assert (row.attempts, row.not_before, row.last_error) == (0, None, None)


async def test_issue_edit_on_task_in_backoff_makes_it_claimable_at_once(
    client: AsyncClient, session: AsyncSession, sessionmaker: async_sessionmaker[AsyncSession], repo: Repository
) -> None:
    # A task backing off (as if a retry had been scheduled) while waiting for context.
    task = await add_task(
        session,
        repo,
        7,
        TaskState.WAITING_FOR_CONTEXT,
        attempts=3,
        not_before=T0 + timedelta(hours=1),
        last_error="RuntimeError: boom",
    )
    resp = await send_webhook(client, "issues", issue_payload("edited", label=None), "edit-1")
    assert resp.status_code == 202

    row = await fresh(sessionmaker, task.id)
    assert row.state is TaskState.VALIDATING_CONTEXT
    assert (row.attempts, row.not_before, row.last_error) == (0, None, None)
    async with sessionmaker() as s:
        claim = await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
    assert claim is not None and claim.task_id == task.id


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        pytest.param("issue_comment", comment_payload("It's the product details screen."), id="trusted-reply"),
        pytest.param("issues", issue_payload("edited", label=None), id="issue-edited"),
    ],
)
async def test_new_context_during_backoff_resets_retry_and_is_claimable_now(
    client: AsyncClient,
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    repo: Repository,
    event: str,
    payload: dict[str, Any],
) -> None:
    # Lead rule: new context (even without a state change) means the next attempt should run now.
    task = await add_task(
        session,
        repo,
        7,
        TaskState.VALIDATING_CONTEXT,
        attempts=3,
        not_before=T0 + timedelta(hours=1),
        last_error="RuntimeError: boom",
    )
    resp = await send_webhook(client, event, payload, f"ctx-{event}")
    assert resp.status_code == 202

    row = await fresh(sessionmaker, task.id)
    assert row.state is TaskState.VALIDATING_CONTEXT
    assert (row.attempts, row.not_before) == (0, None)
    async with sessionmaker() as s:
        claim = await claim_next(s, worker_id="w1", states=VALIDATING, now=T0, lease_seconds=LEASE)
    assert claim is not None and claim.task_id == task.id


# --- real concurrency (Postgres only) ---------------------------------------------------------

PG_URL = os.environ.get("ODIN_TEST_POSTGRES_URL", "")


@pytest.mark.skipif(not PG_URL, reason="set ODIN_TEST_POSTGRES_URL to a scratch Postgres database")
async def test_concurrent_claimers_on_postgres_never_share_a_task() -> None:
    """20 claimers race over 60 tasks with FOR UPDATE SKIP LOCKED: each task exactly once.

    Uses its own throwaway schema inside the given database and drops it afterwards.
    """
    schema = f"odin_claim_test_{uuid.uuid4().hex[:8]}"
    admin = create_async_engine(PG_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(
        PG_URL, pool_size=25, max_overflow=0, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sm = async_sessionmaker(engine, expire_on_commit=False)
        n_tasks, n_workers = 60, 20
        async with sm() as s:
            pg_repo = Repository(full_name="acme/shop", trigger_label="agent", installation_id=7)
            s.add(pg_repo)
            await s.flush()
            s.add_all(
                Task(repository_id=pg_repo.id, issue_number=i + 1, state=TaskState.VALIDATING_CONTEXT)
                for i in range(n_tasks)
            )
            await s.commit()

        for round_no in range(3):
            if round_no:  # free every lease for the next round
                async with sm() as s:
                    await s.execute(update(Task).values(lease_owner=None, lease_expires_at=None))
                    await s.commit()
            got: list[tuple[int, str]] = []

            async def claimer(i: int, out: list[tuple[int, str]] = got) -> None:
                while True:
                    async with sm() as s:
                        claim = await claim_next(s, worker_id=f"w{i}", states=VALIDATING, now=T0, lease_seconds=LEASE)
                    if claim is None:
                        return
                    assert claim.version == 1
                    out.append((claim.task_id, claim.worker_id))

            await asyncio.gather(*(claimer(i) for i in range(n_workers)))
            ids = [task_id for task_id, _ in got]
            assert len(ids) == n_tasks and len(set(ids)) == n_tasks, f"round {round_no}: duplicates or gaps"
            async with sm() as s:
                rows = (await s.execute(select(Task.id, Task.version, Task.lease_owner))).all()
            assert {r.version for r in rows} == {1}, "claims must not bump Task.version"
            owners = dict(got)
            assert all(r.lease_owner == owners[r.id] for r in rows)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()
