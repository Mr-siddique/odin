"""GitHub webhook intake (spec §3, §4 "When someone replies", §12).

Handlers only record facts and move tasks into a state the worker picks up. They never run
agents inline: webhooks must return fast and be safe to redeliver.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

import structlog
from sqlalchemy import Table, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from odin.config import Settings, get_settings
from odin.db.models import Repository, Task, TaskEvent, TaskTransition
from odin.domain.commands import ODIN_COMMAND, has_odin_command
from odin.domain.repos import github_id, is_plain_full_name, is_valid_branch_name, owner_allowed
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


@dataclass(frozen=True)
class RepoLookup:
    """Which Repository row a payload refers to (ADR-0022 "Renames" and "Lookup").

    ``row`` is that row, enabled or not. ``known`` is True whenever a row exists for this
    repository or the payload is ambiguous (``row`` None then): auto-registration never inserts
    when ``known``.
    """

    row: Repository | None
    known: bool

    @property
    def enabled(self) -> Repository | None:
        return self.row if self.row is not None and self.row.enabled else None


async def _rows_named(session: AsyncSession, full_name: str) -> list[Repository]:
    """Rows whose ``full_name`` equals ``full_name`` ignoring case (GitHub names are case-insensitive);
    an exact match first."""
    stmt = select(Repository).where(func.lower(Repository.full_name) == full_name.lower()).order_by(Repository.id)
    rows = list((await session.execute(stmt)).scalars())
    return sorted(rows, key=lambda r: r.full_name != full_name)


async def lookup_repo(session: AsyncSession, payload: dict[str, Any]) -> RepoLookup:
    """Find the row for the payload's repository, following renames and backfilling its GitHub id.

    1. ``repository.id`` matches a row: that row. If its name differs, GitHub renamed or
       transferred the repository: the row takes the new name (``intake.repo_renamed``) unless
       another row already holds it (``intake.repo_rename_conflict``: ambiguous, ignored).
    2. Else the name matches a row, ignoring case. A row that records a *different* GitHub id is
       another repository that once had this name (``intake.repo_id_mismatch``: ignored). A row
       without an id gets the payload's (backfill).
    3. Else no row (``known`` False).

    Enabled and disabled rows are treated alike: a disabled row stays disabled. Writes (rename,
    backfill) are left to the caller's transaction.
    """
    repository = payload.get("repository") or {}
    full_name = repository.get("full_name")
    if not isinstance(full_name, str) or not full_name:
        return RepoLookup(None, known=False)
    repo_id = github_id(repository.get("id"))

    if repo_id is not None:
        by_id = (
            await session.execute(select(Repository).where(Repository.github_repo_id == repo_id))
        ).scalar_one_or_none()
        if by_id is not None:
            if by_id.full_name == full_name:
                return RepoLookup(by_id, known=True)
            others = [r for r in await _rows_named(session, full_name) if r.id != by_id.id]
            if others or not is_plain_full_name(full_name):
                log.info(
                    "intake.repo_rename_conflict",
                    repo_id=by_id.id,
                    old=by_id.full_name,
                    new=full_name,
                    holder_id=others[0].id if others else None,
                )
                return RepoLookup(None, known=True)
            log.info("intake.repo_renamed", repo_id=by_id.id, old=by_id.full_name, new=full_name)
            by_id.full_name = full_name
            return RepoLookup(by_id, known=True)

    rows = await _rows_named(session, full_name)
    if not rows:
        return RepoLookup(None, known=False)
    row = rows[0]
    if repo_id is not None:
        if row.github_repo_id is not None and row.github_repo_id != repo_id:
            log.info(
                "intake.repo_id_mismatch", repo=full_name, repo_id=row.id, stored=row.github_repo_id, payload=repo_id
            )
            return RepoLookup(None, known=True)
        if row.github_repo_id is None:
            # Step 1 found no row with this id, so the unique index can't collide.
            log.info("intake.repo_id_backfilled", repo=row.full_name, repo_id=row.id, github_repo_id=repo_id)
            row.github_repo_id = repo_id
    return RepoLookup(row, known=True)


async def _configured_repo(
    session: AsyncSession, payload: dict[str, Any], *, log_level: str = "info"
) -> Repository | None:
    """The enabled Repository the payload refers to (``lookup_repo``), or None."""
    repo = (await lookup_repo(session, payload)).enabled
    if repo is None:
        full_name = (payload.get("repository") or {}).get("full_name")
        if log_level == "debug":
            log.debug("intake.repo_not_configured", repo=full_name)
        else:
            log.info("intake.repo_not_configured", repo=full_name)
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
    the ID current. The lookup also follows renames and backfills ``github_repo_id`` (ADR-0022),
    for disabled rows too. Besides ``services.github_access`` (lookup when missing or stale), this
    is the only writer of ``Repository.installation_id``. Returns the configured repo (or None) for
    the route to hand to the event handler. ``handled=False`` logs an unconfigured repo at debug level.
    """
    repo = await _configured_repo(session, payload, log_level="info" if handled else "debug")
    if repo is not None:
        _remember_installation(repo, payload)
    return repo


