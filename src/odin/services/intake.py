"""GitHub webhook intake (spec §3, §4 "When someone replies", §12).

Handlers only record facts and move tasks into a state the worker picks up. They never run
agents inline: webhooks must return fast and be safe to redeliver.
"""

from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from odin.config import Settings, get_settings
from odin.db.models import Repository, Task, TaskEvent, TaskTransition
from odin.domain.commands import ODIN_COMMAND, has_odin_command
from odin.domain.states import EXECUTION_STATES, TaskState
from odin.domain.trust import can_start_task, is_trusted_commenter
from odin.orchestrator.comments import is_odin_authored
from odin.services.tasks import (
    TRIGGER_EVENTS,
    find_active_task,
    find_latest_task,
    record_event,
    reset_retry_budget,
    transition,
)

log = structlog.get_logger()

# The intake events that start or unblock a task (decision 23's "label" trigger).
TRIGGER_KINDS = tuple(kind for kind, trigger in TRIGGER_EVENTS.items() if trigger == "label")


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
    the ID current. Besides ``services.github_access`` (lookup when missing or stale), this is the
    only writer of ``Repository.installation_id``. Returns the configured repo (or None) for the
    route to hand to the event handler. ``handled=False`` logs an unconfigured repo at debug level.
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
    session: AsyncSession,
    payload: dict[str, Any],
    *,
    repo: RepoArg = UNRESOLVED,
    settings: Settings | None = None,
) -> Task | None:
    """The trigger label starts, unblocks or (with a PR open) ignores a task (ADR-0010).

    ``settings`` defaults to ``get_settings()`` for callers that do not pass it.
    """
    settings = settings or get_settings()
    repo = await _resolve(session, payload, repo)
    if repo is None:
        return None
    if (payload.get("label") or {}).get("name") != repo.trigger_label:
        return None

    issue = payload["issue"]
    if issue.get("pull_request") or issue.get("state") != "open":
        return None

    # Outsiders cannot label issues by hand, so "the issue author labelled it" plus "the author is
    # not an insider" means an issue template or form applied the label at creation. Ignore it.
    sender = (payload.get("sender") or {}).get("login")
    issue_author = (issue.get("user") or {}).get("login")
    if (
        sender
        and sender == issue_author
        and not can_start_task(
            author_association=issue.get("author_association"),
            trusted_associations=settings.trusted_author_associations,
        )
    ):
        log.info("intake.label_ignored_untrusted_template", repo=repo.full_name, sender=sender)
        return None

    existing = await find_active_task(session, repo.id, issue["number"])
    if existing is not None:
        log.info("intake.task_exists", task_id=existing.id)
        return existing

    sender = (payload.get("sender") or {}).get("login")
    task = await _start_or_resume(
        session,
        repo,
        issue,
        trigger="label",
        event_kind="intake.labeled",
        event_data={"sender": sender, "github_at": _github_time(payload)},
        create_reason="agent label applied",
        unblock_reason="agent label re-applied: unblocked",
    )
    if task is None:  # lost a race with a concurrent trigger: same outcome as "task exists"
        task = await find_active_task(session, repo.id, issue["number"])
        if task is not None:
            log.info("intake.task_exists", task_id=task.id)
    return task


async def _start_or_resume(
    session: AsyncSession,
    repo: Repository,
    issue: dict[str, Any],
    *,
    trigger: str,
    event_kind: str,
    event_data: dict[str, Any],
    create_reason: str,
    unblock_reason: str,
) -> Task | None:
    """A trigger arrived while the issue has no active task. Decide by the latest task:

    - BLOCKED: resume that same task from re-validation (``intake.unblocked``).
    - PR_CREATED: start nothing; record ``intake.trigger_ignored_pr_open`` and return it.
    - FAILED, CANCELLED or none: create a fresh task.

    Returns None only if a concurrent trigger won the race; the caller re-reads the active task.
    """
    latest = await find_latest_task(session, repo.id, issue["number"])
    if latest is not None and latest.state is TaskState.BLOCKED:
        return latest if await _unblock(session, latest, reason=unblock_reason, event_data=event_data) else None
    if latest is not None and latest.state is TaskState.PR_CREATED:
        record_event(
            session, latest, "intake.trigger_ignored_pr_open", {"sender": event_data.get("sender"), "trigger": trigger}
        )
        return latest
    return await _create_task(session, repo, issue, event_kind=event_kind, event_data=event_data, reason=create_reason)


