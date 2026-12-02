"""The ``/odin`` comment trigger (ADR-0010): the pure parser and webhook behaviour.

Written test-first from the chunk-2 spec, independently of the implementation.
"""

import importlib
import logging
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from typing import Any

import pytest
import structlog
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from odin.agents.protocols import ContextVerdict
from odin.config import Settings
from odin.db.models import Repository, Task, TaskEvent, TaskTransition, WebhookDelivery
from odin.domain.states import TaskState
from odin.github.client import IssueSnapshot
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import run_context_validation
from odin.services.tasks import transition
from tests.conftest import (
    API_TOKEN,
    ISSUE_AUTHOR,
    WEBHOOK_SECRET,
    FakeGitHub,
    comment_payload,
    issue_payload,
    send_webhook,
)

APP_ID = 6026421


@contextmanager
def capture_all_logs() -> Iterator[list[MutableMapping[str, Any]]]:
    """``capture_logs`` at every level: the app's INFO filter would otherwise drop debug events
    before they are captured, and the level of an audit log line is not what these tests check."""
    saved = structlog.get_config()
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG))
    try:
        with capture_logs() as logs:
            yield logs
    finally:
        structlog.configure(**saved)


@pytest.fixture
def settings() -> Settings:
    """Overrides conftest's fixture: explicit values, never the developer's ``.env``."""
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url="sqlite+aiosqlite://",
        github_webhook_secret=SecretStr(WEBHOOK_SECRET),
        api_token=SecretStr(API_TOKEN),
        github_bot_login="odin-bot",
        github_app_id=str(APP_ID),
    )


def has_odin_command(body: str | None) -> bool:
    """Imported lazily so each test reports on its own while the module is being written."""
    return bool(importlib.import_module("odin.domain.commands").has_odin_command(body))


# --- A. parser ----------------------------------------------------------------------------------

FENCE = "```"


@pytest.mark.parametrize(
    "body",
    [
        "/odin",
        "/odin fix the cart",
        "  /odin",
        "/odin\tnow",
        "/odin\n",
        "/odin   ",
        "Some context.\n\n/odin please",
        "line one\r\nline two\r\n/odin\r\n",  # CRLF bodies from the GitHub web UI
        "> quoted\n\n/odin",  # a blank line ends the quote
        "   /odin",  # 3-space indent is not yet indented code
        "<!-- note -->\n/odin",  # closed HTML comment
        f"{FENCE}\ncode\n{FENCE}\n/odin",
        "~~~~\n~~~\n~~~~\n/odin",  # shorter inner tilde line does not close; ~~~~ does
        f"{FENCE}\nstuff\n{FENCE}\n/odin",  # command after a closed fence counts again
        "~~~\nstuff\n~~~\n/odin",
        f"{FENCE}python\nx = 1\n{FENCE}\n/odin go",  # fence with an info string
        f"{FENCE}\n{FENCE}\n{FENCE}\n{FENCE}\n/odin",  # two closed fences
        "/odin /odin",
        f"> {FENCE}\n\n/odin",  # a quoted fence line does not open a fence outside the quote
    ],
)
def test_has_odin_command_matches(body: str) -> None:
    assert has_odin_command(body) is True


@pytest.mark.parametrize(
    "body",
    [
        None,
        "",
        "   ",
        "\n\n",
        "/odinx",
        "/odin-bot",
        "/odin:",
        "/Odin",
        "/ODIN",
        "please /odin",
        "x/odin",
        "@odin",
        "odin",
        "/ odin",
        "//odin",
        "\\/odin",
        "`/odin`",
        "> /odin",
        ">/odin",
        "  > /odin",
        "> > /odin",
        f"{FENCE}\n/odin\n{FENCE}",
        f"  {FENCE}\n/odin\n  {FENCE}",
        "~~~\n/odin\n~~~",
        f"{FENCE}\n/odin",  # unclosed fence: everything after it is code
        f"{FENCE}bash\n/odin fix\n{FENCE}",
        f"{FENCE}\nx\n{FENCE}\n{FENCE}\n/odin\n{FENCE}",  # second fence pair hides it
        "Use the /odin command to start.",
        # indented code blocks (4+ columns)
        "Example:\n\n    /odin fix it",
        "\t/odin",
        "Example:\n\n\t/odin fix it",
        # HTML comments
        "<!--\n/odin\n-->",
        "<!-- /odin -->",
        "text <!-- x\n/odin\n-->",
        "<!--\n/odin",  # unclosed comment hides the rest
        # fence closing rules (CommonMark): same character, at least as long, no info string
        f"{FENCE}\n~~~\n/odin\n{FENCE}",
        f"````\n{FENCE}\n/odin\n````",
        f"{FENCE}python\n/odin\n{FENCE}python",
        f"{FENCE}\n{FENCE}python\n/odin\n{FENCE}",  # a fence line with an info string never closes
        # lazy continuation: a non-blank line right after a quote line is still in the quote
        "> quoted\n/odin",
        f"> {FENCE}\n/odin",
    ],
)
def test_has_odin_command_rejects(body: str | None) -> None:
    assert has_odin_command(body) is False