def _remember_installation(repo: Repository, payload: dict[str, Any]) -> None:
    """Keep the GitHub App installation that covers this repo current. Never clears it."""
    installation_id = github_id((payload.get("installation") or {}).get("id"))
    if installation_id is None:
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

    From a repository with no row, ODIN_DEFAULT_TRIGGER_LABEL may register it first (decision 32,
    ADR-0022). ``settings`` defaults to ``get_settings()`` for callers that do not pass it.
    """
    settings = settings or get_settings()
    resolved = await _resolve(session, payload, repo)
    # No enabled row: maybe a first trigger from a repository the App is installed on (decision 32).
    candidate: _NewRepository | None = None
    if resolved is not None:
        full_name, trigger_label = resolved.full_name, resolved.trigger_label
    else:
        candidate = _auto_registration(payload, settings)
        if candidate is None:
            return None
        full_name, trigger_label = candidate.full_name, settings.default_trigger_label
    if (payload.get("label") or {}).get("name") != trigger_label:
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
        log.info("intake.label_ignored_untrusted_template", repo=full_name, sender=sender)
        return None

    auto_registered = False
    if resolved is None:
        # Registered only now, when the label would start a task (ADR-0022): a delivery the checks
        # above ignore leaves no row behind.
        assert candidate is not None  # set above whenever ``resolved`` is None
        resolved, auto_registered = await _register_repository(
            session, payload, candidate, settings, trigger_label=trigger_label
        )
        if resolved is None:
            return None
    repo = resolved

    existing = await find_active_task(session, repo.id, issue["number"])
    if existing is not None:
        log.info("intake.task_exists", task_id=existing.id)
        return existing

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
    elif auto_registered:
        _record_auto_registration(session, task, repo, trigger="label")
    return task


def _record_auto_registration(session: AsyncSession, task: Task, repo: Repository, *, trigger: str) -> None:
    record_event(
        session,
        task,
        "intake.repo_auto_registered",
        {
            "repo": repo.full_name,
            "installation_id": repo.installation_id,
            "github_repo_id": repo.github_repo_id,
            "trigger_label": repo.trigger_label,
            "trigger": trigger,
        },
    )


@dataclass(frozen=True)
class _NewRepository:
    """A repository a first trigger may register (decision 32): what the payload says about it."""

    full_name: str
    installation_id: int
    github_repo_id: int | None
    default_branch: str | None  # None = the model default


def _auto_registration(payload: dict[str, Any], settings: Settings) -> _NewRepository | None:
    """The repository a first trigger (label or ``/odin``) may register, or None (ADR-0022).

    Only with ODIN_AUTO_REGISTER_REPOS on, a valid ``installation.id`` (a signed delivery that
    names an installation comes from a repository the App is installed on), a plain ``owner/repo``
    and an owner allowed by ODIN_AUTO_REGISTER_OWNERS. The trigger itself (label name, insider
    ``/odin``) is the handler's to check. Whether a row exists is ``_register_repository``'s.
    """
    if not settings.auto_register_repos:
        return None
    installation_id = github_id((payload.get("installation") or {}).get("id"))
    repository = payload.get("repository") or {}
    full_name = repository.get("full_name")
    if installation_id is None or not is_plain_full_name(full_name):
        return None
    if not owner_allowed(full_name, settings.auto_register_owners):
        log.info("intake.repo_owner_not_allowed", repo=full_name)
        return None
    branch = repository.get("default_branch")
    return _NewRepository(
        full_name=full_name,
        installation_id=installation_id,
        github_repo_id=github_id(repository.get("id")),
        default_branch=branch if is_valid_branch_name(branch) else None,
    )


async def _register_repository(
    session: AsyncSession,
    payload: dict[str, Any],
    new: _NewRepository,
    settings: Settings,
    *,
    trigger_label: str | None,
) -> tuple[Repository | None, bool]:
    """Insert ``new`` unless the repository already has a row, then return the row to use.

    Returns ``(repo, inserted)``. First ``lookup_repo``: any row for this repository (same GitHub
    id, or the same name ignoring case), enabled or not, or an ambiguous payload means no insert;
    the delivery then uses that row only if it is enabled (and, for a label, has that trigger
    label). Otherwise ``INSERT ... ON CONFLICT DO NOTHING``: a concurrent first delivery that
    inserted first (``full_name`` or ``github_repo_id`` unique; on Postgres this insert waits for
    it) makes it a no-op and both continue with the single row. Defaults match ``POST
    /api/repositories``: no budget override, no checks override, ODIN_DEFAULT_MAX_FIX_ITERATIONS.
    """
    found = await lookup_repo(session, payload)
    inserted: int | None = None
    if not found.known:
        values: dict[str, Any] = {
            "full_name": new.full_name,
            "github_repo_id": new.github_repo_id,
            "installation_id": new.installation_id,
            "enabled": True,
            "trigger_label": settings.default_trigger_label,
            "max_fix_iterations": settings.default_max_fix_iterations,
            "budget_usd": None,
            "checks": {},
        }
        if new.default_branch is not None:
            values["default_branch"] = new.default_branch  # else the column default
        table = cast(Table, Repository.__table__)
        # Odin runs on Postgres (SQLite in tests); both dialects support ON CONFLICT ... RETURNING.
        insert = postgresql_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        stmt = insert(table).values(**values).on_conflict_do_nothing()
        inserted = (await session.execute(stmt.returning(table.c.id))).scalar_one_or_none()
        if inserted is None:  # lost the race: use the winner's row
            found = await lookup_repo(session, payload)

    if inserted is not None:
        repo = await session.get(Repository, inserted)
        assert repo is not None
        log.info(
            "intake.repo_auto_registered",
            repo=new.full_name,
            installation_id=new.installation_id,
            github_repo_id=new.github_repo_id,
            repository_id=repo.id,
        )
        return repo, True
    if found.row is None:
        log.info("intake.repo_not_configured", repo=new.full_name, reason="ambiguous")
        return None, False
    if not found.row.enabled:
        log.info("intake.repo_not_configured", repo=new.full_name, reason="disabled")
        return None, False
    if trigger_label is not None and found.row.trigger_label != trigger_label:
        # Registered meanwhile (e.g. through the API) with another label: this label is not its trigger.
        log.info("intake.repo_not_configured", repo=new.full_name, reason="label_mismatch")
        return None, False
    _remember_installation(found.row, payload)
    return found.row, False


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
    # No enabled row: an insider's /odin may register the repository first (decision 32, ADR-0022).
    candidate = _auto_registration(payload, settings) if resolved is None else None
    if resolved is None and candidate is None:
        return None
    full_name = resolved.full_name if resolved is not None else payload["repository"]["full_name"]
    issue = payload["issue"]
    comment = payload.get("comment") or {}
    trusted = is_trusted_commenter(
        login=(comment.get("user") or {}).get("login", ""),
        author_association=comment.get("author_association"),
        issue_author=((issue.get("user") or {}).get("login", "")),
        trusted_associations=settings.trusted_author_associations,
    )

    task = await find_active_task(session, resolved.id, issue["number"]) if resolved is not None else None
    auto_registered = False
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
                log.info("intake.command_ignored_untrusted", repo=full_name, sender=_sender(payload))
            return None
        if not has_odin_command(body):
            return None
        if resolved is None:
            # Registered only now, when the command would start a task (ADR-0022).
            assert candidate is not None  # set above whenever ``resolved`` is None
            resolved, auto_registered = await _register_repository(
                session, payload, candidate, settings, trigger_label=None
            )
            if resolved is None:
                return None
            # The row may have existed after all (a concurrent first delivery): then /odin on an
            # active task is a reply, as below.
            task = await find_active_task(session, resolved.id, issue["number"])
    if task is None:
        assert resolved is not None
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
            if auto_registered:
                _record_auto_registration(session, created, resolved, trigger="command")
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