async def _unblock(session: AsyncSession, task: Task, *, reason: str, event_data: dict[str, Any]) -> bool:
    """BLOCKED -> VALIDATING_CONTEXT on the same task. False if a concurrent trigger got there first.

    The task becomes active again, so ``uq_tasks_active_issue`` applies. The update runs in a
    savepoint: a concurrent unblock fails the ``Task.version`` check (StaleDataError) and a
    concurrent active task fails the index (IntegrityError); either way only this update is
    rolled back.
    """
    task_id = task.id  # read before the savepoint: a rollback expires ``task``
    await session.flush()  # keep earlier pending work (e.g. installation_id) out of the savepoint
    try:
        async with session.begin_nested():
            await transition(session, task, TaskState.VALIDATING_CONTEXT, reason)
            task.context_revision += 1
            await session.flush()
    except (IntegrityError, StaleDataError):
        log.info("intake.unblock_race_lost", task_id=task_id)
        return False
    record_event(session, task, "intake.unblocked", event_data)
    return True


async def _create_task(
    session: AsyncSession,
    repo: Repository,
    issue: dict[str, Any],
    *,
    event_kind: str,
    event_data: dict[str, Any],
    reason: str,
) -> Task | None:
    """Create a task for ``issue`` and move it to VALIDATING_CONTEXT. Shared by both triggers.

    Returns None if a concurrent delivery created the active task first: the insert collides on
    ``uq_tasks_active_issue`` (raised at flush on Postgres). The insert runs in a savepoint, so
    only it is rolled back; the caller's WebhookDelivery row and other work survive, and the
    caller re-reads the winner with ``find_active_task``. The route's commit-time IntegrityError
    handler remains as a backstop.
    """
    task = Task(
        repository_id=repo.id,
        issue_number=issue["number"],
        issue_title=issue.get("title", "")[:1024],
        issue_url=issue.get("html_url", ""),
        state=TaskState.RECEIVED,
    )
    repo_name = repo.full_name
    await session.flush()  # keep earlier pending work (e.g. installation_id) out of the savepoint
    try:
        async with session.begin_nested():
            session.add(task)
            await session.flush()
    except IntegrityError:
        log.info("intake.task_create_race_lost", repo=repo_name, issue=issue["number"])
        return None
    record_event(session, task, event_kind, event_data)
    # Creation is the one transition with no from_state, so it is recorded directly.
    session.add(TaskTransition(task_id=task.id, from_state=None, to_state=TaskState.RECEIVED, reason=reason))
    await transition(session, task, TaskState.VALIDATING_CONTEXT, "begin context evaluation")
    return task


def _sender(payload: dict[str, Any]) -> str | None:
    return (payload.get("sender") or {}).get("login")


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _github_time(payload: dict[str, Any]) -> str | None:
    """GitHub's own time of a trigger (review 22 L1): the latest of ``issue.updated_at`` and, for a
    comment, ``comment.created_at``. GitHub's clock, so it compares with an edit's ``updated_at``
    without Odin's clock skew."""
    times = [t for t in (_parse_time((payload.get("issue") or {}).get("updated_at")),
                         _parse_time((payload.get("comment") or {}).get("created_at"))) if t is not None]  # fmt: skip
    return max(times).isoformat() if times else None


async def _edit_predates_trigger(session: AsyncSession, task: Task, payload: dict[str, Any]) -> bool:
    """Review 22 L1: GitHub does not deliver webhooks in order. An ``issues.edited`` whose
    ``issue.updated_at`` is not later than the task's latest trigger (label, ``/odin``) was made
    before it; its text is already in what the trigger's validation reads from GitHub, and it must
    not turn that label-started validation into an edit-started one (decision 23)."""
    edited_at = _parse_time((payload.get("issue") or {}).get("updated_at"))
    if edited_at is None:
        return False
    stmt = (
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task.id, TaskEvent.kind.in_(TRIGGER_KINDS))
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    latest = (await session.execute(stmt)).scalar_one_or_none()
    trigger_at = _parse_time(latest.get("github_at")) if isinstance(latest, dict) else None
    return trigger_at is not None and edited_at <= trigger_at


