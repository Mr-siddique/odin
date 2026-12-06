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
(``load_checkpoint``: the latest one of the current state and scope) and hands it over in the step
context. Every write is claim-checked by the sink (review 22 M1): it is written only while the
worker still holds the task as claimed, so a stale worker can never add a checkpoint.

Without a sink (tests calling a step directly) nothing is saved; the step simply has no checkpoint
to resume from on retry.
"""

import asyncio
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

# ``(name, data)``. The sink writes only if the worker still holds the task as claimed (lease owner,
# version, state, lease not expired), checked in the same transaction as the write, and raises
# ``CheckpointRefused`` otherwise (QA-22 F1, review 22 M1).
CheckpointSink = Callable[[str, Mapping[str, Any]], Awaitable[None]]

# A required checkpoint is tried this many times (a DB blip must not end a run; QA-22 F3).
REQUIRED_SAVE_ATTEMPTS = 3
_RETRY_DELAY_SECONDS = 0.2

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


class CheckpointNotSaved(RuntimeError):
    """A ``required`` checkpoint could not be saved (the step must not go on)."""


class CheckpointRefused(RuntimeError):
    """The sink refused the checkpoint: the worker no longer holds the task as claimed (its lease
    expired or was taken over, or the task changed). Never retried."""


async def save_checkpoint(name: str, data: Mapping[str, Any], *, required: bool = False) -> bool:
    """Save a checkpoint for a retry of the current step. Returns whether it was saved.

    Not ``required`` (an optimisation: a retry without it redoes the cheap part or takes the safe
    path): never raises. ``required`` (a record the next attempt must see: "Claude Code started",
    decision 22): tried up to ``REQUIRED_SAVE_ATTEMPTS`` times, then raises ``CheckpointNotSaved``,
    so the step stops before the action the checkpoint guards. A refusal (the claim is no longer
    held: QA-22 F1, a worker whose lease expired must not launch Claude Code) is never retried and
    raises ``CheckpointNotSaved`` at once when ``required``. Without a sink (a step called
    directly, no worker) nothing is saved either way."""
    sink = _sink.get()
    if sink is None:
        log.info("checkpoint.no_sink", name=name)
        return False
    attempts = REQUIRED_SAVE_ATTEMPTS if required else 1
    for attempt in range(1, attempts + 1):
        try:
            await sink(name, data)
            return True
        except CheckpointRefused as exc:
            log.warning("checkpoint.refused", name=name, error=str(exc))
            if required:
                raise CheckpointNotSaved(f"the {name} checkpoint was refused: {exc}") from exc
            return False
        except Exception as exc:
            log.exception("checkpoint.save_failed", name=name, attempt=attempt)
            if attempt == attempts:
                if required:
                    raise CheckpointNotSaved(f"could not save the {name} checkpoint") from exc
                return False
            await asyncio.sleep(_RETRY_DELAY_SECONDS * attempt)
    return False


async def checkpoint_scope(session: AsyncSession, task_id: int) -> int:
    """The id of the task's latest state transition (0 if none): a checkpoint is valid only while
    it is unchanged."""
    latest = await session.execute(select(func.max(TaskTransition.id)).where(TaskTransition.task_id == task_id))
    return int(latest.scalar_one_or_none() or 0)


def checkpoint_payload(name: str, data: Mapping[str, Any], *, state: TaskState, scope: int) -> dict[str, Any]:
    return {"name": name, "data": dict(data), "state": state.value, "scope": scope}


async def load_checkpoint(session: AsyncSession, task_id: int, state: TaskState, scope: int) -> Checkpoint | None:
    """The latest checkpoint saved by a step of ``state`` in this ``scope`` (review 22 M1: the
    latest *matching* one, so a checkpoint of another scope written later can never hide it); None
    if there is none. A matching checkpoint with a malformed name or data is returned as
    ``Checkpoint("", {})``: the step decides what an unreadable checkpoint means."""
    stmt = (
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task_id, TaskEvent.kind == CHECKPOINT_KIND)
        .order_by(TaskEvent.id.desc())
    )
    for payload in (await session.execute(stmt)).scalars():
        if not isinstance(payload, Mapping) or payload.get("state") != state.value or payload.get("scope") != scope:
            continue
        name, data = payload.get("name"), payload.get("data")
        if not isinstance(name, str) or not isinstance(data, Mapping):
            return Checkpoint(name="", data={})
        return Checkpoint(name=name, data=data)
    return None
