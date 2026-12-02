"""Clarification reminders while WAITING_FOR_CONTEXT (ADR-0008).

After Odin asks questions and nobody replies, it nudges with exponential gaps — by default
1 day, then 2 days, then 4 days — at most ``len(delays)`` times. After the last reminder it
keeps waiting silently. There is no timeout; only a trusted reply or issue edit (webhook)
resumes the task. Any human reply that leads to a new Odin comment restarts the series.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings
from odin.db.models import Clarification, Task
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway
from odin.orchestrator.comments import CLARIFICATION_MARKER, comment_link
from odin.services.tasks import record_event


def _aware(dt: datetime) -> datetime:
    # SQLite returns naive datetimes; everything Odin stores is UTC.
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def schedule_reminders(task: Task, now: datetime, delays_hours: tuple[int, ...]) -> None:
    """Start a fresh reminder series. Call right after Odin posts a clarification."""
    task.last_prompted_at = now
    task.reminders_sent = 0
    task.next_reminder_at = now + timedelta(hours=delays_hours[0]) if delays_hours else None


def render_reminder(link: str, n: int, total: int) -> str:
    return (
        f"{CLARIFICATION_MARKER}\nFriendly reminder ({n}/{total}): Odin is still waiting on the questions in "
        f"[this comment]({link}) before it can start on this issue. Reply here whenever you're ready."
    )


async def due_reminder_tasks(session: AsyncSession, now: datetime) -> list[Task]:
    stmt = select(Task).where(
        Task.state == TaskState.WAITING_FOR_CONTEXT,
        Task.next_reminder_at.is_not(None),
        Task.next_reminder_at <= now,
    )
    return list((await session.execute(stmt)).scalars())


async def send_reminder_if_due(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, now: datetime
) -> bool:
    """Post the next reminder if one is due. Caller commits. Returns True if one was posted."""
    delays = settings.clarification_reminder_delays_hours
    if (
        task.state is not TaskState.WAITING_FOR_CONTEXT
        or task.next_reminder_at is None
        or _aware(task.next_reminder_at) > now
        or task.reminders_sent >= len(delays)
    ):
        return False

    latest_question = (
        await session.execute(
            select(Clarification)
            .where(Clarification.task_id == task.id, Clarification.kind == "question")
            .order_by(Clarification.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    n = task.reminders_sent + 1
    body = render_reminder(
        comment_link(task, latest_question.github_comment_id if latest_question else None), n, len(delays)
    )

    comment_id = await github.create_issue_comment(task.repository.full_name, task.issue_number, body)
    session.add(Clarification(task_id=task.id, kind="reminder", github_comment_id=comment_id, body=body))
    record_event(session, task, "context.reminder_posted", {"comment_id": comment_id, "n": n})

    task.reminders_sent = n
    task.last_prompted_at = now
    task.next_reminder_at = now + timedelta(hours=delays[n]) if n < len(delays) else None
    return True
