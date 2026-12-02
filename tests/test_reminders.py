"""Clarification reminders: 1d -> 2d -> 4d, max 3, then wait forever (ADR-0008)."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings
from odin.db.models import Repository, Task
from odin.domain.states import TaskState
from odin.orchestrator.context import run_context_validation
from odin.orchestrator.reminders import due_reminder_tasks, send_reminder_if_due
from tests.conftest import FakeGitHub, comment_payload, issue_payload, send_webhook
from tests.test_intake_and_context import INSUFFICIENT, ScriptedValidator

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def _task(session: AsyncSession) -> Task:
    session.expire_all()
    return (await session.execute(select(Task))).scalar_one()


async def _tick(session: AsyncSession, gh: FakeGitHub, settings: Settings, hours: float) -> bool:
    now = T0 + timedelta(hours=hours)
    due = await due_reminder_tasks(session, now)
    sent = False
    for task in due:
        sent = await send_reminder_if_due(session, task, gh, settings, now) or sent
    await session.commit()
    return sent


async def test_exponential_reminders_then_silent_wait(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub()
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    task = await _task(session)
    await run_context_validation(session, task, gh, ScriptedValidator(INSUFFICIENT), settings, now=T0)
    await session.commit()
    assert len(gh.posted) == 1

    # Reminder 1 at +1d, reminder 2 two days later (+3d), reminder 3 four days after that (+7d).
    schedule = [(23, False), (24, True), (71, False), (72, True), (167, False), (168, True)]
    for hours, expect in schedule:
        assert await _tick(session, gh, settings, hours) is expect, f"at +{hours}h"

    assert ["1/3" in p for p in gh.posted[1:]] == [True, False, False]
    assert "3/3" in gh.posted[3]
    assert "issuecomment-1001" in gh.posted[1]  # links to the open questions

    # After the 3rd reminder: no more nudges, no timeout, still waiting for a reply.
    assert await _tick(session, gh, settings, 24 * 365) is False
    task = await _task(session)
    assert task.state is TaskState.WAITING_FOR_CONTEXT
    assert task.next_reminder_at is None and task.reminders_sent == 3
    assert len(gh.posted) == 4

    # A reply webhook still resumes evaluation, even months later.
    await send_webhook(client, "issue_comment", comment_payload("here you go"), "late")
    assert (await _task(session)).state is TaskState.VALIDATING_CONTEXT


async def test_reply_restarts_reminder_series(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub()
    validator = ScriptedValidator(INSUFFICIENT, INSUFFICIENT)
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    task = await _task(session)
    await run_context_validation(session, task, gh, validator, settings, now=T0)
    await session.commit()
    assert await _tick(session, gh, settings, 24)  # reminder 1

    await send_webhook(client, "issue_comment", comment_payload("hmm"), "r1")
    task = await _task(session)
    assert task.next_reminder_at is None  # cleared on leaving WAITING

    later = T0 + timedelta(hours=30)
    await run_context_validation(session, task, gh, validator, settings, now=later)
    await session.commit()
    task = await _task(session)
    assert task.reminders_sent == 0
    assert task.next_reminder_at is not None
    assert task.next_reminder_at.replace(tzinfo=UTC) == later + timedelta(hours=24)
