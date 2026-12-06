"""Claiming tasks and holding their leases (ADR-0012).

Every write to ``lease_owner`` / ``lease_expires_at`` here is a Core ``UPDATE`` on the table, never
an ORM attribute change, so it does not bump ``Task.version``: a lease renewal must never make a
concurrent webhook commit fail with ``StaleDataError``. The statements also pin ``updated_at`` to
itself so the column's ``onupdate`` does not fire; it keeps meaning "business data changed".

``claim_next`` owns its transaction and commits. ``renew_lease`` and ``release_lease`` run in the
caller's transaction and do not commit (the success path releases inside the step's own commit).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import ColumnElement, CursorResult, Table, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from odin.db.models import Task
from odin.domain.states import TaskState

_TASKS = cast(Table, Task.__table__)
_C = _TASKS.c

# Without SKIP LOCKED (SQLite) two claimers can read the same row; the loser's guarded UPDATE
# matches nothing and it simply looks again.
_CLAIM_ATTEMPTS = 5


@dataclass(frozen=True)
class Claim:
    """A task this worker holds the lease on, as it was when claimed."""

    task_id: int
    version: int
    state: TaskState
    worker_id: str


def as_utc(dt: datetime) -> datetime:
    """Odin stores UTC. SQLite drops tzinfo on the way in, so normalise before comparing."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _lease_free(now: datetime) -> ColumnElement[bool]:
    return or_(_C.lease_expires_at.is_(None), _C.lease_expires_at <= now)


def _eligible(now: datetime) -> ColumnElement[bool]:
    return or_(_C.not_before.is_(None), _C.not_before <= now)


def _rowcount(result: Any) -> int:
    return cast(CursorResult[Any], result).rowcount


async def claim_next(
    session: AsyncSession,
    *,
    worker_id: str,
    states: Iterable[TaskState],
    now: datetime,
    lease_seconds: float,
) -> Claim | None:
    """Lease one runnable task to ``worker_id`` and commit, or return None if there is none.

    Runnable: in one of ``states`` (the states with a registered step), no live lease, and past
    its backoff (``not_before``). Oldest backoff first (never-failed tasks before retries), then
    by id. On Postgres the row is read ``FOR UPDATE SKIP LOCKED``, so concurrent claimers never
    wait on or receive the same row; everywhere the UPDATE is guarded by "lease still free and
    version unchanged", so two workers can never both get it.
    """
    wanted = list(states)
    if not wanted:
        return None
    now = as_utc(now)
    for _ in range(_CLAIM_ATTEMPTS):
        row = (
            await session.execute(
                select(_C.id, _C.version, _C.state)
                .where(_C.state.in_(wanted), _lease_free(now), _eligible(now))
                .order_by(_C.not_before.asc().nulls_first(), _C.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).first()
        if row is None:
            await session.commit()  # end the read transaction
            return None
        task_id, version, state = int(row[0]), int(row[1]), TaskState(row[2])
        result = await session.execute(
            update(_TASKS)
            .where(_C.id == task_id, _C.version == version, _lease_free(now))
            .values(
                lease_owner=worker_id,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                updated_at=_C.updated_at,
            )
        )
        if _rowcount(result) == 1:
            await session.commit()
            return Claim(task_id=task_id, version=version, state=state, worker_id=worker_id)
        await session.rollback()
    return None


async def renew_lease(
    session: AsyncSession, *, task_id: int, worker_id: str, now: datetime, lease_seconds: float
) -> bool:
    """Extend the lease if ``worker_id`` still holds it. False means the lease was lost. No commit."""
    result = await session.execute(
        update(_TASKS)
        .where(_C.id == task_id, _C.lease_owner == worker_id)
        .values(lease_expires_at=as_utc(now) + timedelta(seconds=lease_seconds), updated_at=_C.updated_at)
    )
    return _rowcount(result) == 1


async def release_lease(
    session: AsyncSession,
    *,
    task_id: int,
    worker_id: str,
    reset_failures: bool = False,
    expected_version: int | None = None,
) -> bool:
    """Drop the lease if ``worker_id`` still holds it; False if it did not. No commit.

    ``reset_failures`` also clears ``attempts`` / ``not_before`` / ``last_error`` (a step
    succeeded), in the same version-neutral UPDATE. ``expected_version`` additionally requires
    the row to still be at that version: the step's commit uses it so that "nobody superseded
    me" and "release" are one atomic check (Postgres re-evaluates the predicate under the row
    lock), even for a step that never dirtied the tasks row.
    """
    values: dict[str, Any] = {"lease_owner": None, "lease_expires_at": None, "updated_at": _C.updated_at}
    if reset_failures:
        values |= {"attempts": 0, "not_before": None, "last_error": None}
    guard = and_(_C.id == task_id, _C.lease_owner == worker_id)
    if expected_version is not None:
        guard = and_(guard, _C.version == expected_version)
    result = await session.execute(update(_TASKS).where(guard).values(**values))
    return _rowcount(result) == 1
