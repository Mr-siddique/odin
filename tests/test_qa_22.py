"""QA probes for owner decision 22 (Odin never re-runs Claude Code by itself; ADR-0017 item 7).

Passing tests are regression tests; the findings (QA-22 F<n>) were strict xfails until fixed and
are now plain tests named after them. Fakes only (no Docker, network, Anthropic or GitHub),
reusing the developer test rig.
"""

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import tests.test_developer as dev
from odin.config import Settings
from odin.domain.states import TaskState
from odin.orchestrator.develop import OUTCOME_CHECKPOINT, run_development
from odin.sandbox.push import PushError
from odin.services.checkpoints import Checkpoint
from odin.worker import Outcome, claim_next, default_steps, run_claimed
from tests.conftest import strip_post_marker
from tests.test_developer import (
    FakeInstaller,
    FakePublisher,
    Script,
    _claim_and_run,
    _claude_runs,
    _events,
    _load,
    _relabel,
    _retry_now,
    _rig,
    _seed,
    _state,
    _with_publisher,
    _worker_deps,
)

sm = dev.sm  # the developer tests' file-backed SQLite fixture


async def _wait(cond: Any) -> None:
    for _ in range(300):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never met")


# --- 1. Claude Code never runs twice without a new label ---------------------------------------------


class GatedInstaller(FakeInstaller):
    """The first install waits for ``gate`` (a slow sandbox start), later ones do not."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.calls = 0

    async def install(self, ws: Any) -> str:
        self.calls += 1
        if self.calls == 1:
            await self.gate.wait()
        return await super().install(ws)


async def test_qa22_f1_a_worker_that_lost_its_lease_before_the_marker_does_not_launch_claude(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    installer = GatedInstaller()
    rig = _rig(installer=installer)
    rig = dataclasses.replace(rig, deps=dataclasses.replace(rig.deps, installer=installer))
    await _seed(sm)

    now = datetime.now(UTC)
    async with sm() as s:
        claim_a = await claim_next(s, worker_id="wA", states=set(default_steps()), now=now, lease_seconds=300)
    assert claim_a is not None
    worker_a = asyncio.create_task(run_claimed(sm, claim_a, default_steps(), _worker_deps(settings, rig), now))
    await _wait(lambda: installer.calls == 1)  # A is still starting its sandbox, no marker yet

    # A's lease expired (DB blip, GC pause, clock skew between hosts): B takes the task over.
    later = now + timedelta(minutes=10)
    async with sm() as s:
        claim_b = await claim_next(s, worker_id="wB", states=set(default_steps()), now=later, lease_seconds=300)
    assert claim_b is not None
    result_b = await run_claimed(sm, claim_b, default_steps(), _worker_deps(settings, rig), later)
    assert result_b.outcome is Outcome.SUCCEEDED and _claude_runs(rig) == 1

    installer.gate.set()  # A's sandbox is ready before its next heartbeat noticed the lost lease
    await worker_a
    assert _claude_runs(rig) == 1  # actual: 2 (A saved its marker and launched Claude Code)


async def test_qa22_f1_the_marker_is_refused_while_another_worker_holds_the_lease(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The task is unchanged (same version), but A's lease expired and B now holds it: A's marker is
    refused in the same transaction as its check, so A never launches Claude Code."""
    installer = GatedInstaller()
    rig = _rig(installer=installer)
    rig = dataclasses.replace(rig, deps=dataclasses.replace(rig.deps, installer=installer))
    task_id = await _seed(sm)
    now = datetime.now(UTC)
    async with sm() as s:
        claim_a = await claim_next(s, worker_id="wA", states=set(default_steps()), now=now, lease_seconds=300)
    assert claim_a is not None
    worker_a = asyncio.create_task(run_claimed(sm, claim_a, default_steps(), _worker_deps(settings, rig), now))
    await _wait(lambda: installer.calls == 1)
    async with sm() as s:  # B takes the expired lease over; it has not run anything yet
        claim_b = await claim_next(s, worker_id="wB", states=set(default_steps()),
                                   now=now + timedelta(minutes=10), lease_seconds=300)  # fmt: skip
    assert claim_b is not None and claim_b.version == claim_a.version
    installer.gate.set()
    assert (await worker_a).outcome is Outcome.LEASE_LOST
    assert _claude_runs(rig) == 0 and rig.sandbox.workspaces[0].destroyed == 1
    assert await _events(sm, task_id, "step.checkpoint") == []  # no marker written
    assert (await _state(sm, task_id)).lease_owner == "wB"


