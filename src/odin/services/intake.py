"""GitHub webhook intake (spec §3, §4 "When someone replies", §12).

Handlers only record facts and move tasks into a state the worker picks up. They never run
agents inline: webhooks must return fast and be safe to redeliver.
"""

from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings
from odin.db.models import Repository, Task, TaskTransition
from odin.domain.states import EXECUTION_STATES, TaskState
from odin.domain.trust import is_trusted_commenter
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.services.tasks import find_active_task, record_event, transition

log = structlog.get_logger()


async def _configured_repo(session: AsyncSession, payload: dict[str, Any]) -> Repository | None:
    full_name = payload.get("repository", {}).get("full_name")
    if not full_name:
        return None
    repo = (await session.execute(select(Repository).where(Repository.full_name == full_name))).scalar_one_or_none()
    if repo is None or not repo.enabled:
        log.info("intake.repo_not_configured", repo=full_name)
        return None
    return repo


def _is_own_comment(payload: dict[str, Any], settings: Settings) -> bool:
    sender = payload.get("sender") or {}
    comment = payload.get("comment") or {}
    return (
        sender.get("login") == settings.github_bot_login
        or (comment.get("user") or {}).get("login") == settings.github_bot_login
        or CLARIFICATION_MARKER in (comment.get("body") or "")
    )


async def handle_issue_labeled(session: AsyncSession, payload: dict[str, Any]) -> Task | None:
    repo = await _configured_repo(session, payload)
    if repo is None:
        return None
    if (payload.get("label") or {}).get("name") != repo.trigger_label:
        return None

    issue = payload["issue"]
    if issue.get("pull_request") or issue.get("state") != "open":
        return None

    existing = await find_active_task(session, repo.id, issue["number"])
    if existing is not None:
        log.info("intake.task_exists", task_id=existing.id)
        return existing

    task = Task(
        repository_id=repo.id,
        issue_number=issue["number"],
        issue_title=issue.get("title", "")[:1024],
        issue_url=issue.get("html_url", ""),
        state=TaskState.RECEIVED,
    )
    session.add(task)
    await session.flush()
    record_event(session, task, "intake.labeled", {"sender": (payload.get("sender") or {}).get("login")})
    # Creation is the one transition with no from_state, so it is recorded directly.
    session.add(
        TaskTransition(task_id=task.id, from_state=None, to_state=TaskState.RECEIVED, reason="agent label applied")
    )
    await transition(session, task, TaskState.VALIDATING_CONTEXT, "begin context evaluation")
    return task


def _sender(payload: dict[str, Any]) -> str | None:
    return (payload.get("sender") or {}).get("login")


async def _active_task_for(session: AsyncSession, payload: dict[str, Any]) -> Task | None:
    repo = await _configured_repo(session, payload)
    if repo is None:
        return None
    return await find_active_task(session, repo.id, payload["issue"]["number"])


async def handle_issue_comment_created(
    session: AsyncSession, payload: dict[str, Any], settings: Settings
) -> Task | None:
    """A trusted reply resumes *evaluation*, never execution (spec §17.3, ADR-0007).

    Closing the issue or removing the label does not stop a task: once started, Odin finishes.
    """
    if payload["issue"].get("pull_request") or _is_own_comment(payload, settings):
        return None
    task = await _active_task_for(session, payload)
    if task is None:
        return None

    comment = payload.get("comment") or {}
    trusted = is_trusted_commenter(
        login=(comment.get("user") or {}).get("login", ""),
        author_association=comment.get("author_association"),
        issue_author=((payload["issue"].get("user") or {}).get("login", "")),
        trusted_associations=settings.trusted_author_associations,
    )
    if not trusted:
        record_event(session, task, "intake.comment_ignored_untrusted", {"sender": _sender(payload)})
        return task

    record_event(session, task, "intake.comment", {"sender": _sender(payload), "comment_id": comment.get("id")})
    if task.state is TaskState.WAITING_FOR_CONTEXT:
        await transition(session, task, TaskState.VALIDATING_CONTEXT, "new reply on issue")
    elif task.state is TaskState.VALIDATING_CONTEXT:
        task.context_revision += 1  # invalidate any in-flight evaluation of older context
    return task


async def handle_issue_edited(session: AsyncSession, payload: dict[str, Any], settings: Settings) -> Task | None:
    """An edit always forces re-validation against the latest description (ADR-0006).

    Mid-run, this interrupts the current step: the state change bumps ``Task.version`` so the
    worker's in-flight step is superseded; after re-validation the developer resumes the
    existing branch and applies only the delta. GitHub only lets the author or triagers edit,
    so edits are trusted.
    """
    if _sender(payload) == settings.github_bot_login:
        return None
    task = await _active_task_for(session, payload)
    if task is None:
        return None

    changed = sorted((payload.get("changes") or {}).keys())
    record_event(session, task, "intake.edited", {"sender": _sender(payload), "changed": changed})
    task.context_revision += 1

    if task.state is TaskState.WAITING_FOR_CONTEXT:
        await transition(session, task, TaskState.VALIDATING_CONTEXT, "issue description edited")
    elif task.state in EXECUTION_STATES:
        record_event(session, task, "requirements.changed", {"interrupted_state": task.state.value})
        await transition(
            session, task, TaskState.VALIDATING_CONTEXT, f"issue edited during {task.state.value}; re-validating"
        )
    return task