async def _active_task_for(session: AsyncSession, payload: dict[str, Any], repo_arg: RepoArg) -> Task | None:
    repo = await _resolve(session, payload, repo_arg)
    if repo is None:
        return None
    return await find_active_task(session, repo.id, payload["issue"]["number"])


async def handle_issue_comment_created(
    session: AsyncSession, payload: dict[str, Any], settings: Settings, *, repo: RepoArg = UNRESOLVED
) -> Task | None:
    """A trusted reply resumes *evaluation*, never execution (spec §17.3, ADR-0007).

    With no active task, an insider's ``/odin`` starts or unblocks one (ADR-0010). With an active task,
    a comment containing ``/odin`` is just another reply; it never creates a second task.

    Closing the issue or removing the label does not stop a task: once started, Odin finishes.
    """
    if payload["issue"].get("pull_request") or _is_own_comment(payload, settings):
        return None
    resolved = await _resolve(session, payload, repo)
    if resolved is None:
        return None
    issue = payload["issue"]
    comment = payload.get("comment") or {}
    trusted = is_trusted_commenter(
        login=(comment.get("user") or {}).get("login", ""),
        author_association=comment.get("author_association"),
        issue_author=((issue.get("user") or {}).get("login", "")),
        trusted_associations=settings.trusted_author_associations,
    )

    task = await find_active_task(session, resolved.id, issue["number"])
    if task is None:
        # No active task: only an insider's /odin on an open issue starts (or unblocks) one (ADR-0010).
        # The cheap checks run first so outsiders never reach the full command parser.
        if issue.get("pull_request") or issue.get("state") != "open":
            return None
        body = comment.get("body") or ""
        if not can_start_task(
            author_association=comment.get("author_association"),
            trusted_associations=settings.trusted_author_associations,
        ):
            # Untrusted commenters never reach the full parser: a linear substring check decides
            # whether to log (at most one info line per delivery, only if "/odin" appears).
            if ODIN_COMMAND in body:
                log.info("intake.command_ignored_untrusted", repo=resolved.full_name, sender=_sender(payload))
            return None
        if not has_odin_command(body):
            return None
        created = await _start_or_resume(
            session,
            resolved,
            issue,
            trigger="command",
            event_kind="intake.command",
            event_data={
                "sender": _sender(payload),
                "comment_id": comment.get("id"),
                "github_at": _github_time(payload),
            },
            create_reason="/odin command",
            unblock_reason="/odin command: unblocked",
        )
        if created is not None:
            return created
        # Lost a race with a concurrent trigger: treat this comment as a reply on the winner.
        task = await find_active_task(session, resolved.id, issue["number"])
        if task is None:
            return None

    if not trusted:
        record_event(session, task, "intake.comment_ignored_untrusted", {"sender": _sender(payload)})
        return task

    record_event(session, task, "intake.comment", {"sender": _sender(payload), "comment_id": comment.get("id")})
    if task.state is TaskState.WAITING_FOR_CONTEXT:
        await transition(session, task, TaskState.VALIDATING_CONTEXT, "new reply on issue")
    elif task.state is TaskState.VALIDATING_CONTEXT:
        task.context_revision += 1  # invalidate any in-flight evaluation of older context
        reset_retry_budget(task)  # new context: process it now, not after a backoff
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
    if await _edit_predates_trigger(session, task, payload):
        log.info("intake.edit_predates_trigger", task_id=task.id)
        record_event(session, task, "intake.edit_ignored", {"sender": _sender(payload), "reason": "predates_trigger"})
        return task

    changed = sorted((payload.get("changes") or {}).keys())
    record_event(session, task, "intake.edited", {"sender": _sender(payload), "changed": changed})
    task.context_revision += 1
    reset_retry_budget(task)  # new context: process it now (a transition below would also reset)

    if task.state is TaskState.WAITING_FOR_CONTEXT:
        await transition(session, task, TaskState.VALIDATING_CONTEXT, "issue description edited")
    elif task.state in EXECUTION_STATES:
        record_event(session, task, "requirements.changed", {"interrupted_state": task.state.value})
        await transition(
            session, task, TaskState.VALIDATING_CONTEXT, f"issue edited during {task.state.value}; re-validating"
        )
    return task
