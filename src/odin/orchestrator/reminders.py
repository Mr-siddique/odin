"""Clarification reminders while WAITING_FOR_CONTEXT (ADR-0008).

After Odin asks questions and nobody replies, it nudges with exponential gaps — by default
1 day, then 2 days, then 4 days — at most ``len(delays)`` times. After the last reminder it
keeps waiting silently. There is no timeout; only a trusted reply or issue edit (webhook)
resumes the task. Any human reply that leads to a new Odin comment restarts the series.

Delivery (the worker's reminder job, ``odin.worker.reminders``) is **at most once** per reminder:

1. ``claim_reminder`` advances the bookkeeping (``reminders_sent``, ``next_reminder_at``) with a
   guarded compare-and-set UPDATE, and the caller commits it *before* posting. Of several
   workers that see the same due row, only one UPDATE matches.
2. The caller posts the comment with no transaction open.
3. ``record_reminder_posted`` stores the ``Clarification`` and event. On a failure that provably
   happened before GitHub could create the comment, ``release_reminder`` hands the reminder back
   (due again later, counting ``Task.attempts``) or ``stop_reminders`` ends the series. When the
   POST may have reached GitHub (timeout after sending, 5xx, unreadable response), the reminder is
   consumed: ``record_reminder_outcome_unknown``.

A crash between (1) and (3) loses that one reminder rather than posting it twice (G4).

``Task.attempts`` / ``last_error`` count consecutive pre-send failures of the current reminder
(no step runs in WAITING_FOR_CONTEXT, so the columns are free there; ``transition()`` resets them).

Every write to the ``tasks`` row here is a Core UPDATE that pins ``updated_at`` and never bumps
``Task.version``, like the worker's lease columns (ADR-0012). An ORM write would make a concurrent
webhook's commit fail with ``StaleDataError`` and lose that delivery, and reminder bookkeeping is
not a business change a worker step should treat as supersession. These functions never commit.

Every step after the claim is guarded by the claim's identity: ``state = WAITING_FOR_CONTEXT``,
``reminders_sent = n`` *and* ``last_prompted_at`` equal to the value the claim read. The last one
identifies the series and the position in it: ``schedule_reminders`` sets it when a series starts
and ``record_reminder_posted`` sets it after each reminder. Without it, a claim that stalled
across a reply and a new clarification would match the new series at the same ``n`` again (ABA)
and post a duplicate. A reply that moved the task on wins, and ``transition()`` forces
``next_reminder_at = NULL`` on leaving that state.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Table, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from odin.db.models import Clarification, Task, TaskEvent
from odin.domain.states import TaskState
from odin.orchestrator.comments import CLARIFICATION_MARKER, comment_link

_TASKS = cast(Table, Task.__table__)
_C = _TASKS.c
_WAITING = TaskState.WAITING_FOR_CONTEXT


def _rowcount(result: Any) -> int:
    return cast(CursorResult[Any], result).rowcount


def schedule_reminders(task: Task, now: datetime, delays_hours: tuple[int, ...]) -> None:
    """Start a fresh reminder series. Call right after Odin posts a clarification (in a step)."""
    task.last_prompted_at = now
    task.reminders_sent = 0
    task.next_reminder_at = now + timedelta(hours=delays_hours[0]) if delays_hours else None


def render_reminder(link: str, n: int, total: int) -> str:
    return (
        f"{CLARIFICATION_MARKER}\nFriendly reminder ({n}/{total}): Odin is still waiting on the questions in "
        f"[this comment]({link}) before it can start on this issue. Reply here whenever you're ready."
    )


@dataclass(frozen=True)
class ReminderClaim:
    """A reminder this caller won the right to post. ``n`` is its 1-based number in the series."""

    task_id: int
    repository_id: int
    n: int
    total: int
    # ``last_prompted_at`` when claimed: identifies the series and the previous Odin comment.
    series: datetime | None
    # Consecutive pre-send failures of this reminder before this claim (``Task.attempts``).
    attempts: int = 0


def _due(now: datetime, total: int) -> Any:
    return (
        _C.state == _WAITING,
        _C.next_reminder_at.is_not(None),
        _C.next_reminder_at <= now,
        _C.reminders_sent < total,
    )


async def due_reminder_ids(
    session: AsyncSession, now: datetime, delays_hours: tuple[int, ...], *, limit: int = 100
) -> list[int]:
    """Ids of tasks with a reminder due at ``now``, most overdue first. Read-only."""
    stmt = select(_C.id).where(*_due(now, len(delays_hours))).order_by(_C.next_reminder_at, _C.id).limit(limit)
    return [int(i) for i in (await session.execute(stmt)).scalars()]


async def claim_reminder(
    session: AsyncSession, task_id: int, now: datetime, delays_hours: tuple[int, ...]
) -> ReminderClaim | None:
    """Advance the series past the due reminder if it is still due; None if it is not (or someone
    else got there first). The caller commits before posting. Version-neutral."""
    total = len(delays_hours)
    row = (
        await session.execute(
            select(_C.reminders_sent, _C.repository_id, _C.last_prompted_at, _C.attempts).where(
                _C.id == task_id, *_due(now, total)
            )
        )
    ).first()
    if row is None:
        return None
    sent, repository_id, series, attempts = int(row[0]), int(row[1]), row[2], int(row[3] or 0)
    n = sent + 1
    next_at = now + timedelta(hours=delays_hours[n]) if n < total else None
    result = await session.execute(
        update(_TASKS)
        .where(_C.id == task_id, _C.reminders_sent == sent, _same_series(series), *_due(now, total))
        .values(reminders_sent=n, next_reminder_at=next_at, updated_at=_C.updated_at)
    )
    if _rowcount(result) != 1:
        return None
    return ReminderClaim(
        task_id=task_id, repository_id=repository_id, n=n, total=total, series=series, attempts=attempts
    )


def _same_series(series: datetime | None) -> Any:
    return _C.last_prompted_at.is_(None) if series is None else _C.last_prompted_at == series


def _ours(claim: ReminderClaim) -> Any:
    """The row is still waiting at exactly this claim: same state, position and series."""
    return (_C.id == claim.task_id, _C.state == _WAITING, _C.reminders_sent == claim.n, _same_series(claim.series))


async def reminder_still_wanted(session: AsyncSession, claim: ReminderClaim) -> Task | None:
    """The task, if it is still waiting at this claim (no reply, restart or newer claim since)."""
    stmt = select(Task).where(*_ours(claim)).execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one_or_none()


async def render_reminder_for(session: AsyncSession, task: Task, claim: ReminderClaim) -> str:
    """The reminder body, linking to the latest open questions. Read-only."""
    latest_question = (
        await session.execute(
            select(Clarification.github_comment_id)
            .where(Clarification.task_id == task.id, Clarification.kind == "question")
            .order_by(Clarification.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return render_reminder(comment_link(task, latest_question), claim.n, claim.total)


async def record_reminder_posted(
    session: AsyncSession, claim: ReminderClaim, comment_id: int, body: str, now: datetime
) -> None:
    """Audit the posted reminder. Inserts plus a version-neutral ``last_prompted_at`` update (and a
    fresh failure budget), skipped if the task moved on during the POST (a newer series keeps its
    own value)."""
    session.add(Clarification(task_id=claim.task_id, kind="reminder", github_comment_id=comment_id, body=body))
    session.add(
        TaskEvent(
            task_id=claim.task_id, kind="context.reminder_posted", payload={"comment_id": comment_id, "n": claim.n}
        )
    )
    await _advance(session, claim, now)


async def record_reminder_outcome_unknown(
    session: AsyncSession, claim: ReminderClaim, error: str, now: datetime
) -> None:
    """The POST may or may not have created the comment: treat the reminder as posted (the claim
    already scheduled the next one) so it is never sent twice."""
    session.add(
        TaskEvent(
            task_id=claim.task_id, kind="context.reminder_outcome_unknown", payload={"n": claim.n, "error": error}
        )
    )
    await _advance(session, claim, now)


async def _advance(session: AsyncSession, claim: ReminderClaim, now: datetime) -> None:
    await session.execute(
        update(_TASKS)
        .where(*_ours(claim))
        .values(last_prompted_at=now, attempts=0, last_error=None, updated_at=_C.updated_at)
    )


async def release_reminder(
    session: AsyncSession, claim: ReminderClaim, retry_at: datetime, *, attempts: int, error: str | None = None
) -> bool:
    """Hand an unposted reminder back: due again at ``retry_at``, with ``attempts`` consecutive
    failures recorded (and ``error`` as ``last_error`` if given). False if the task moved on
    (nothing written)."""
    values: dict[str, Any] = {
        "reminders_sent": claim.n - 1,
        "next_reminder_at": retry_at,
        "attempts": attempts,
        "updated_at": _C.updated_at,
    }
    if error is not None:
        values["last_error"] = error
    result = await session.execute(update(_TASKS).where(*_ours(claim)).values(**values))
    return _rowcount(result) == 1


async def stop_reminders(session: AsyncSession, claim: ReminderClaim, error: str) -> bool:
    """End the series (permanent GitHub error or retries exhausted). The task keeps waiting for a
    reply. False if the task moved on (nothing written)."""
    result = await session.execute(
        update(_TASKS)
        .where(*_ours(claim))
        .values(next_reminder_at=None, attempts=0, last_error=error, updated_at=_C.updated_at)
    )
    return _rowcount(result) == 1
