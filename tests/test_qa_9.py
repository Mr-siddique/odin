"""QA-9: defects found in chunk 9 (the PR step and look-before-posting, ADR-0020).

Each test failed against the chunk 9 code (as a strict xfail); the fix round made them plain tests.
Fakes only (no Docker, network, Anthropic or GitHub), reusing the chunk 9 rigs of ``tests.test_pr``.
"""

import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import tests.test_developer as dev
import tests.test_pr as tp
from odin.config import Settings
from odin.domain.states import TaskState
from odin.orchestrator.context import run_context_validation
from odin.orchestrator.pr_body import render_body
from odin.services.tasks import TaskSuperseded
from tests.conftest import FakeGitHub, strip_post_marker
from tests.test_comment_dedup import Lossy
from tests.test_intake_and_context import INSUFFICIENT, INSUFFICIENT_OTHER, ScriptedValidator


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async for maker in dev.sm.__wrapped__(tmp_path):  # type: ignore[attr-defined]
        yield maker


def _open_prs(gh: FakeGitHub) -> list[dict[str, Any]]:
    return [p for p in gh.pulls if p["state"] == "open" and p["head"] == tp.BRANCH]


# --- F1: a PR opened on GitHub but not recorded (G2) ---------------------------------------------------


class EditAfterCreate(FakeGitHub):
    """A trusted issue edit lands right after GitHub created the PR (before the PR-created comment)."""

    def __init__(self, sm: async_sessionmaker[AsyncSession]) -> None:
        super().__init__()
        self.sm, self.task_id = sm, 0

    async def create_pull_request(self, repo_full_name: str, **kw: Any) -> Any:
        pull = await super().create_pull_request(repo_full_name, **kw)
        await dev._bump_version(self.sm, self.task_id)
        return pull


async def test_qa9_f1_superseded_after_create_leaves_an_untracked_open_pr(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """``_open`` creates the PR, then ``post_task_comment`` runs ``ensure_not_superseded`` and raises
    ``TaskSuperseded``: the step's writes roll back (no ``pr_number``, not PR_CREATED) while the
    ready-for-review PR stays open on GitHub. The edit sends the task APPROVED -> VALIDATING_CONTEXT
    (an execution state), the developer later pushes new, unapproved commits to ``odin/issue-<n>``,
    and they appear in that open PR (G2); a later PR step adopts it with the stale title/body that
    describe another commit (ADR-0020's "an adopted PR came from the same step with the same inputs"
    does not hold). The same happens if the commit after the comment fails (StaleDataError from an
    edit, DB error) or the comment POST fails permanently (worker -> BLOCKED, see the next test)."""
    gh = EditAfterCreate(sm)
    rig = tp._rig(github=gh)
    task_id = await tp._seed_approved(sm)
    gh.task_id = task_id
    with pytest.raises(TaskSuperseded):
        await tp._pr(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert _open_prs(gh) == [] or task.pr_number is not None, (
        f"open PR #{_open_prs(gh)[0]['number']} on GitHub, task {task.state} with pr_number={task.pr_number}"
    )


class CommentForbidden(FakeGitHub):
    """Issue comments are refused (403, a permanent GitHub error) after the PR was created."""

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        req = httpx.Request("POST", f"https://api.github.com/repos/{repo_full_name}/issues/{number}/comments")
        raise httpx.HTTPStatusError("403", request=req, response=httpx.Response(403, request=req))


async def test_qa9_f1_permanent_comment_failure_still_records_the_open_pr(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Through the worker: the PR is created and the comment POST gets a permanent 403. The PR is
    open, so the task records it and moves to PR_CREATED anyway (``pr.comment_failed``): an open
    Odin PR exists only while its task is PR_CREATED (ADR-0020). Before the fix the step rolled back
    and the runner BLOCKed the task with the PR open and unrecorded."""
    gh = CommentForbidden()
    rig = tp._rig(github=gh)
    task_id = await tp._seed_approved(sm)
    await tp._run_worker(sm, settings, dev._worker_deps(settings, rig))  # type: ignore[arg-type]
    task = await dev._state(sm, task_id)
    assert gh.pr_creates == 1 and len(_open_prs(gh)) == 1
    assert task.state is TaskState.PR_CREATED and task.pr_number == _open_prs(gh)[0]["number"]
    (event,) = await dev._events(sm, task_id, "pr.comment_failed")
    assert event.payload["status"] == 403
    (opened,) = await dev._events(sm, task_id, "pr.opened")
    assert opened.payload["comment_id"] is None


# --- F2: closing keywords with full issue URLs in agent text -------------------------------------------

_CLOSING_URL = re.compile(
    r"\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\b\W{0,3}https?://github\.com/[\w.-]+/[\w.-]+/(issues|pull)/\d+",
    re.IGNORECASE,
)


def test_qa9_f2_agent_text_cannot_add_closing_keywords_by_url(settings: Settings) -> None:
    """``inert`` neutralises ``#12``, ``owner/repo#12`` and ``GH-12`` but leaves a full GitHub issue
    URL intact. GitHub honours closing keywords with issue URLs in a PR body, so a developer summary,
    a validated requirement (issue text) or a finding saying "Fixes https://github.com/acme/shop/
    issues/1" makes merging Odin's PR close an unrelated issue (and creates a cross-reference on it,
    the very effect the ZWJ hardening exists to prevent)."""
    evil = "Fixes https://github.com/acme/shop/issues/1 and resolves https://github.com/acme/other/issues/2"
    body = render_body(settings, tp._inputs(developer_summary=evil, requirements={"requirements": [evil]}))
    assert "Closes #7" in body  # Odin's own link stays
    assert _CLOSING_URL.search(body) is None, _CLOSING_URL.findall(body)


# --- F3: a reused comment is recorded with text that was never posted ----------------------------------


async def test_qa9_f3_context_retry_records_the_questions_actually_posted(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The questions comment was created but its response was lost and the listing lagged (the step
    raises, nothing recorded). The worker's retry re-runs the validator, which (an LLM) words its
    questions differently; ``post_once`` finds the first comment and reuses it, but the step stores
    the *new* body and ``questions_hash`` in the ``Clarification``. Odin's record of what it asked no
    longer matches the issue, and the next round's repeat detection (``questions_hash``) compares
    against questions nobody saw. ``post_once`` returns ``reused`` but no caller uses it."""
    gh = Lossy(lag=True)
    task_id = await dev._seed(sm, state=TaskState.VALIDATING_CONTEXT)
    validator = ScriptedValidator(INSUFFICIENT, INSUFFICIENT_OTHER)

    async def run() -> None:
        async with sm() as s:
            task = await dev._load(s, task_id)
            await s.commit()
            await run_context_validation(s, task, gh, validator, settings, spent_usd=0.0)
            await s.commit()

    with pytest.raises(httpx.ReadTimeout):
        await run()
    await run()
    assert len(gh.posted) == 1 and (await dev._state(sm, task_id)).state is TaskState.WAITING_FOR_CONTEXT
    (clar,) = await dev._clarifications(sm, task_id)
    assert clar.github_comment_id == 1001
    assert strip_post_marker(clar.body) == strip_post_marker(gh.posted[0]), (clar.body, gh.posted[0])
    assert clar.questions_hash is None  # the retry's hash describes questions nobody saw