def test_has_odin_command_finds_command_on_third_line() -> None:
    assert has_odin_command("Thanks for the report.\nI can confirm it.\n/odin fix the cart count") is True


def test_has_odin_command_is_pure_and_repeatable() -> None:
    body = f"{FENCE}\n/odin\n"  # unclosed fence must not leak state into the next call
    assert has_odin_command(body) is False
    assert has_odin_command("/odin") is True


# --- B. webhook behaviour -----------------------------------------------------------------------


INSIDER = "carol"  # a collaborator who is not the issue author


def odin_comment(
    body: str = "/odin fix the cart count",
    sender: str = INSIDER,
    association: str = "COLLABORATOR",
    number: int = 7,
    comment_id: int = 4242,
) -> dict[str, Any]:
    payload = comment_payload(body, sender=sender, association=association, number=number, comment_id=comment_id)
    payload["issue"]["html_url"] = f"https://gh/acme/shop/issues/{number}"
    return payload


def insider_label() -> dict[str, Any]:
    """The trigger label applied by a collaborator (not the issue author), so it is never mistaken
    for a label applied by an issue template (QA round 3)."""
    return issue_payload("labeled", sender=INSIDER)


async def _count_tasks(session: AsyncSession) -> int:
    return (await session.execute(select(func.count()).select_from(Task))).scalar_one()


async def _tasks(session: AsyncSession) -> list[Task]:
    session.expire_all()
    return list((await session.execute(select(Task).order_by(Task.id))).scalars())


async def _events(session: AsyncSession, task_id: int | None = None) -> list[TaskEvent]:
    stmt = select(TaskEvent).order_by(TaskEvent.id)
    if task_id is not None:
        stmt = stmt.where(TaskEvent.task_id == task_id)
    return list((await session.execute(stmt)).scalars())


class OneVerdict:
    async def evaluate(self, issue: IssueSnapshot) -> ContextVerdict:
        return ContextVerdict(sufficient=False, issue_type="bug", questions=["Which screen is affected?"])


async def _waiting_task(client: AsyncClient, session: AsyncSession, settings: Settings) -> Task:
    await send_webhook(client, "issues", insider_label(), "lbl-setup")
    (task,) = await _tasks(session)
    await run_context_validation(session, task, FakeGitHub(), OneVerdict(), settings)
    await session.commit()
    assert task.state is TaskState.WAITING_FOR_CONTEXT
    return task


async def test_odin_command_from_collaborator_creates_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    resp = await send_webhook(client, "issue_comment", odin_comment(comment_id=4242), "c1")
    assert resp.status_code == 202
    assert resp.json()["status"] == "accepted"

    (task,) = await _tasks(session)
    assert resp.json()["task_id"] == task.id
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert task.repository_id == repo.id
    assert task.issue_number == 7
    assert task.issue_title == "Fix the cart"

    transitions = list(
        (
            await session.execute(
                select(TaskTransition).where(TaskTransition.task_id == task.id).order_by(TaskTransition.id)
            )
        ).scalars()
    )
    assert [(t.from_state, t.to_state) for t in transitions] == [
        (None, TaskState.RECEIVED),
        (TaskState.RECEIVED, TaskState.VALIDATING_CONTEXT),
    ]
    assert transitions[0].reason == "/odin command"

    commands = [e for e in await _events(session, task.id) if e.kind == "intake.command"]
    assert len(commands) == 1
    assert commands[0].payload["sender"] == INSIDER
    assert commands[0].payload["comment_id"] == 4242


