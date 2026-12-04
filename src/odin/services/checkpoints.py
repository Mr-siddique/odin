"""Step checkpoints: what a long step already did, kept across its retries (ADR-0017).

A step's own writes roll back when it fails. When the expensive part of a step is done (the
developer's Claude Code run and the branch push) and only a cheap, retryable part is left (a GitHub
comment, the state change), the step saves a checkpoint; a retry of the same step resumes from it
instead of doing the expensive part again.

The checkpoint travels on a side channel like agent usage (``agents.usage``): the worker installs a
sink for one step (a ``ContextVar``) that writes a ``TaskEvent(kind="step.checkpoint")`` in its own
short transaction, so it survives the step's rollback. It is bound to the task's state and to its
latest ``TaskTransition``: any state change (an issue edit, FAILED, a new label) invalidates it, so
only a retry of the very same step instance ever sees it. The worker reads it before the step
(``load_checkpoint``) and hands it over in the step context.

Without a sink (tests calling a step directly) nothing is saved; the step simply has no checkpoint
to resume from on retry.
"""

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.db.models import TaskEvent, TaskTransition
from odin.domain.states import TaskState

log = structlog.get_logger()

CHECKPOINT_KIND = "step.checkpoint"

CheckpointSink = Callable[[str, Mapping[str, Any]], Awaitable[None]]

_sink: ContextVar[CheckpointSink | None] = ContextVar("odin_checkpoint_sink", default=None)


@dataclass(frozen=True)
class Checkpoint:
    name: str
    data: Mapping[str, Any]


@contextmanager
def checkpoint_sink(sink: CheckpointSink) -> Iterator[None]:
    """Route ``save_checkpoint`` calls made in this context to ``sink``."""
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


async def save_checkpoint(name: str, data: Mapping[str, Any]) -> bool:
    """Save a checkpoint for a retry of the current step. Never raises: a checkpoint is an
    optimisation (a retry without it redoes the work). Returns whether it was saved."""
    sink = _sink.get()
    if sink is None:
        log.info("checkpoint.no_sink", name=name)
        return False
    try:
        await sink(name, data)
    except Exception:
        log.exception("checkpoint.save_failed", name=name)
        return False
    return True


async def checkpoint_scope(session: AsyncSession, task_id: int) -> int:
    """The id of the task's latest state transition (0 if none): a checkpoint is valid only while
    it is unchanged."""
    latest = await session.execute(select(func.max(TaskTransition.id)).where(TaskTransition.task_id == task_id))
    return int(latest.scalar_one_or_none() or 0)


def checkpoint_payload(name: str, data: Mapping[str, Any], *, state: TaskState, scope: int) -> dict[str, Any]:
    return {"name": name, "data": dict(data), "state": state.value, "scope": scope}


async def load_checkpoint(session: AsyncSession, task_id: int, state: TaskState, scope: int) -> Checkpoint | None:
    """The latest checkpoint saved by a step of ``state`` in this ``scope``; None if there is none
    or the task has changed state since it was saved."""
    stmt = (
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task_id, TaskEvent.kind == CHECKPOINT_KIND)
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    payload = (await session.execute(stmt)).scalar_one_or_none()
    if not isinstance(payload, Mapping):
        return None
    name, data = payload.get("name"), payload.get("data")
    if payload.get("state") != state.value or payload.get("scope") != scope:
        return None
    if not isinstance(name, str) or not isinstance(data, Mapping):
        return None
    return Checkpoint(name=name, data=data)
