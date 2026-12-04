"""The only sanctioned way to change task state or write audit history."""

from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from odin.db.models import Task, TaskEvent, TaskTransition
from odin.domain.states import ACTIVE_STATES, TaskState, ensure_transition


async def transition(
    session: AsyncSession, task: Task, to_state: TaskState, reason: str, actor: str = "system"
) -> None:
    """Validate and apply a state transition, recording it. Caller commits."""
    ensure_transition(task.state, to_state)
    session.add(TaskTransition(task_id=task.id, from_state=task.state, to_state=to_state, reason=reason, actor=actor))
    if task.state is TaskState.WAITING_FOR_CONTEXT:
        # Reminders only exist while waiting; re-entering WAITING schedules a fresh series.
        # Force the write: the reminder job's version-neutral UPDATEs may have set a value after
        # this session loaded NULL, and an unchanged attribute would otherwise not be flushed.
        task.next_reminder_at = None
        flag_modified(task, "next_reminder_at")
    # Retry bookkeeping belongs to one step (ADR-0012): a new state gets a fresh budget and is
    # claimable at once. The worker re-writes attempts/last_error after moving a task to FAILED.
    reset_retry_budget(task)
    task.state = to_state


def reset_retry_budget(task: Task) -> None:
    """Fresh retry budget, claimable now: on every transition, and when new context arrives for a
    task already in VALIDATING_CONTEXT (it must be processed promptly, not after a backoff)."""
    task.attempts = 0
    task.not_before = None
    task.last_error = None
    # Force the write: the reminder job counts its retries in these columns with version-neutral
    # Core UPDATEs (ADR-0008), which this session may not have seen; an attribute set to the value
    # it loaded would otherwise be left out of the UPDATE and the stale count would survive.
    for column in ("attempts", "not_before", "last_error"):
        flag_modified(task, column)


def record_event(session: AsyncSession, task: Task, kind: str, payload: dict[str, Any] | None = None) -> None:
    session.add(TaskEvent(task_id=task.id, kind=kind, payload=payload or {}))


async def find_active_task(session: AsyncSession, repository_id: int, issue_number: int) -> Task | None:
    stmt = select(Task).where(
        Task.repository_id == repository_id,
        Task.issue_number == issue_number,
        Task.state.in_(ACTIVE_STATES),
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def find_latest_task(session: AsyncSession, repository_id: int, issue_number: int) -> Task | None:
    """The most recent task (highest id) for an issue, whatever its state."""
    stmt = (
        select(Task)
        .where(Task.repository_id == repository_id, Task.issue_number == issue_number)
        .order_by(Task.id.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


# Decision 23: what started the task's current validation. A trigger (the label, ``/odin``, or either
# unblocking a BLOCKED task) may lead to Claude Code; an issue edit never does. Comment replies do
# not change it. Derived from intake's own events, written in the same transaction as the state
# change they caused, so it needs no column of its own.
TRIGGER_EVENTS: dict[str, Literal["label", "edit"]] = {
    "intake.labeled": "label",
    "intake.command": "label",
    "intake.unblocked": "label",
    "intake.edited": "edit",
}


async def current_trigger(session: AsyncSession, task_id: int) -> Literal["label", "edit"]:
    """``edit`` if the task's latest trigger event is an issue edit, else ``label`` (also when
    there is none: a task created outside intake)."""
    stmt = (
        select(TaskEvent.kind)
        .where(TaskEvent.task_id == task_id, TaskEvent.kind.in_(TRIGGER_EVENTS))
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    kind = (await session.execute(stmt)).scalar_one_or_none()
    return TRIGGER_EVENTS.get(kind, "label") if kind is not None else "label"


class TaskSuperseded(Exception):
    """The task changed since the worker claimed it (a webhook edited, replied or moved it).

    A step raises it to drop its result before an irreversible side effect such as a GitHub
    comment; the worker rolls the step back and records SUPERSEDED (ADR-0012). Lives here, not in
    ``odin.worker``, so orchestrator steps can raise it without importing the worker."""


async def is_superseded(session: AsyncSession, task_id: int, expected_version: int) -> bool:
    """True if the task changed since a worker claimed it (e.g. the issue was edited mid-run).

    Workers call this between agent steps and inside long-running agent loops, and abandon the
    step when it returns True (ADR-0006). Reads the committed row, bypassing the identity map.
    """
    current = (await session.execute(select(Task.version).where(Task.id == task_id))).scalar_one_or_none()
    return current != expected_version


async def ensure_not_superseded(session: AsyncSession, task_id: int, expected_version: int) -> None:
    """Raise ``TaskSuperseded`` if the committed row's version is no longer ``expected_version``.

    Call it right before an external write (GitHub) that must not happen for stale context. The
    read is a fresh column SELECT (never the identity map); under Postgres READ COMMITTED (the
    only isolation level Odin uses) each statement sees the latest committed version."""
    if await is_superseded(session, task_id, expected_version):
        raise TaskSuperseded(f"task {task_id} changed since version {expected_version}")
