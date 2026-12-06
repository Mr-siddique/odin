"""Database facts for resuming a re-triggered task at its failed QA or review step (decision 33,
ADR-0023). The decision itself is ``domain.resume.resume_target`` (pure). Reads only; caller commits.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.db.models import Approval, Task, TaskEvent, TaskTransition
from odin.domain.gates import ApprovalKind
from odin.domain.resume import REQUIREMENTS_ACCEPTED_EVENT, RESUME_POINT_EVENT, QAVerdict, ResumePoint
from odin.domain.states import TaskState


async def _latest_payload(session: AsyncSession, task_id: int, kind: str) -> object:
    stmt = (
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task_id, TaskEvent.kind == kind)
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def latest_resume_point(session: AsyncSession, task_id: int) -> ResumePoint | None:
    return ResumePoint.from_payload(await _latest_payload(session, task_id, RESUME_POINT_EVENT))


async def latest_block(session: AsyncSession, task_id: int) -> tuple[TaskState | None, int | None]:
    """The latest transition into BLOCKED: its from-state, and the id of the transition before it
    (the one that started the step that blocked)."""
    rows = (
        await session.execute(
            select(TaskTransition.id, TaskTransition.from_state, TaskTransition.to_state)
            .where(TaskTransition.task_id == task_id)
            .order_by(TaskTransition.id.desc())
        )
    ).all()
    for i, (_, from_state, to_state) in enumerate(rows):
        if to_state is TaskState.BLOCKED:
            before = rows[i + 1][0] if i + 1 < len(rows) else None
            return from_state, before
    return None, None


async def accepted_fingerprint(session: AsyncSession, task_id: int, requirements_version: int) -> str | None:
    """The issue fingerprint recorded when the requirements of ``requirements_version`` were accepted
    (None for requirements accepted before decision 33, or another version)."""
    payload = await _latest_payload(session, task_id, REQUIREMENTS_ACCEPTED_EVENT)
    if not isinstance(payload, dict) or payload.get("requirements_version") != requirements_version:
        return None
    fingerprint = payload.get("fingerprint")
    return fingerprint if isinstance(fingerprint, str) else None


async def latest_qa_verdict(session: AsyncSession, task: Task) -> QAVerdict | None:
    stmt = (
        select(Approval)
        .where(Approval.task_id == task.id, Approval.kind == ApprovalKind.QA)
        .order_by(Approval.id.desc())
        .limit(1)
    )
    qa = (await session.execute(stmt)).scalar_one_or_none()
    return None if qa is None else QAVerdict(qa.commit_sha, qa.approved, qa.requirements_version)