async def test_odin_command_from_issue_author_without_association_is_ignored(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    """Insiders only: being the issue author is not enough to start a task by comment."""
    with capture_all_logs() as logs:
        resp = await send_webhook(client, "issue_comment", odin_comment(sender=ISSUE_AUTHOR, association="NONE"), "c1")
    assert resp.status_code == 202
    assert await _count_tasks(session) == 0
    assert [e["event"] for e in logs].count("intake.command_ignored_untrusted") == 1


async def test_odin_command_from_issue_author_who_is_collaborator_creates_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issue_comment", odin_comment(sender=ISSUE_AUTHOR, association="COLLABORATOR"), "c1")
    (task,) = await _tasks(session)
    assert task.state is TaskState.VALIDATING_CONTEXT


@pytest.mark.parametrize("body", ["It's the product details screen.", "/odin it's the product details screen"])
async def test_issue_author_can_still_answer_on_active_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings, body: str
) -> None:
    """Issue authors keep the right to answer questions on a task someone else started."""
    waiting = await _waiting_task(client, session, settings)
    await send_webhook(client, "issue_comment", odin_comment(body, sender=ISSUE_AUTHOR, association="NONE"), "r1")
    (task,) = await _tasks(session)
    assert task.id == waiting.id
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert "intake.comment" in [e.kind for e in await _events(session, task.id)]


@pytest.mark.parametrize(
    ("association", "expected"),
    [
        ("OWNER", True),
        ("MEMBER", True),
        ("COLLABORATOR", True),
        ("NONE", False),
        ("CONTRIBUTOR", False),
        ("FIRST_TIME_CONTRIBUTOR", False),
        ("FIRST_TIMER", False),
        ("MANNEQUIN", False),
        ("", False),
        (None, False),
    ],
)
def test_can_start_task(association: str | None, expected: bool) -> None:
    from odin.domain.trust import can_start_task

    trusted = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
    assert can_start_task(author_association=association, trusted_associations=trusted) is expected


def test_can_start_task_respects_configured_set() -> None:
    from odin.domain.trust import can_start_task

    assert can_start_task(author_association="MEMBER", trusted_associations=frozenset({"OWNER"})) is False
    assert can_start_task(author_association="OWNER", trusted_associations=frozenset({"OWNER"})) is True


@pytest.mark.parametrize("association", ["COLLABORATOR", "MEMBER", "OWNER"])
async def test_odin_command_from_trusted_non_author_creates_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, association: str
) -> None:
    await send_webhook(client, "issue_comment", odin_comment(sender="bob", association=association), "c1")
    (task,) = await _tasks(session)
    assert task.state is TaskState.VALIDATING_CONTEXT
    (cmd,) = [e for e in await _events(session, task.id) if e.kind == "intake.command"]
    assert cmd.payload["sender"] == "bob"


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER"])
async def test_odin_command_from_untrusted_commenter_is_ignored_and_logged(
    client: AsyncClient, session: AsyncSession, repo: Repository, association: str
) -> None:
    with capture_all_logs() as logs:
        resp = await send_webhook(
            client, "issue_comment", odin_comment(sender="mallory", association=association), "c1"
        )
    assert resp.status_code == 202
    assert await _count_tasks(session) == 0
    ignored = [e for e in logs if e["event"] == "intake.command_ignored_untrusted"]
    assert len(ignored) == 1


async def test_odin_command_with_missing_association_is_untrusted(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    payload = odin_comment(sender="mallory")
    del payload["comment"]["author_association"]
    await send_webhook(client, "issue_comment", payload, "c1")
    assert await _count_tasks(session) == 0


async def test_odin_command_on_closed_issue_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    payload = odin_comment()
    payload["issue"]["state"] = "closed"
    await send_webhook(client, "issue_comment", payload, "c1")
    assert await _count_tasks(session) == 0


async def test_odin_command_on_pull_request_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    payload = odin_comment()
    payload["issue"]["pull_request"] = {"url": "https://api.github.com/repos/acme/shop/pulls/7"}
    await send_webhook(client, "issue_comment", payload, "c1")
    assert await _count_tasks(session) == 0


@pytest.mark.parametrize(
    "body",
    [
        "Any update on this?",
        "please /odin",
        "/odinx",
        "/Odin fix it",
        "@odin fix it",
        "> /odin fix the cart",
        "```\n/odin fix the cart\n```",
        "~~~\n/odin\n~~~",
    ],
)
async def test_comment_without_command_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, body: str
) -> None:
    await send_webhook(client, "issue_comment", odin_comment(body=body), "c1")
    assert await _count_tasks(session) == 0


