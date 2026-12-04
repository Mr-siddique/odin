"""Owner decision 23: an issue edit never starts Claude Code (ADR-0006, ADR-0017).

An edit still stops a run in progress and re-runs the cheap context check. If the check passes, the
task posts one comment and goes to BLOCKED; re-adding the label resumes from the branch. A reply to
Odin's questions continues only when the current validation was started by the label. A superseded
run that finished still pushes its work; the comment names the branch (read from GitHub).

Fakes only (sandbox, publisher, GitHub, validator), through the real intake handlers and worker.
"""

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import tests.test_developer as dev
from odin.agents.protocols import ContextVerdict
from odin.config import Settings
from odin.db.models import Repository
from odin.domain.states import TaskState
from odin.github.client import IssueSnapshot
from odin.services.intake import handle_issue_comment_created, handle_issue_edited, handle_issue_labeled
from odin.worker import Outcome, RunResult, WorkerDeps, claim_next, default_steps, run_claimed
from tests.conftest import FakeGitHub, comment_payload, issue_payload
from tests.test_developer import FakePublisher, Rig, Script, _claude_runs, _events, _rig, _state, _with_publisher

sm = dev.sm  # file-backed SQLite, one connection per session

SUFFICIENT = ContextVerdict(
    sufficient=True, issue_type="bug", requirements=["Fix the total"], acceptance_criteria=["Total is right"]
)
INSUFFICIENT = ContextVerdict(sufficient=False, issue_type="bug", questions=["Which currency?"])


class Validator:
    """Answers SUFFICIENT unless told otherwise; counts the (cheap) context checks."""

    def __init__(self, *verdicts: ContextVerdict) -> None:
        self.verdicts = list(verdicts)
        self.calls = 0

    async def evaluate(self, issue: IssueSnapshot) -> ContextVerdict:
        self.calls += 1
        return self.verdicts.pop(0) if self.verdicts else SUFFICIENT


def _deps(settings: Settings, rig: Rig, validator: Validator, heartbeat: float | None = None) -> WorkerDeps:
    async def resolve(session: AsyncSession, repo: Repository) -> FakeGitHub:
        return rig.github

    return WorkerDeps(settings=settings, github=resolve, context_validator=validator, developer=rig.deps,
                      heartbeat_seconds=heartbeat)  # fmt: skip


async def _run_next(
    sm: async_sessionmaker[AsyncSession],
    settings: Settings,
    rig: Rig,
    validator: Validator,
    heartbeat: float | None = None,
) -> RunResult:
    now = datetime.now(UTC)
    async with sm() as s:
        claim = await claim_next(s, worker_id="w1", states=set(default_steps()), now=now, lease_seconds=300)
    assert claim is not None
    return await run_claimed(sm, claim, default_steps(), _deps(settings, rig, validator, heartbeat), now)


async def _labelled(sm: async_sessionmaker[AsyncSession], settings: Settings) -> int:
    """A maintainer labels issue 7 (intake creates the task in VALIDATING_CONTEXT)."""
    async with sm() as s:
        s.add(Repository(full_name="acme/shop", trigger_label="agent", installation_id=7))
        await s.commit()
    return await _label(sm, settings)


async def _label(sm: async_sessionmaker[AsyncSession], settings: Settings) -> int:
    async with sm() as s:
        task = await handle_issue_labeled(s, issue_payload("labeled"), settings=settings)
        assert task is not None
        await s.commit()
        return task.id


async def _edit(sm: async_sessionmaker[AsyncSession], settings: Settings, updated_at: str | None = None) -> None:
    payload = issue_payload("edited", label=None)
    if updated_at is not None:
        payload["issue"]["updated_at"] = updated_at
    async with sm() as s:
        assert await handle_issue_edited(s, payload, settings) is not None
        await s.commit()


