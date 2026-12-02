"""Context validation step — the mandatory gate before any code is written (spec §4)."""

import dataclasses
import hashlib
import json
from datetime import datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.protocols import ContextValidator, ContextVerdict
from odin.config import Settings
from odin.db.models import Clarification, Task, utcnow
from odin.domain.states import TaskState
from odin.domain.trust import is_trusted_commenter
from odin.github.client import GitHubGateway, IssueSnapshot
from odin.orchestrator.comments import CLARIFICATION_MARKER, comment_link, is_odin_authored
from odin.orchestrator.reminders import schedule_reminders
from odin.services.tasks import record_event, transition

log = structlog.get_logger()


def questions_for(verdict: ContextVerdict) -> list[str]:
    questions = verdict.questions or [f"Could you clarify: {m}?" for m in verdict.missing]
    conflicts = [f"These requirements appear to conflict: {c}. Which is intended?" for c in verdict.conflicts]
    return conflicts + questions


def questions_hash(questions: list[str]) -> str:
    normalized = [" ".join(q.lower().split()) for q in questions]
    return hashlib.sha256(json.dumps(normalized).encode()).hexdigest()


def render_questions(questions: list[str], follow_up: bool) -> str:
    intro = (
        "Thanks for the update. Odin still needs a little more information before it can safely implement this issue."
        if follow_up
        else "Odin needs a little more information before it can safely implement this issue."
    )
    numbered = "\n".join(f"{i}. {q}" for i, q in enumerate(questions, start=1))
    return (
        f"{CLARIFICATION_MARKER}\n{intro}\n\nCould you please clarify:\n\n{numbered}\n\n"
        "Once these details are available, Odin will re-evaluate the issue and proceed "
        "if the requirements are sufficiently clear."
    )


def render_still_waiting(link: str) -> str:
    return (
        f"{CLARIFICATION_MARKER}\nThanks for the reply. Odin re-read the whole issue, but the questions in "
        f"[this comment]({link}) are still open. Odin will continue as soon as they are answered."
    )


def trusted_view(snapshot: IssueSnapshot, settings: Settings) -> IssueSnapshot:
    """Drop comments from untrusted users (ADR-0007). Odin's own comments stay for history."""
    kept = [
        c
        for c in snapshot.comments
        if is_odin_authored(settings, login=c.author, via_app_id=c.via_app_id, body=c.body)
        or is_trusted_commenter(
            login=c.author,
            author_association=c.author_association,
            issue_author=snapshot.author,
            trusted_associations=settings.trusted_author_associations,
        )
    ]
    return dataclasses.replace(snapshot, comments=kept)


async def run_context_validation(
    session: AsyncSession,
    task: Task,
    github: GitHubGateway,
    validator: ContextValidator,
    settings: Settings,
    now: datetime | None = None,
) -> None:
    """Evaluate the *complete* latest issue context and move the task on. Caller commits.

    If a trusted edit or reply lands while this runs, the commit fails on the Task version
    check and the worker re-runs the step against the newer context.
    """
    if task.state is not TaskState.VALIDATING_CONTEXT:
        raise ValueError(f"task {task.id} is {task.state}, expected VALIDATING_CONTEXT")
    now = now or utcnow()

    snapshot = trusted_view(await github.get_issue_snapshot(task.repository.full_name, task.issue_number), settings)
    verdict = await validator.evaluate(snapshot)
    record_event(session, task, "context.verdict", verdict.model_dump())

    if verdict.issue_type == "unsupported":
        await transition(session, task, TaskState.BLOCKED, "issue type unsupported by Odin MVP")
        return

    if verdict.sufficient and not verdict.conflicts:
        task.validated_requirements = {
            "issue_type": verdict.issue_type,
            "requirements": verdict.requirements,
            "acceptance_criteria": verdict.acceptance_criteria,
        }
        task.requirements_version += 1
        if task.branch_name:
            # Re-validated after a mid-run edit: the developer resumes this branch with the delta.
            record_event(session, task, "requirements.revised", {"requirements_version": task.requirements_version})
        await transition(session, task, TaskState.READY_TO_START, "context sufficient")
        return

    questions = questions_for(verdict)
    q_hash = questions_hash(questions)
    prior_questions = (
        (
            await session.execute(
                select(Clarification)
                .where(Clarification.task_id == task.id, Clarification.kind == "question")
                .order_by(Clarification.id)
            )
        )
        .scalars()
        .all()
    )
    latest = prior_questions[-1] if prior_questions else None

    if latest is not None and latest.questions_hash == q_hash:
        # Same questions as last time: don't repeat them, acknowledge the reply and point back.
        body, kind, stored_hash = (
            render_still_waiting(comment_link(task, latest.github_comment_id)),
            "still_waiting",
            None,
        )
    else:
        body, kind, stored_hash = render_questions(questions, follow_up=latest is not None), "question", q_hash

    comment_id = await github.create_issue_comment(task.repository.full_name, task.issue_number, body)
    session.add(
        Clarification(task_id=task.id, kind=kind, github_comment_id=comment_id, body=body, questions_hash=stored_hash)
    )
    record_event(session, task, f"context.{kind}_posted", {"comment_id": comment_id})

    await transition(session, task, TaskState.WAITING_FOR_CONTEXT, "clarification requested")
    schedule_reminders(task, now, settings.clarification_reminder_delays_hours)
