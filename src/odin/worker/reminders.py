"""The reminder job: post due clarification reminders, at most once each (ADR-0008, ADR-0012).

Per due task, in separate short transactions (none is open during the GitHub POST):

1. claim: advance the series with a guarded, version-neutral UPDATE and commit. Only one of
   several workers wins a given reminder;
2. resolve the repository's GitHub client (``client_for``) and commit;
3. re-check that the task is still waiting at this claim (a reply may have arrived) and render
   the body;
4. look for the reminder on the issue (decision 28: Odin's own comment with this reminder's marker,
   ``github.writes``); if it is there, it counts as posted; else POST the comment;
5. record the ``Clarification`` and event.

A failure in 2-3, or in 4 when it provably happened before GitHub could create the comment
(``sent_nothing``: connection never established, token/App errors, an HTTP 4xx), is classified
with ``classify_failure``: transient → the reminder is handed back and due again after an
exponential backoff, and after ``worker_max_attempts`` consecutive failures the series stops;
permanent (404, 403 non-rate-limit, 422, bad repo name) → the series stops; App-wide (401 at token
exchange, configuration) → handed back after ``worker_app_pause_seconds`` and the tick returns
``pause_seconds`` so the process loop stops claiming. Any other POST failure (read timeout, 5xx,
unreadable response, cancellation) may mean the comment exists: Odin lists the comments again; found
= posted, else (or if that listing fails) the reminder counts as sent ("outcome unknown").
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from odin.db.models import Repository, TaskEvent
from odin.domain.backoff import retry_delay_seconds
from odin.failures import classify_failure, describe_error
from odin.github.client import GitHubGateway, IssueComment
from odin.github.writes import OwnComment, find_marked_comment, post_marker, sent_nothing, with_marker
from odin.orchestrator.comments import comment_scope, own_comment
from odin.orchestrator.reminders import (
    ReminderClaim,
    claim_reminder,
    due_reminder_ids,
    record_reminder_outcome_unknown,
    record_reminder_posted,
    release_reminder,
    reminder_still_wanted,
    render_reminder_for,
    stop_reminders,
)
from odin.worker.leases import as_utc
from odin.worker.steps import WorkerConfigError, WorkerDeps

log = structlog.get_logger()

# Reminders handled per tick; the rest are picked up on the next one.
REMINDER_BATCH = 50


@dataclass(frozen=True)
class ReminderTickResult:
    sent: int = 0
    # Set when an App-wide failure means the process loop should stop claiming for this long.
    pause_seconds: float | None = None


class _NotWanted(Exception):
    """The task left WAITING_FOR_CONTEXT (or the series restarted) after the claim."""


__all__ = ["ReminderTickResult", "run_reminders"]


async def run_reminders(
    sessionmaker: async_sessionmaker[AsyncSession],
    deps: WorkerDeps,
    now: datetime,
    *,
    stopping: Callable[[], bool] = lambda: False,
) -> ReminderTickResult:
    """Send every reminder due at ``now`` (up to ``REMINDER_BATCH``). Stops between reminders once
    ``stopping()`` is true. Raises only on DB errors in the candidate query or claim; the process
    loop logs those and carries on."""
    now = as_utc(now)
    delays = deps.settings.clarification_reminder_delays_hours
    async with sessionmaker() as session:
        ids = await due_reminder_ids(session, now, delays, limit=REMINDER_BATCH)
        await session.commit()
    sent = 0
    for task_id in ids:
        if stopping():
            break
        async with sessionmaker() as session:
            claim = await claim_reminder(session, task_id, now, delays)
            await session.commit()
        if claim is None:
            continue  # another worker took it, or a reply moved the task on
        posted, pause = await _deliver(sessionmaker, deps, claim, now)
        sent += posted
        if pause is not None:
            return ReminderTickResult(sent, pause)
    return ReminderTickResult(sent)


async def _deliver(
    sessionmaker: async_sessionmaker[AsyncSession], deps: WorkerDeps, claim: ReminderClaim, now: datetime
) -> tuple[int, float | None]:
    """Post one claimed reminder. Returns (posted count, pause seconds or None)."""
    own = own_comment(deps.settings)
    try:
        github = await _resolve(sessionmaker, deps, claim)
        async with sessionmaker() as session:
            task = await reminder_still_wanted(session, claim)
            if task is None:
                raise _NotWanted
            body = await render_reminder_for(session, task, claim)
            scope = await comment_scope(session, task.id, deps.settings.comment_lookup_margin_seconds)
            marker = post_marker(task.id, scope.scope, f"reminder-{claim.n}")
            body = with_marker(body, marker)
            full_name, issue_number = task.repository.full_name, task.issue_number
            await session.commit()
        existing = await find_marked_comment(github, full_name, issue_number, marker, own=own, since=scope.since)
    except _NotWanted:
        log.info("worker.reminder_not_wanted", task_id=claim.task_id, n=claim.n)
        return 0, None
    except asyncio.CancelledError:
        # Shutdown before the POST: nothing was sent, so hand the reminder back (due at once).
        await asyncio.shield(_hand_back(sessionmaker, claim, now))
        raise
    except Exception as exc:
        return 0, await _failed(sessionmaker, deps, claim, exc, now)

    if existing is not None:
        # An earlier attempt posted it (its outcome was unknown, or its audit row was lost).
        log.info("worker.reminder_exists", task_id=claim.task_id, n=claim.n, comment_id=existing.id)
        comment_id = existing.id
    else:
        try:
            comment_id = await github.create_issue_comment(full_name, issue_number, body)
        except Exception as exc:
            if sent_nothing(exc):
                return 0, await _failed(sessionmaker, deps, claim, exc, now)
            found = await _look_again(github, full_name, issue_number, marker, own, scope.since, claim)
            if found is None:
                await _outcome_unknown(sessionmaker, claim, exc, now)
                return 0, None
            comment_id = found.id
    # A CancelledError during the POST propagates with the claim consumed: it may have been sent.

    log.info("worker.reminder_posted", task_id=claim.task_id, n=claim.n, comment_id=comment_id)
    try:
        async with sessionmaker() as session:
            await record_reminder_posted(session, claim, comment_id, body, now)
            await session.commit()
    except Exception:
        # The comment is up and the series already advanced, so nothing is re-sent; only the
        # audit row is missing.
        log.exception("worker.reminder_record_failed", task_id=claim.task_id, comment_id=comment_id)
    return 1, None


async def _look_again(
    github: GitHubGateway, full_name: str, issue_number: int, marker: str, own: OwnComment, since: datetime | None,
    claim: ReminderClaim,
) -> IssueComment | None:  # fmt: skip
    """After an ambiguous POST failure: did GitHub create the comment? None if not found or unknown."""
    try:
        return await find_marked_comment(github, full_name, issue_number, marker, own=own, since=since)
    except Exception:
        log.warning("worker.reminder_lookup_failed", task_id=claim.task_id, n=claim.n, exc_info=True)
        return None


async def _resolve(
    sessionmaker: async_sessionmaker[AsyncSession], deps: WorkerDeps, claim: ReminderClaim
) -> GitHubGateway:
    if deps.github is None:
        raise WorkerConfigError("reminders need GitHub but no resolver is configured")
    async with sessionmaker() as session:
        repo = await session.get(Repository, claim.repository_id)
        if repo is None:
            raise _NotWanted
        github = await deps.github(session, repo)
        await session.commit()  # client_for may have stored a looked-up installation id
    return github


async def _hand_back(sessionmaker: async_sessionmaker[AsyncSession], claim: ReminderClaim, now: datetime) -> None:
    try:
        async with sessionmaker() as session:
            await release_reminder(session, claim, now, attempts=claim.attempts)
            await session.commit()
    except Exception:
        log.exception("worker.reminder_hand_back_failed", task_id=claim.task_id)


async def _outcome_unknown(
    sessionmaker: async_sessionmaker[AsyncSession], claim: ReminderClaim, exc: Exception, now: datetime
) -> None:
    error = describe_error(exc)
    log.warning("reminder.outcome_unknown", task_id=claim.task_id, n=claim.n, error=error, exc_info=exc)
    try:
        async with sessionmaker() as session:
            await record_reminder_outcome_unknown(session, claim, error, now)
            await session.commit()
    except Exception:
        # The claim stays advanced either way: never re-sent.
        log.exception("worker.reminder_record_failed", task_id=claim.task_id)


async def _failed(
    sessionmaker: async_sessionmaker[AsyncSession],
    deps: WorkerDeps,
    claim: ReminderClaim,
    exc: Exception,
    now: datetime,
) -> float | None:
    """A failure that provably sent nothing. Returns the pause for an App-wide failure."""
    settings = deps.settings
    failure = classify_failure(exc, phase="github", now=now.timestamp())
    if failure.unexpected:
        log.error("worker.reminder_exception", task_id=claim.task_id, exc_info=exc)
    attempts = claim.attempts + 1
    log_ctx = {"task_id": claim.task_id, "n": claim.n, "error": failure.error}
    try:
        async with sessionmaker() as session:
            if failure.kind == "app":
                # Worker-wide, not this reminder's fault: hand back without counting an attempt.
                pause = settings.worker_app_pause_seconds
                log.critical("worker.app_auth_failed", pause_seconds=pause, **log_ctx)
                await release_reminder(session, claim, now + timedelta(seconds=pause), attempts=claim.attempts)
                await session.commit()
                return pause
            if failure.kind == "permanent" or attempts >= settings.worker_max_attempts:
                reason = "permanent" if failure.kind == "permanent" else "retries_exhausted"
                if await stop_reminders(session, claim, failure.error):
                    session.add(
                        TaskEvent(
                            task_id=claim.task_id,
                            kind="context.reminder_stopped",
                            payload={"n": claim.n, "error": failure.error, "reason": reason, "attempts": attempts},
                        )
                    )
                    log.warning("worker.reminder_stopped", reason=reason, attempts=attempts, **log_ctx)
            else:
                if failure.unexpected:
                    # Probably deterministic: retry rarely rather than every tick.
                    delay = settings.worker_backoff_cap_seconds
                else:
                    # Exponential, at least GitHub's retry_after, never above the cap.
                    delay = retry_delay_seconds(
                        attempts,
                        base=settings.worker_backoff_base_seconds,
                        cap=settings.worker_backoff_cap_seconds,
                        retry_after=failure.retry_after,
                    )
                if await release_reminder(
                    session, claim, now + timedelta(seconds=delay), attempts=attempts, error=failure.error
                ):
                    # No TaskEvent per retry (an outage would write one per tick); attempts and
                    # last_error are on the task row.
                    log.warning("worker.reminder_retry", attempts=attempts, delay_seconds=delay, **log_ctx)
            await session.commit()
    except Exception:
        # The claim stays advanced: this reminder is skipped, never doubled.
        log.exception("worker.reminder_bookkeeping_failed", task_id=claim.task_id)
    return None