async def _reply(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    async with sm() as s:  # the issue author answers Odin's question (trusted, ADR-0007)
        assert await handle_issue_comment_created(s, comment_payload("In euros."), settings) is not None
        await s.commit()


async def _to_implementing(sm: async_sessionmaker[AsyncSession], settings: Settings, rig: Rig, v: Validator) -> None:
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED  # context passes
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED  # READY_TO_START
    assert (await _state(sm, 1)).state is TaskState.IMPLEMENTING


async def test_an_edit_mid_run_stops_claude_and_blocks_after_the_recheck_until_relabelled(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(Script(block=asyncio.Event()))
    v = Validator()
    task_id = await _labelled(sm, settings)
    await _to_implementing(sm, settings, rig, v)

    run = asyncio.create_task(_run_next(sm, settings, rig, v, heartbeat=0.05))
    for _ in range(300):
        if rig.sandbox.workspaces and rig.ws.started.is_set():
            break
        await asyncio.sleep(0.01)
    await _edit(sm, settings)  # mid-run: the heartbeat sees the new version and stops the run
    assert (await asyncio.wait_for(run, 5)).outcome is Outcome.SUPERSEDED
    assert rig.ws.destroyed == 1 and rig.publisher.calls == []
    assert (await _state(sm, task_id)).state is TaskState.VALIDATING_CONTEXT

    # The cheap check runs again and passes, but the edit does not start Claude Code.
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    task = await _state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.requirements_version == 2
    (body,) = rig.github.posted
    assert "an edit does not start Odin's developer agent by itself" in body
    assert "Nothing has been implemented yet." in body and "remove and re-add the `agent` label" in body
    assert _claude_runs(rig) == 1 and v.calls == 2
    async with sm() as s:  # nothing claims it by itself
        assert await claim_next(s, worker_id="w9", states=set(default_steps()), now=datetime.now(UTC),
                                lease_seconds=300) is None  # fmt: skip

    # Re-adding the label resumes from the branch: Claude Code runs again.
    rig.script.block, rig.script.resumed = None, True
    assert await _label(sm, settings) == task_id
    await _to_implementing(sm, settings, rig, v)
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    assert _claude_runs(rig) == 2 and (await _state(sm, task_id)).state is TaskState.QA_IN_PROGRESS
    assert rig.publisher.calls[-1]["resumed"] is True and len(rig.github.posted) == 1


async def test_a_run_superseded_after_claude_finished_still_pushes_and_the_comment_names_the_branch(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The edit lands while Claude Code finishes (the heartbeat has not noticed yet): the step still
    pushes the work (decision 23 keeps it) but posts nothing; the context step finds the branch on
    GitHub, names it and records its head (no Claude)."""
    rig = _rig()
    v = Validator()
    task_id = await _labelled(sm, settings)
    await _to_implementing(sm, settings, rig, v)

    async def edit() -> None:
        await _edit(sm, settings)

    rig.script.during_run = edit
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUPERSEDED
    (call,) = rig.publisher.calls
    assert call["bundle_exists"] and call["start_sha"] == dev.BASE and rig.github.posted == []

    rig.script.during_run = None
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    task = await _state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.branch_name == "odin/issue-7" and task.head_sha == dev.TIP
    (body,) = rig.github.posted
    assert "The work so far is on the branch `odin/issue-7`." in body
    assert _claude_runs(rig) == 1 and len(rig.publisher.calls) == 1
    (ev,) = await _events(sm, task_id, "context.edit_relabel_posted")
    assert ev.payload["head_sha"] == dev.TIP


class EditingPublisher(FakePublisher):
    """The issue is edited right after the push reached GitHub, before the step records it."""

    def __init__(self, sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
        super().__init__()
        self.sm, self.settings, self.on = sm, settings, False

    async def publish(self, *a: Any, **k: Any) -> Any:
        res = await super().publish(*a, **k)
        if self.on:
            await _edit(self.sm, self.settings)
        return res


async def test_an_edit_after_the_push_before_the_step_commits_still_names_the_branch(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Review 22 M2: the developer's outcome checkpoint is refused (the claim changed) and its step
    rolls back, yet the context step knows the branch holds the work: it reads it from GitHub."""
    pub = EditingPublisher(sm, settings)
    rig = _with_publisher(_rig(), pub)
    v = Validator()
    task_id = await _labelled(sm, settings)
    await _to_implementing(sm, settings, rig, v)
    pub.on = True
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUPERSEDED
    pub.on = False
    names = [e.payload["name"] for e in await _events(sm, task_id, "step.checkpoint")]
    assert names == ["developer.agent_started"]  # the outcome after the push was refused (M1)
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    task = await _state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.branch_name == "odin/issue-7" and task.head_sha == dev.TIP
    (body,) = rig.github.posted
    assert "The work so far is on the branch `odin/issue-7`." in body
    assert len(pub.calls) == 1 and _claude_runs(rig) == 1


async def test_an_edit_during_the_push_lets_the_push_finish(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The heartbeat cancels the step for the edit while the push is in flight: the push is shielded
    and finishes; nothing is posted by the developer; the context step names the branch."""

    class SlowPublisher(FakePublisher):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def publish(self, *a: Any, **k: Any) -> Any:
            self.entered.set()
            await self.release.wait()
            return await super().publish(*a, **k)

    pub = SlowPublisher()
    rig = _with_publisher(_rig(), pub)
    v = Validator()
    task_id = await _labelled(sm, settings)
    await _to_implementing(sm, settings, rig, v)
    run = asyncio.create_task(_run_next(sm, settings, rig, v, heartbeat=0.05))
    await asyncio.wait_for(pub.entered.wait(), 5)
    await _edit(sm, settings)
    await asyncio.sleep(0.3)  # the heartbeat sees the edit and cancels the step
    assert not run.done()  # waiting for the push in flight
    pub.release.set()
    assert (await asyncio.wait_for(run, 5)).outcome is Outcome.SUPERSEDED
    assert rig.github.branches == {"odin/issue-7": dev.TIP} and rig.github.posted == []
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    assert (await _state(sm, task_id)).state is TaskState.BLOCKED
    assert "`odin/issue-7`" in rig.github.posted[0] and _claude_runs(rig) == 1


@pytest.mark.parametrize("edited_at", ["2026-12-04T10:00:00Z", "2026-12-04T10:05:00Z"])
async def test_an_edit_delivered_after_the_label_but_made_before_it_is_ignored(
    edited_at: str, sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Review 22 L1: GitHub does not guarantee delivery order. An ``issues.edited`` whose
    ``updated_at`` is not later than the label's (GitHub's clock) cannot block the label-started
    flow; an edit made later still counts."""
    async with sm() as s:
        s.add(Repository(full_name="acme/shop", trigger_label="agent", installation_id=7))
        await s.commit()
    labeled = issue_payload("labeled")
    labeled["issue"]["updated_at"] = "2026-12-04T10:05:00Z"
    async with sm() as s:
        task = await handle_issue_labeled(s, labeled, settings=settings)
        assert task is not None
        await s.commit()
    await _edit(sm, settings, updated_at=edited_at)  # delivered after the label
    rig, v = _rig(), Validator()
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    # Earlier, or the same second as the label ("not later"): ignored.
    assert (await _state(sm, 1)).state is TaskState.READY_TO_START and rig.github.posted == []
    assert len(await _events(sm, 1, "intake.edit_ignored")) == 1
    later = issue_payload("edited", label=None)
    later["issue"]["updated_at"] = "2026-12-04T10:06:00Z"
    async with sm() as s:
        assert await handle_issue_edited(s, later, settings) is not None
        await s.commit()
    assert (await _state(sm, 1)).state is TaskState.VALIDATING_CONTEXT  # a later edit still counts


async def test_after_the_label_a_reply_to_the_questions_continues_to_the_developer(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig()
    v = Validator(INSUFFICIENT, SUFFICIENT)
    task_id = await _labelled(sm, settings)
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    assert (await _state(sm, task_id)).state is TaskState.WAITING_FOR_CONTEXT
    await _reply(sm, settings)
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    assert (await _state(sm, task_id)).state is TaskState.READY_TO_START
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    assert (await _state(sm, task_id)).state is TaskState.IMPLEMENTING
    assert len(rig.github.posted) == 1  # only the questions


async def test_after_an_edit_a_reply_that_makes_it_ready_blocks_with_the_comment_and_no_claude(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig()
    v = Validator(INSUFFICIENT, INSUFFICIENT, SUFFICIENT)
    task_id = await _labelled(sm, settings)
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED  # label → questions
    await _edit(sm, settings)  # the author edits instead of replying: the trigger is now the edit
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED  # still unclear → questions
    assert (await _state(sm, task_id)).state is TaskState.WAITING_FOR_CONTEXT
    await _reply(sm, settings)
    assert (await _run_next(sm, settings, rig, v)).outcome is Outcome.SUCCEEDED
    task = await _state(sm, task_id)
    assert task.state is TaskState.BLOCKED and rig.sandbox.workspaces == []
    assert len(rig.github.posted) == 3 and "an edit does not start" in rig.github.posted[-1]
    kinds = [c.kind for c in await dev._clarifications(sm, task_id)]
    assert kinds[-1] == "edit_relabel"


def test_edit_relabel_comment_setting() -> None:
    from pydantic import SecretStr

    s = Settings(_env_file=None, api_token=SecretStr("x"), edit_relabel_comment="Edited. {progress} Re-add {label}.")  # type: ignore[call-arg]
    assert s.edit_relabel_comment_template() == "Edited. {progress} Re-add {label}."
    for bad in ("{spent}", "{label.__class__}", "{0}", "{"):
        with pytest.raises(ValueError):
            Settings(_env_file=None, api_token=SecretStr("x"), edit_relabel_comment=bad)  # type: ignore[call-arg]


async def test_the_github_client_reads_a_branch_head_and_404_means_none() -> None:
    import httpx

    from tests.test_agent_readiness import _client

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        if path == "/repos/acme/shop/git/ref/heads/odin/issue-7":
            return httpx.Response(200, json={"ref": "refs/heads/odin/issue-7", "object": {"sha": dev.TIP}})
        if path == "/repos/acme/shop/git/ref/heads/odin/issue-8":
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(500)

    client = _client(handler)
    assert await client.branch_head("acme/shop", "odin/issue-7") == dev.TIP
    assert await client.branch_head("acme/shop", "odin/issue-8") is None
    with pytest.raises(httpx.HTTPStatusError):
        await client.branch_head("acme/shop", "odin/issue-9")