async def test_odin_own_comment_with_marker_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    body = f"{CLARIFICATION_MARKER}\nReply with:\n/odin fix the cart"
    await send_webhook(client, "issue_comment", odin_comment(body=body, association="OWNER"), "c1")
    assert await _count_tasks(session) == 0


async def test_odin_own_comment_via_app_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    payload = odin_comment(sender="super-coder-odin[bot]", association="OWNER")
    payload["comment"]["performed_via_github_app"] = {"id": APP_ID, "slug": "super-coder-odin"}
    await send_webhook(client, "issue_comment", payload, "c1")
    assert await _count_tasks(session) == 0


async def test_odin_own_comment_by_bot_login_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issue_comment", odin_comment(sender="odin-bot", association="OWNER"), "c1")
    assert await _count_tasks(session) == 0


async def test_odin_command_via_other_app_from_trusted_user_creates_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    payload = odin_comment(sender="bob", association="MEMBER")
    payload["comment"]["performed_via_github_app"] = {"id": 12345, "slug": "some-other-app"}
    await send_webhook(client, "issue_comment", payload, "c1")
    assert await _count_tasks(session) == 1


async def test_odin_command_on_waiting_task_resumes_evaluation_without_new_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    waiting = await _waiting_task(client, session, settings)
    resp = await send_webhook(client, "issue_comment", odin_comment("/odin it's the product page"), "c1")
    assert resp.json()["task_id"] == waiting.id
    (task,) = await _tasks(session)
    assert task.id == waiting.id
    assert task.state is TaskState.VALIDATING_CONTEXT
    reasons = [
        t.reason
        for t in (await session.execute(select(TaskTransition).where(TaskTransition.task_id == task.id))).scalars()
    ]
    assert "/odin command" not in reasons  # it was not re-created


async def test_odin_command_on_validating_task_creates_no_second_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issues", insider_label(), "lbl")
    await send_webhook(client, "issue_comment", odin_comment(), "c1")
    (task,) = await _tasks(session)
    assert task.state is TaskState.VALIDATING_CONTEXT


