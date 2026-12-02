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
from odin.orchestrator.comments import is_odin_authored
from odin.services.tasks import find_active_task, record_event, transition

log = structlog.get_logger()


class _Unresolved:
    """Sentinel: the caller did not look up the repository; the handler must do it."""


UNRESOLVED = _Unresolved()
# What the webhook route passes to handlers: the repo it already resolved (or None if the repo is
# not configured), so each delivery does a single lookup. Direct callers may omit it.
RepoArg = Repository | None | _Unresolved


async def _configured_repo(
    session: AsyncSession, payload: dict[str, Any], *, log_level: str = "info"
) -> Repository | None:
    """Pure lookup of the enabled Repository the payload refers to. Never writes."""
    full_name = (payload.get("repository") or {}).get("full_name")
    if not full_name:
        return None
    repo = (await session.execute(select(Repository).where(Repository.full_name == full_name))).scalar_one_or_none()
    if repo is None or not repo.enabled:
        if log_level == "debug":
            log.debug("intake.repo_not_configured", repo=full_name)
        else:
            log.info("intake.repo_not_configured", repo=full_name)
        return None
    return repo


async def _resolve(session: AsyncSession, payload: dict[str, Any], repo: RepoArg) -> Repository | None:
    if isinstance(repo, _Unresolved):
        return await _configured_repo(session, payload)
    return repo


async def record_installation(
    session: AsyncSession, payload: dict[str, Any], *, handled: bool = True
) -> Repository | None:
    """Look up the payload's repo once and record its ``installation.id`` (ADR-0010).

    Called by the webhook route for every signed, non-duplicate delivery, whatever the event, so
    events no handler acts on (or that a handler skips, such as Odin's own comments) still keep
    the ID current. This is the only writer of ``Repository.installation_id``. Returns the
    configured repo (or None) for the route to hand to the event handler. ``handled=False`` logs
    an unconfigured repo at debug level.
    """
    repo = await _configured_repo(session, payload, log_level="info" if handled else "debug")
    if repo is not None:
        _remember_installation(repo, payload)
    return repo


def _remember_installation(repo: Repository, payload: dict[str, Any]) -> None:
    """Keep the GitHub App installation that covers this repo current. Never clears it."""
    installation_id = (payload.get("installation") or {}).get("id")
    if not isinstance(installation_id, int) or isinstance(installation_id, bool) or installation_id <= 0:
        return
    if repo.installation_id != installation_id:
        log.info(
            "intake.installation_updated",
            repo=repo.full_name,
            old_installation_id=repo.installation_id,
            installation_id=installation_id,
        )
        repo.installation_id = installation_id


def _is_own_comment(payload: dict[str, Any], settings: Settings) -> bool:
    sender = payload.get("sender") or {}
    comment = payload.get("comment") or {}
    via_app_id = (comment.get("performed_via_github_app") or {}).get("id")
    body = comment.get("body")
    return is_odin_authored(settings, login=sender.get("login"), via_app_id=via_app_id, body=body) or is_odin_authored(
        settings, login=(comment.get("user") or {}).get("login"), via_app_id=None, body=None
    )


def _is_own_edit(payload: dict[str, Any], settings: Settings) -> bool:
    # Only the sender identifies who made this edit. issue.performed_via_github_app describes how the
    # issue was *created*, so using it would ignore human edits to any issue Odin opened.
    return is_odin_authored(settings, login=_sender(payload), via_app_id=None, body=None)


async def handle_issue_labeled(
    session: AsyncSession, payload: dict[str, Any], *, repo: RepoArg = UNRESOLVED
) -> Task | None:
    repo = await _resolve(session, payload, repo)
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


async def _active_task_for(session: AsyncSession, payload: dict[str, Any], repo_arg: RepoArg) -> Task | None:
    repo = await _resolve(session, payload, repo_arg)
    if repo is None:
        return None
    return await find_active_task(session, repo.id, payload["issue"]["number"])


async def handle_issue_comment_created(
    session: AsyncSession, payload: dict[str, Any], settings: Settings, *, repo: RepoArg = UNRESOLVED
) -> Task | None:
    """A trusted reply resumes *evaluation*, never execution (spec §17.3, ADR-0007).

    Closing the issue or removing the label does not stop a task: once started, Odin finishes.
    """
    if payload["issue"].get("pull_request") or _is_own_comment(payload, settings):
        return None
    task = await _active_task_for(session, payload, repo)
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


async def handle_issue_edited(
    session: AsyncSession, payload: dict[str, Any], settings: Settings, *, repo: RepoArg = UNRESOLVED
) -> Task | None:
    """An edit always forces re-validation against the latest description (ADR-0006).

    Mid-run, this interrupts the current step: the state change bumps ``Task.version`` so the
    worker's in-flight step is superseded; after re-validation the developer resumes the
    existing branch and applies only the delta. GitHub only lets the author or triagers edit,
    so edits are trusted.
    """
    if _is_own_edit(payload, settings):
        return None
    task = await _active_task_for(session, payload, repo)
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