@pytest.mark.parametrize(
    "data",
    [
        {"end": "completed"},  # truncated / older format
        {"end": "failed", "pushed": None, "spent_usd": 0.1, "budget_usd": 1.0, "payload": {}, "push_rejected": None,
         "push_failed": "disk_full"},  # a value written by a newer worker (rolling deploy)
    ],
)  # fmt: skip
async def test_qa22_f2_an_unreadable_outcome_checkpoint_never_reruns_claude(
    data: dict[str, Any], sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig()
    task_id = await _seed(sm)
    async with sm() as s:
        task = await _load(s, task_id)
        await run_development(s, task, rig.github, rig.deps, settings, spent_usd=0.0, run_id="d1-test",
                              checkpoint=Checkpoint(OUTCOME_CHECKPOINT, data))  # fmt: skip
        await s.commit()
    assert _claude_runs(rig) == 0


async def test_qa22_f3_an_unsaved_outcome_never_reruns_and_the_comment_points_at_the_branch(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QA-22 F3, after review 22: the outcome checkpoint is saved after the push and is not
    required. If it cannot be saved and the comment then fails, the retry takes the 'interrupted'
    path, whose comment points at the branch instead of claiming that nothing was saved. Claude
    Code runs once and the work is pushed once."""
    import odin.worker.runner as runner

    real = runner._checkpoint_recorder
    tries = 0

    def flaky_recorder(*args: Any) -> Any:
        record = real(*args)

        async def maybe(name: str, data: Any) -> None:
            nonlocal tries
            if name == OUTCOME_CHECKPOINT:
                tries += 1
                raise RuntimeError("database connection reset")  # the DB keeps failing
            await record(name, data)

        return maybe

    monkeypatch.setattr(runner, "_checkpoint_recorder", flaky_recorder)
    timeout = Script(stream=dev._lines(dev.INIT), exit_code=None, timed_out=True, leftovers_exit=0)
    rig = dataclasses.replace(_rig(timeout), github=dev.FlakyCommentGitHub())
    task_id = await _seed(sm)
    assert (await _claim_and_run(sm, settings, rig)).outcome is Outcome.RETRY  # the comment POST failed
    assert tries == 1 and len(rig.publisher.calls) == 1  # pushed once; not required: one try
    await _retry_now(sm, task_id)
    assert (await _claim_and_run(sm, settings, rig)).outcome is Outcome.SUCCEEDED
    assert _claude_runs(rig) == 1 and len(rig.publisher.calls) == 1  # no re-run, no second push
    assert (await _state(sm, task_id)).state is TaskState.BLOCKED
    (body,) = rig.github.posted
    assert "No changes were saved" not in body
    assert "Any work that reached GitHub is on the branch `odin/issue-7`." in body


async def test_qa22_a_crash_during_the_push_blocks_without_a_rerun(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The worker process dies during the push (no outcome saved): the next claim sees the marker,
    comments 'interrupted', BLOCKS, never runs Claude Code again."""

    class Crash(BaseException):
        """The worker process dies (no cleanup of its lease)."""

    class CrashingPublisher(FakePublisher):
        async def publish(self, source: Any, bundle: Path, **kw: Any) -> Any:
            raise Crash

    rig = _with_publisher(_rig(), CrashingPublisher())
    task_id = await _seed(sm)
    with pytest.raises(Crash):
        await _claim_and_run(sm, settings, rig)
    later = datetime.now(UTC) + timedelta(hours=1)  # the dead worker's lease expired
    async with sm() as s:
        claim = await claim_next(s, worker_id="w2", states=set(default_steps()), now=later, lease_seconds=300)
    assert claim is not None
    result = await run_claimed(sm, claim, default_steps(), _worker_deps(settings, rig), later)
    assert result.outcome is Outcome.SUCCEEDED
    assert _claude_runs(rig) == 1
    assert (await _state(sm, task_id)).state is TaskState.BLOCKED
    (body,) = rig.github.posted
    assert "interrupted" in body


async def test_qa22_a_shutdown_during_the_push_lets_it_finish_and_the_next_claim_only_moves_on(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Review 22: the push is shielded from the shutdown's cancellation. It finishes, its outcome is
    checkpointed, and the next claim moves the task on without a second push or Claude Code run."""

    class SlowPublisher(FakePublisher):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def publish(self, source: Any, bundle: Path, **kw: Any) -> Any:
            self.entered.set()
            await self.release.wait()
            return await super().publish(source, bundle, **kw)

    pub = SlowPublisher()
    rig = _with_publisher(_rig(), pub)
    task_id = await _seed(sm)
    run = asyncio.create_task(_claim_and_run(sm, settings, rig))
    await asyncio.wait_for(pub.entered.wait(), 5)
    run.cancel()  # the worker shuts down mid-push
    await asyncio.sleep(0.05)
    assert not run.done()  # waiting for the push in flight
    pub.release.set()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert len(pub.calls) == 1 and rig.github.branches == {"odin/issue-7": dev.TIP}
    assert (await _claim_and_run(sm, settings, rig)).outcome is Outcome.SUCCEEDED
    assert _claude_runs(rig) == 1 and len(rig.sandbox.workspaces) == 1 and len(pub.calls) == 1
    task = await _state(sm, task_id)
    assert task.state is TaskState.QA_IN_PROGRESS and task.head_sha == dev.TIP
    assert rig.github.posted == []


async def test_qa22_a_permanent_push_error_comments_once_and_blocks(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    class Moved(FakePublisher):
        async def publish(self, source: Any, bundle: Path, **kw: Any) -> Any:
            self.calls.append(kw)
            raise PushError("odin/issue-7 was changed by someone else since the run started", transient=False)

    rig = _with_publisher(_rig(), Moved())
    task_id = await _seed(sm)
    assert (await _claim_and_run(sm, settings, rig)).outcome is Outcome.SUCCEEDED
    task = await _state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.attempts == 0 and task.branch_name is None
    assert _claude_runs(rig) == 1 and len(rig.publisher.calls) == 1
    (body,) = rig.github.posted
    assert "could not be pushed" in body and "changed by someone else" not in body  # fixed phrase only
    (ev,) = await _events(sm, task_id, "developer.failed")
    assert ev.payload["failure"] == "push_error"


async def test_qa22_custom_failed_template_spend_and_one_clarification(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    settings = settings.model_copy(update={"developer_failed_comment": "X {reason} | {spent}/{budget} | {label}"})
    rig = _rig(Script(stream=dev._lines(dev.INIT, dev.API_ERROR), exit_code=1, usage=[dev._usage(1, 0.25)]))
    task_id = await _seed(sm)
    assert (await _claim_and_run(sm, settings, rig)).outcome is Outcome.SUCCEEDED
    (body,) = rig.github.posted
    assert strip_post_marker(body).endswith(
        "X the developer agent (Claude Code) ended with an error | 0.25/1.00 | `agent`"
    )
    clar = await dev._clarifications(sm, task_id)
    assert [c.kind for c in clar] == ["developer_failed"]
    assert [e.payload["seq"] for e in await _events(sm, task_id, "agent.usage")] == [1]  # spend recorded once


async def test_qa22_relabel_after_an_interrupted_run_runs_claude_exactly_once_more(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(Script(block=asyncio.Event()))
    task_id = await _seed(sm)
    run = asyncio.create_task(_claim_and_run(sm, settings, rig))
    await _wait(lambda: rig.sandbox.workspaces and rig.sandbox.workspaces[0].started.is_set())
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    rig.script.block = None
    assert (await _claim_and_run(sm, settings, rig)).outcome is Outcome.SUCCEEDED  # interrupted → BLOCKED
    assert (await _state(sm, task_id)).state is TaskState.BLOCKED
    # Nothing claims it again by itself.
    async with sm() as s:
        assert await claim_next(s, worker_id="w9", states=set(default_steps()), now=datetime.now(UTC),
                                lease_seconds=300) is None  # fmt: skip
    await _relabel(sm, task_id)
    assert (await _claim_and_run(sm, settings, rig)).outcome is Outcome.SUCCEEDED
    assert _claude_runs(rig) == 2 and (await _state(sm, task_id)).state is TaskState.QA_IN_PROGRESS


# --- Settings -----------------------------------------------------------------------------------------


def test_qa22_settings_are_documented_and_templates_validated() -> None:
    env = Path(__file__).resolve().parents[1] / ".env.example"
    assert "ODIN_DEVELOPER_FAILED_COMMENT=" in env.read_text()
    for bad in ("{oops}", "{reason.__class__}", "{0}", "{"):
        with pytest.raises(ValidationError):
            Settings(developer_failed_comment=bad, api_token=SecretStr("x"))