async def test_odin_command_redelivery_is_duplicate(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    r1 = await send_webhook(client, "issue_comment", odin_comment(), "c1")
    r2 = await send_webhook(client, "issue_comment", odin_comment(), "c1")
    assert r1.json()["status"] == "accepted"
    assert r2.json()["status"] == "duplicate"
    assert await _count_tasks(session) == 1


async def test_two_odin_commands_in_different_deliveries_create_one_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    r1 = await send_webhook(client, "issue_comment", odin_comment(comment_id=1), "c1")
    r2 = await send_webhook(client, "issue_comment", odin_comment("/odin again", comment_id=2), "c2")
    assert r1.json()["task_id"] == r2.json()["task_id"]
    assert await _count_tasks(session) == 1


async def test_label_then_odin_command_creates_one_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issues", insider_label(), "d1")
    await send_webhook(client, "issue_comment", odin_comment(), "c1")
    assert await _count_tasks(session) == 1


async def test_odin_command_then_label_creates_one_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    r1 = await send_webhook(client, "issue_comment", odin_comment(), "c1")
    r2 = await send_webhook(client, "issues", insider_label(), "d1")
    assert r1.json()["task_id"] == r2.json()["task_id"]
    assert await _count_tasks(session) == 1


async def test_odin_command_on_unconfigured_repo_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    payload = odin_comment()
    payload["repository"]["full_name"] = "evil/repo"
    await send_webhook(client, "issue_comment", payload, "c1")
    assert await _count_tasks(session) == 0


async def test_odin_command_on_disabled_repo_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    repo.enabled = False
    await session.commit()
    await send_webhook(client, "issue_comment", odin_comment(), "c1")
    assert await _count_tasks(session) == 0


async def test_odin_command_on_other_issue_creates_separate_task(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issue_comment", odin_comment(number=7), "c1")
    await send_webhook(client, "issue_comment", odin_comment(number=8), "c2")
    assert sorted(t.issue_number for t in await _tasks(session)) == [7, 8]


@pytest.mark.parametrize("terminal", [TaskState.CANCELLED, TaskState.FAILED])
async def test_odin_command_after_terminal_task_creates_fresh_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, terminal: TaskState
) -> None:
    await send_webhook(client, "issue_comment", odin_comment(comment_id=1), "c1")
    (old,) = await _tasks(session)
    await transition(session, old, terminal, "test: finish task")
    await session.commit()

    resp = await send_webhook(client, "issue_comment", odin_comment(comment_id=2), "c2")
    tasks = await _tasks(session)
    assert len(tasks) == 2
    new = tasks[1]
    assert resp.json()["task_id"] == new.id != old.id
    assert new.state is TaskState.VALIDATING_CONTEXT
    assert tasks[0].state is terminal


async def test_label_trigger_still_records_labeled_event_and_reason(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await send_webhook(client, "issues", insider_label(), "d1")
    (task,) = await _tasks(session)
    kinds = [e.kind for e in await _events(session, task.id)]
    assert "intake.labeled" in kinds
    assert "intake.command" not in kinds
    first = (
        await session.execute(
            select(TaskTransition).where(TaskTransition.task_id == task.id).order_by(TaskTransition.id).limit(1)
        )
    ).scalar_one()
    assert first.from_state is None and first.to_state is TaskState.RECEIVED
    assert first.reason == "agent label applied"


# --- race: the active-task lookup misses a task that exists (review fix A) ----------------------


def miss_first_lookup(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Make the first ``find_active_task`` call in intake return None, as if a concurrent delivery
    created the task between our lookup and our insert. Returns a call counter."""
    import odin.services.intake as intake

    real = intake.find_active_task
    calls: list[int] = []

    async def racy(*args: Any, **kwargs: Any) -> Task | None:
        calls.append(1)
        if len(calls) == 1:
            return None
        return await real(*args, **kwargs)

    monkeypatch.setattr(intake, "find_active_task", racy)
    return calls


async def _active_count(session: AsyncSession) -> int:
    from odin.domain.states import ACTIVE_STATES

    session.expire_all()
    stmt = select(func.count()).select_from(Task).where(Task.state.in_(list(ACTIVE_STATES)))
    return (await session.execute(stmt)).scalar_one()


async def _delivery_exists(session: AsyncSession, delivery_id: str) -> bool:
    session.expire_all()
    row = await session.get(WebhookDelivery, delivery_id)
    return row is not None


async def test_odin_command_racing_existing_task_becomes_a_reply(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = await _waiting_task(client, session, settings)
    calls = miss_first_lookup(monkeypatch)

    resp = await send_webhook(
        client, "issue_comment", odin_comment("/odin it's the product page", comment_id=77), "race1"
    )

    assert calls, "the patched lookup was never used; the race was not exercised"
    assert resp.status_code == 202
    assert resp.json()["status"] == "accepted"
    assert await _active_count(session) == 1
    assert await _count_tasks(session) == 1
    assert await _delivery_exists(session, "race1")
    (task,) = await _tasks(session)
    assert task.id == waiting.id
    assert task.state is TaskState.VALIDATING_CONTEXT
    comments = [e for e in await _events(session, task.id) if e.kind == "intake.comment"]
    assert len(comments) == 1
    assert comments[0].payload.get("comment_id") == 77


async def test_odin_command_racing_validating_task_records_reply(
    client: AsyncClient, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await send_webhook(client, "issues", insider_label(), "lbl")
    (before,) = await _tasks(session)
    revision = before.context_revision
    miss_first_lookup(monkeypatch)

    resp = await send_webhook(client, "issue_comment", odin_comment(comment_id=78), "race2")

    assert resp.status_code == 202
    assert await _active_count(session) == 1
    assert await _delivery_exists(session, "race2")
    (task,) = await _tasks(session)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert "intake.comment" in [e.kind for e in await _events(session, task.id)]
    assert task.context_revision == revision + 1  # in-flight evaluation of older context is invalidated


async def test_label_racing_existing_task_returns_202_and_one_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await send_webhook(client, "issues", insider_label(), "lbl1")
    calls = miss_first_lookup(monkeypatch)

    resp = await send_webhook(client, "issues", insider_label(), "lbl2")

    assert calls
    assert resp.status_code == 202
    assert await _active_count(session) == 1
    assert await _count_tasks(session) == 1


# --- part 2: re-triggering when no task is active ------------------------------------------------

_TO_PR = [
    TaskState.READY_TO_START,
    TaskState.IMPLEMENTING,
    TaskState.QA_IN_PROGRESS,
    TaskState.REVIEW_IN_PROGRESS,
    TaskState.APPROVED,
    TaskState.PR_CREATED,
]


async def _labeled_task_in(
    client: AsyncClient, session: AsyncSession, state: TaskState, delivery: str = "setup"
) -> Task:
    await send_webhook(client, "issues", insider_label(), delivery)
    task = (await _tasks(session))[-1]
    assert task.state is TaskState.VALIDATING_CONTEXT
    path = _TO_PR if state is TaskState.PR_CREATED else [state]
    for step in path:
        await transition(session, task, step, f"test: move to {step.value}")
    await session.commit()
    assert task.state is state
    return task


async def _reasons(session: AsyncSession, task_id: int) -> list[str]:
    stmt = select(TaskTransition.reason).where(TaskTransition.task_id == task_id).order_by(TaskTransition.id)
    return list((await session.execute(stmt)).scalars())


def _odin(delivery: str) -> tuple[str, dict[str, Any], str]:
    return ("issue_comment", odin_comment(comment_id=900), delivery)


def _label(delivery: str) -> tuple[str, dict[str, Any], str]:
    return ("issues", insider_label(), delivery)


@pytest.mark.parametrize("trigger", [_odin, _label], ids=["odin", "label"])
async def test_trigger_on_blocked_task_resumes_same_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, trigger: Any
) -> None:
    blocked = await _labeled_task_in(client, session, TaskState.BLOCKED)
    revision = blocked.context_revision

    resp = await send_webhook(client, *trigger("again1"))

    assert resp.status_code == 202
    (task,) = await _tasks(session)
    assert task.id == blocked.id
    assert resp.json()["task_id"] == blocked.id
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert task.context_revision > revision
    assert "intake.unblocked" in [e.kind for e in await _events(session, task.id)]
    last = (await _reasons(session, task.id))[-1]
    assert "unblocked" in last.lower()


@pytest.mark.parametrize(
    ("sender", "association"), [("mallory", "NONE"), ("drive-by", "CONTRIBUTOR"), (ISSUE_AUTHOR, "NONE")]
)
async def test_untrusted_odin_on_blocked_task_does_nothing(
    client: AsyncClient, session: AsyncSession, repo: Repository, sender: str, association: str
) -> None:
    blocked = await _labeled_task_in(client, session, TaskState.BLOCKED)
    reasons_before = await _reasons(session, blocked.id)
    await send_webhook(client, "issue_comment", odin_comment(sender=sender, association=association), "u1")
    (task,) = await _tasks(session)
    assert task.state is TaskState.BLOCKED
    assert await _reasons(session, task.id) == reasons_before
    assert "intake.unblocked" not in [e.kind for e in await _events(session, task.id)]


async def test_plain_comment_on_blocked_task_does_not_unblock(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    await _labeled_task_in(client, session, TaskState.BLOCKED)
    await send_webhook(client, "issue_comment", odin_comment("any news?"), "p1")
    (task,) = await _tasks(session)
    assert task.state is TaskState.BLOCKED


@pytest.mark.parametrize("trigger", [_odin, _label], ids=["odin", "label"])
async def test_trigger_with_pr_open_is_ignored(
    client: AsyncClient, session: AsyncSession, repo: Repository, trigger: Any
) -> None:
    done = await _labeled_task_in(client, session, TaskState.PR_CREATED)
    resp = await send_webhook(client, *trigger("again1"))
    assert resp.status_code == 202
    (task,) = await _tasks(session)
    assert task.id == done.id
    assert task.state is TaskState.PR_CREATED
    assert "intake.trigger_ignored_pr_open" in [e.kind for e in await _events(session, task.id)]


@pytest.mark.parametrize("terminal", [TaskState.CANCELLED, TaskState.FAILED])
async def test_label_after_terminal_task_creates_fresh_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, terminal: TaskState
) -> None:
    old = await _labeled_task_in(client, session, terminal)
    await send_webhook(client, "issues", insider_label(), "again1")
    tasks = await _tasks(session)
    assert len(tasks) == 2 and tasks[0].id == old.id
    assert tasks[1].state is TaskState.VALIDATING_CONTEXT


async def test_latest_task_decides_cancelled_then_pr_open(
    client: AsyncClient, session: AsyncSession, repo: Repository
) -> None:
    """An older CANCELLED task must not let a new trigger past a newer task whose PR is open."""
    first = await _labeled_task_in(client, session, TaskState.CANCELLED, delivery="s1")
    await send_webhook(client, "issue_comment", odin_comment(comment_id=1), "s2")
    second = (await _tasks(session))[-1]
    assert second.id != first.id
    for step in _TO_PR:
        await transition(session, second, step, "test")
    await session.commit()

    await send_webhook(client, "issue_comment", odin_comment(comment_id=2), "s3")
    tasks = await _tasks(session)
    assert len(tasks) == 2
    assert tasks[1].state is TaskState.PR_CREATED
    assert "intake.trigger_ignored_pr_open" in [e.kind for e in await _events(session, second.id)]


def test_blocked_transitions() -> None:
    from odin.domain.states import InvalidTransition, ensure_transition

    ensure_transition(TaskState.BLOCKED, TaskState.VALIDATING_CONTEXT)
    ensure_transition(TaskState.BLOCKED, TaskState.CANCELLED)
    for bad in (TaskState.IMPLEMENTING, TaskState.READY_TO_START, TaskState.PR_CREATED, TaskState.APPROVED):
        with pytest.raises(InvalidTransition):
            ensure_transition(TaskState.BLOCKED, bad)


async def test_odin_command_losing_race_still_records_installation(
    client: AsyncClient, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lost insert is rolled back in a savepoint; the route's installation update must survive."""
    repo_id = repo.id
    await send_webhook(client, "issues", insider_label(), "lbl")
    session.expire_all()
    before = await session.get(Repository, repo_id)
    assert before is not None and before.installation_id is None
    calls = miss_first_lookup(monkeypatch)

    payload = odin_comment(comment_id=79)
    payload["installation"] = {"id": 4242}
    resp = await send_webhook(client, "issue_comment", payload, "race-inst")

    assert calls
    assert resp.status_code == 202
    session.expire_all()
    stored = await session.get(Repository, repo_id)
    assert stored is not None and stored.installation_id == 4242
    assert await _active_count(session) == 1
    assert await _delivery_exists(session, "race-inst")


async def test_odin_command_unblock_race_with_other_active_task_becomes_reply(
    client: AsyncClient, session: AsyncSession, repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Latest task is BLOCKED, but another task for the issue is already active (a concurrent
    trigger won). Unblocking must lose cleanly and the comment becomes a reply on the active task."""
    active = Task(repository_id=repo.id, issue_number=7, state=TaskState.VALIDATING_CONTEXT)
    session.add(active)
    await session.commit()
    blocked = Task(repository_id=repo.id, issue_number=7, state=TaskState.BLOCKED)
    session.add(blocked)
    await session.commit()
    blocked_id, active_id = blocked.id, active.id
    assert blocked_id > active_id  # BLOCKED is the latest task
    revision = active.context_revision
    calls = miss_first_lookup(monkeypatch)

    resp = await send_webhook(client, "issue_comment", odin_comment(comment_id=80), "unblock-race")

    assert calls
    assert resp.status_code == 202
    assert await _active_count(session) == 1
    assert await _count_tasks(session) == 2
    assert await _delivery_exists(session, "unblock-race")
    session.expire_all()
    still_blocked = await session.get(Task, blocked_id)
    winner = await session.get(Task, active_id)
    assert still_blocked is not None and still_blocked.state is TaskState.BLOCKED
    assert winner is not None and winner.state is TaskState.VALIDATING_CONTEXT
    assert winner.context_revision == revision + 1
    assert "intake.unblocked" not in [e.kind for e in await _events(session, blocked_id)]
    replies = [e for e in await _events(session, active_id) if e.kind == "intake.comment"]
    assert len(replies) == 1 and replies[0].payload.get("comment_id") == 80


# === QA round 3 =================================================================================

# --- 1. parser performance (HTML comment handling must stay linear) -----------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<!---->\n" * 8192, False),
        ("<!-- x -->\n" * 5900, False),
        (("<!-- a -->\n" * 5000) + "/odin", True),
    ],
    ids=["empty-comments-8192", "short-comments-5900", "command-after-5000-comments"],
)
def test_has_odin_command_is_fast_on_many_html_comments(body: str, expected: bool) -> None:
    import time

    has_odin_command("/odin")  # import outside the timed region
    start = time.perf_counter()
    result = has_odin_command(body)
    elapsed = time.perf_counter() - start
    assert result is expected
    assert elapsed < 0.2, f"has_odin_command took {elapsed:.3f}s"


# --- 2. outsiders never reach the parser --------------------------------------------------------


def spy_parser(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """Replace the parser intake uses with a recording wrapper around the real one."""
    import odin.services.intake as intake

    real = intake.has_odin_command
    calls: list[str | None] = []

    def spy(body: str | None) -> bool:
        calls.append(body)
        return real(body)

    monkeypatch.setattr(intake, "has_odin_command", spy)
    return calls


@pytest.mark.parametrize(
    ("sender", "association"),
    [("mallory", "NONE"), (ISSUE_AUTHOR, "NONE"), ("drive-by", "CONTRIBUTOR"), (ISSUE_AUTHOR, "FIRST_TIMER")],
)
async def test_untrusted_comment_never_reaches_parser(
    client: AsyncClient,
    session: AsyncSession,
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    sender: str,
    association: str,
) -> None:
    calls = spy_parser(monkeypatch)
    resp = await send_webhook(client, "issue_comment", odin_comment(sender=sender, association=association), "u1")
    assert resp.status_code == 202
    assert calls == []
    assert await _count_tasks(session) == 0


@pytest.mark.parametrize(("body", "creates"), [("/odin fix it", True), ("just a remark", False)])
async def test_insider_comment_reaches_parser(
    client: AsyncClient,
    session: AsyncSession,
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    creates: bool,
) -> None:
    calls = spy_parser(monkeypatch)
    await send_webhook(client, "issue_comment", odin_comment(body), "i1")
    assert calls == [body]
    assert await _count_tasks(session) == (1 if creates else 0)


# --- 3. labels applied by an issue template (sender is the outsider issue author) ---------------


def label_payload(sender: str, author_association: str | None) -> dict[str, Any]:
    payload = issue_payload("labeled", sender=sender)
    payload["issue"]["user"] = {"login": ISSUE_AUTHOR}
    if author_association is not None:
        payload["issue"]["author_association"] = author_association
    return payload


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR"])
async def test_template_label_from_outsider_author_creates_no_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, association: str
) -> None:
    with capture_all_logs() as logs:
        resp = await send_webhook(client, "issues", label_payload(ISSUE_AUTHOR, association), "t1")
    assert resp.status_code == 202
    assert await _count_tasks(session) == 0
    assert [e["event"] for e in logs].count("intake.label_ignored_untrusted_template") == 1


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR"])
async def test_template_label_from_outsider_author_does_not_unblock(
    client: AsyncClient, session: AsyncSession, repo: Repository, association: str
) -> None:
    await send_webhook(client, "issues", label_payload(INSIDER, "NONE"), "setup")
    (task,) = await _tasks(session)
    await transition(session, task, TaskState.BLOCKED, "test: block")
    await session.commit()
    task_id = task.id

    with capture_all_logs() as logs:
        await send_webhook(client, "issues", label_payload(ISSUE_AUTHOR, association), "t1")
    (after,) = await _tasks(session)
    assert after.id == task_id
    assert after.state is TaskState.BLOCKED
    assert "intake.unblocked" not in [e.kind for e in await _events(session, task_id)]
    assert [e["event"] for e in logs].count("intake.label_ignored_untrusted_template") == 1


@pytest.mark.parametrize("association", ["COLLABORATOR", "MEMBER", "OWNER"])
async def test_label_from_insider_issue_author_creates_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, association: str
) -> None:
    await send_webhook(client, "issues", label_payload(ISSUE_AUTHOR, association), "t1")
    (task,) = await _tasks(session)
    assert task.state is TaskState.VALIDATING_CONTEXT


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR"])
async def test_label_added_by_insider_to_outsider_issue_creates_task(
    client: AsyncClient, session: AsyncSession, repo: Repository, association: str
) -> None:
    with capture_all_logs() as logs:
        await send_webhook(client, "issues", label_payload(INSIDER, association), "t1")
    (task,) = await _tasks(session)
    assert task.state is TaskState.VALIDATING_CONTEXT
    assert "intake.label_ignored_untrusted_template" not in [e["event"] for e in logs]
