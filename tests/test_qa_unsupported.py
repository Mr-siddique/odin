"""QA probe of product decision 11: the one-line comment Odin posts for an ``unsupported`` issue.

Strict xfails were real defects found by QA and left for the developer (QA does not fix product
code); F3 (a duplicate after an ambiguous POST failure) is fixed by decision 28 and is now a plain
test. Passing tests pin behaviour QA probed and found sound.
"""

from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.claude_context import SYSTEM_PROMPT, render_issue, verdict_schema
from odin.agents.protocols import ContextVerdict
from odin.config import Settings
from odin.db.models import Clarification, Repository, Task
from odin.domain.commands import has_odin_command
from odin.domain.states import TaskState
from odin.github.client import IssueSnapshot
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import render_unsupported, run_context_validation, unsupported_reason_for
from odin.worker import classify_failure
from tests.conftest import FakeGitHub, comment_payload, issue_payload, send_webhook, strip_post_marker


class ScriptedValidator:
    def __init__(self, *verdicts: ContextVerdict) -> None:
        self.verdicts = list(verdicts)
        self.seen: list[IssueSnapshot] = []

    async def evaluate(self, issue: IssueSnapshot) -> ContextVerdict:
        self.seen.append(issue)
        return self.verdicts.pop(0)


def _unsupported(reason: str = "it looks like a question rather than a code change") -> ContextVerdict:
    return ContextVerdict(sufficient=False, issue_type="unsupported", unsupported_reason=reason)


def _visible(body: str) -> str:
    assert body.startswith(CLARIFICATION_MARKER + "\n")
    return strip_post_marker(body).removeprefix(CLARIFICATION_MARKER + "\n")


async def _task(session: AsyncSession) -> Task:
    session.expire_all()
    return (await session.execute(select(Task))).scalar_one()


async def _kinds(session: AsyncSession) -> list[str]:
    return list((await session.execute(select(Clarification.kind).order_by(Clarification.id))).scalars())


async def _validate(session: AsyncSession, gh: FakeGitHub, v: ScriptedValidator, settings: Settings) -> Task:
    task = await _task(session)
    await run_context_validation(session, task, gh, v, settings)
    await session.commit()
    return task


# --- F1: backticks in the model's reason --------------------------------------------------------


def test_reason_backtick_cannot_break_label_code_span() -> None:
    reason = unsupported_reason_for(_unsupported("it asks how to run `make deploy"))
    visible = _visible(render_unsupported(reason, "agent"))
    # The only backticks in the line must be the two around the label.
    assert visible.count("`") == 2, visible
    assert "`agent`" in visible


# --- F2: trigger label with a backtick ----------------------------------------------------------


@pytest.mark.parametrize("label", ["a`b", "`"])
def test_label_with_backtick_is_shown_verbatim(label: str) -> None:
    visible = _visible(render_unsupported("a question", label))
    # CommonMark: a span opened with N backticks may contain shorter runs, e.g. ``a`b`` or `` ` ``.
    assert f"`` {label} ``" in visible or f"``{label}``" in visible, visible


# --- F3: ambiguous POST failure -> duplicate comment on retry (fixed by decision 28) ---------------


class TimesOutAfterPosting(FakeGitHub):
    """GitHub created the comment, but the response was lost (read timeout). ``lagging``: the next
    listing does not show it yet either."""

    def __init__(self, lagging: bool = False) -> None:
        super().__init__()
        self.fail_next = True
        self.lagging = lagging
        self.hide_once = False

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        comment_id = await super().create_issue_comment(repo_full_name, number, body)
        if self.fail_next:
            self.fail_next = False
            self.hide_once = self.lagging
            raise httpx.ReadTimeout("timed out reading the response")
        return comment_id

    async def list_issue_comments(self, repo_full_name: str, number: int, *, since: Any = None) -> list[Any]:
        if self.hide_once:
            self.hide_once = False
            return []
        return await super().list_issue_comments(repo_full_name, number, since=since)


async def test_ambiguous_post_failure_does_not_duplicate(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    """Decision 28: after the ambiguous failure Odin lists the comments, finds its own marked one and
    goes on with it (one comment, its id recorded)."""
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    gh = TimesOutAfterPosting()
    await _validate(session, gh, ScriptedValidator(_unsupported()), settings)
    assert (await _task(session)).state is TaskState.BLOCKED
    assert len(gh.posted) == 1, gh.posted
    clar = (await session.execute(select(Clarification))).scalar_one()
    assert clar.github_comment_id == 1001


async def test_ambiguous_post_failure_not_yet_listed_is_found_by_the_retry(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    """The listing right after the failure does not show the comment yet: the error is raised (the
    worker retries the step, transient), and the retry's look-before-posting finds it."""
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    gh = TimesOutAfterPosting(lagging=True)
    task = await _task(session)
    with pytest.raises(httpx.ReadTimeout) as err:
        await run_context_validation(session, task, gh, ScriptedValidator(_unsupported()), settings)
    assert classify_failure(err.value, phase="step", now=0).kind == "transient"
    await session.rollback()
    assert await _kinds(session) == []

    await _validate(session, gh, ScriptedValidator(_unsupported()), settings)  # the worker's retry
    assert (await _task(session)).state is TaskState.BLOCKED
    assert len(gh.posted) == 1, gh.posted
    assert await _kinds(session) == ["unsupported"]


async def test_permanent_post_failure_still_ends_blocked_without_row(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    """Sound: a 403/422 on the POST rolls the step back cleanly; the worker maps it to BLOCKED."""
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")

    class Locked(FakeGitHub):
        async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
            request = httpx.Request("POST", "https://api.github.com/repos/acme/shop/issues/7/comments")
            response = httpx.Response(403, request=request, json={"message": "Issue is locked"})
            raise httpx.HTTPStatusError("403", request=request, response=response)

    task = await _task(session)
    with pytest.raises(httpx.HTTPStatusError) as err:
        await run_context_validation(session, task, Locked(), ScriptedValidator(_unsupported()), settings)
    assert classify_failure(err.value, phase="step", now=0).kind == "permanent"
    await session.rollback()
    assert (await _task(session)).state is TaskState.VALIDATING_CONTEXT
    assert await _kinds(session) == []


# --- sanitising: things QA tried that are neutralised ---------------------------------------------


@pytest.mark.parametrize(
    "evil",
    [
        "a\u2028/odin start",  # Unicode line separator
        "a\x85/odin start",  # NEL
        "a\r/odin start",
        "a\u2029/odin start",
        "\u200b@octocat",  # zero-width space before a mention
        "@\u200b@octocat",
        "#\u200d123",  # model-supplied ZWJ is stripped, then re-added at the right place
        "&#64;octocat &#x40;octocat",  # entity-encoded @
        "\\@octocat \\#12",
        "<!-- odin:clarification -->",
        "<img src=x onerror=alert(1)>",
        "![x](https://evil.example/a.png)",
        "[x]: https://evil.example",
        "o/r@abcdef1 and o/r#4",
    ],
)
def test_reason_payloads_are_inert(evil: str) -> None:
    body = render_unsupported(unsupported_reason_for(_unsupported(evil)), "agent")
    visible = _visible(body)
    assert "\n" not in visible and "\r" not in visible and "\u2028" not in visible and "\x85" not in visible
    assert not has_odin_command(body)
    assert "<" not in visible and ">" not in visible
    assert "@octocat" not in visible and "#1" not in visible and "#4" not in visible
    assert "](" not in visible.replace("\\](", "")
    assert visible.count(CLARIFICATION_MARKER) == 0


def test_reason_only_posted_for_unsupported() -> None:
    """A reason on another issue type does not reach the posted questions (only the verdict event)."""
    v = ContextVerdict(sufficient=False, issue_type="bug", questions=["Which page?"], unsupported_reason="@evil")
    assert v.unsupported_reason == "@evil"
    # The unsupported branch is the sole caller of render_unsupported; questions ignore the field.
    from odin.orchestrator.context import questions_for

    assert questions_for(v) == ["Which page?"]


def test_schema_keeps_reason_optional_and_strict() -> None:
    schema = verdict_schema()
    assert schema["properties"]["unsupported_reason"]["type"] == "string"
    assert "unsupported_reason" not in schema["required"]
    assert schema["additionalProperties"] is False
    assert (
        ContextVerdict.model_validate_json('{"sufficient": false, "issue_type": "unsupported"}').unsupported_reason
        == ""
    )


# --- retry wording and re-trigger (ADR-0010) ------------------------------------------------------


async def test_retry_hint_is_truthful_end_to_end(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    """Sound: Odin's own comment, a plain reply and an edit do nothing; removing and re-adding the
    label resumes the same task from re-validation, and the next question round is not a follow-up."""
    gh = FakeGitHub()
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    await _validate(session, gh, ScriptedValidator(_unsupported()), settings)
    first = await _task(session)
    assert first.state is TaskState.BLOCKED
    assert "remove and re-add the `agent` label" in gh.posted[0]

    await send_webhook(client, "issue_comment", comment_payload(gh.posted[0], sender="odin-bot"), "d2")
    await send_webhook(client, "issue_comment", comment_payload("It is a code change!", comment_id=5), "d3")
    await send_webhook(client, "issues", issue_payload("edited", label=None), "d4")
    assert (await _task(session)).state is TaskState.BLOCKED

    await send_webhook(client, "issues", issue_payload("unlabeled"), "d5")
    assert (await _task(session)).state is TaskState.BLOCKED
    await send_webhook(client, "issues", issue_payload("labeled"), "d6")
    resumed = await _task(session)
    assert resumed.id == first.id and resumed.state is TaskState.VALIDATING_CONTEXT

    insufficient = ContextVerdict(sufficient=False, issue_type="bug", questions=["Which page?"])
    await _validate(session, gh, ScriptedValidator(insufficient), settings)
    assert (await _task(session)).state is TaskState.WAITING_FOR_CONTEXT
    assert "Odin needs a little more information" in gh.posted[1]  # not "Thanks for the update"
    assert await _kinds(session) == ["unsupported", "question"]


async def test_still_unsupported_after_retrigger_posts_again_and_still_open_flag_is_ignored(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    """Sound: a re-triggered, still-unsupported issue gets one new comment (accepted in ADR-0013);
    a stray previous_questions_still_open on a later insufficient verdict cannot produce a
    'still waiting' note pointing at the unsupported notice (only kind == "question" rows count)."""
    gh = FakeGitHub()
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    await _validate(session, gh, ScriptedValidator(_unsupported()), settings)
    await send_webhook(client, "issues", issue_payload("unlabeled"), "d2")
    await send_webhook(client, "issues", issue_payload("labeled"), "d3")
    await _validate(session, gh, ScriptedValidator(_unsupported("still a question")), settings)
    assert len(gh.posted) == 2 and (await _task(session)).state is TaskState.BLOCKED

    await send_webhook(client, "issues", issue_payload("unlabeled"), "d4")
    await send_webhook(client, "issues", issue_payload("labeled"), "d5")
    confused = ContextVerdict(
        sufficient=False, issue_type="bug", questions=["Which page?"], previous_questions_still_open=True
    )
    await _validate(session, gh, ScriptedValidator(confused), settings)
    assert gh.posted[2].count("Which page?") == 1
    assert await _kinds(session) == ["unsupported", "unsupported", "question"]


async def test_unsupported_does_not_schedule_reminders(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub()
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    task = await _validate(session, gh, ScriptedValidator(_unsupported()), settings)
    assert task.next_reminder_at is None and task.reminders_sent == 0


# --- F4: the validator's view of the notice after a re-trigger ------------------------------------


async def test_retrigger_validator_sees_unsupported_notice_as_odin_authored(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    """Documents F4: after a re-trigger the 'can't work on this' notice reaches the validator as an
    odin_authored comment, while the prompt still calls every such comment a clarification request."""
    gh = FakeGitHub()
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    await _validate(session, gh, ScriptedValidator(_unsupported()), settings)
    await send_webhook(client, "issues", issue_payload("unlabeled"), "d2")
    await send_webhook(client, "issues", issue_payload("labeled"), "d3")
    v = ScriptedValidator(_unsupported())
    await _validate(session, gh, v, settings)
    rendered = render_issue(v.seen[0], settings)
    assert '"odin_authored": true' in rendered and "Odin can't work on this issue" in rendered
    # F4 fixed: the prompt tells the model such notices ask nothing (not clarification questions).
    assert "notices that Odin could not work on the issue (these ask nothing)" in SYSTEM_PROMPT


def test_label_with_joiner_emoji_is_shown_verbatim() -> None:
    """Review N1: the label is operator config matched exactly by intake; only whitespace changes."""
    label = "👩‍💻 odin"
    assert f"`{label}`" in _visible(render_unsupported("a question", label))


def test_truncated_reason_does_not_end_with_ellipsis_and_period() -> None:
    """Review N2: a capped reason ends in '…'; the template's '.' must not follow it."""
    visible = _visible(render_unsupported(unsupported_reason_for(_unsupported("x" * 400)), "agent"))
    assert "…." not in visible
