# ruff: noqa: ASYNC109
"""Chunk 9: the PR step (APPROVED -> PR_CREATED, ADR-0020, product decisions 25, 28, 29) and spec §16
scenarios A and F.

Fakes only (no Docker, network, Anthropic or GitHub): the loop fakes of ``tests.test_qa_loop`` and
``tests.conftest.FakeGitHub``'s fake pull request API. File-backed SQLite with NullPool.
"""

import ast
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import odin.orchestrator.pr as pr_module
import tests.test_agent_readiness as ar
import tests.test_developer as dev
import tests.test_qa_loop as ql
from odin.agents.claude_code import system_prompt
from odin.config import Settings
from odin.db.models import Approval, Clarification, Finding, Repository, Task, TaskEvent
from odin.domain.gates import ApprovalKind, GateDecision
from odin.domain.pr import MAX_TITLE_CHARS, render_title
from odin.domain.qa import CheckRun, PriorFinding
from odin.domain.states import TaskState
from odin.github.client import since_param
from odin.github.writes import PullRequestRefused, open_pull_request, post_marker
from odin.main import create_app
from odin.orchestrator.context import run_context_validation, sanitize_question
from odin.orchestrator.develop import DeveloperDeps
from odin.orchestrator.pr import PR_CHECKS_CHECKPOINT, FinalChecks, run_pr
from odin.orchestrator.pr_body import TRUNCATED_NOTE, ChangedFile, PrBodyInputs, parse_name_status, render_body
from odin.sandbox.protocols import ExecResult, WorkspaceSpec
from odin.services.checkpoints import Checkpoint
from odin.services.tasks import TaskSuperseded
from odin.worker import WorkerDeps, claim_next, default_steps, run_claimed
from tests.conftest import FakeGitHub, issue_payload, send_webhook, strip_post_marker
from tests.test_intake_and_context import SUFFICIENT, ScriptedValidator

HEAD = ql.HEAD
TIP2 = ql.TIP2
TEST_CMD = ql.TEST_CMD
BRANCH = "odin/issue-7"
DIFF = "M\tsrc/cart.py\nA\ttests/test_cart.py\n"


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async for maker in dev.sm.__wrapped__(tmp_path):  # type: ignore[attr-defined]
        yield maker


# --- fakes ----------------------------------------------------------------------------------------------


class PrWorkspace(ql.LoopWorkspace):
    """The PR step's sandbox: answers ``git diff --name-status`` and can run a hook on a check."""

    diff = DIFF
    on_check: Callable[[], Awaitable[None]] | None = None

    async def exec(self, command: str, *, timeout: float | None = None) -> ExecResult:
        if "diff --no-color --no-renames --name-status" in command:
            self.commands.append((command, timeout))
            return ExecResult(command, 0, self.diff, "", False, False, 0.1, False)
        if command == TEST_CMD and self.on_check is not None:
            await self.on_check()
        return await super().exec(command, timeout=timeout)


class PrSandbox(ql.LoopSandbox):
    def __init__(self, scripts: Any) -> None:
        super().__init__(scripts)
        self.specs: list[WorkspaceSpec] = []
        self.on_check: Callable[[], Awaitable[None]] | None = None

    async def create(self, spec: WorkspaceSpec) -> PrWorkspace:
        self.specs.append(spec)
        script = self.scripts[min(len(self.workspaces), len(self.scripts) - 1)]
        ws = PrWorkspace(spec, script)
        ws.on_check = self.on_check
        self.workspaces.append(ws)
        return ws


def _rig(*scripts: ql.LoopScript, github: FakeGitHub | None = None, head: str | None = HEAD) -> ql.LoopRig:
    base = ql._rig(*(scripts or (ql.LoopScript(head=HEAD),)))
    sandbox = PrSandbox(scripts or (ql.LoopScript(head=HEAD),))
    gh = github or base.github
    base.publisher.branches = gh.branches
    if head is not None:
        gh.branches[BRANCH] = head
    deps = DeveloperDeps(sandbox=sandbox, installer=base.installer, publisher=base.publisher,
                         clone_source=base.deps.clone_source)  # type: ignore[arg-type]  # fmt: skip
    return ql.LoopRig(sandbox, base.publisher, deps, gh, base.installer)  # type: ignore[arg-type]


QA_REPORT = {
    "odin_checks": [{"name": "tests", "command": TEST_CMD, "passed": True, "exit_code": 0, "timed_out": False,
                     "output_tail": "3 passed"}],
    "qa": {"decision": "approve", "checks": [{"name": "pytest", "command": "pytest", "passed": True}],
           "gaps": ["no test for an empty cart"], "findings": []},
}  # fmt: skip
REVIEW_REPORT = {"review": {"decision": "approve", "checks": [], "gaps": [], "findings": []}}


async def _seed_approved(
    sm: async_sessionmaker[AsyncSession], *, qa_sha: str = HEAD, review_sha: str = HEAD, open_finding: bool = False,
    summary: str = "Fixed the total for empty carts.\nAdded a regression test.", **cols: Any,
) -> int:  # fmt: skip
    defaults: dict[str, Any] = {"branch_name": BRANCH, "head_sha": HEAD, "requirements_version": 2,
                                "fix_iterations": 1}  # fmt: skip
    unvalidated = cols.pop("validated_requirements", "keep") is None
    task_id = await dev._seed(sm, state=TaskState.APPROVED, **(defaults | cols))
    async with sm() as s:
        qa = Approval(task_id=task_id, kind=ApprovalKind.QA, commit_sha=qa_sha, approved=True, requirements_version=2,
                      report=QA_REPORT)  # fmt: skip
        review = Approval(task_id=task_id, kind=ApprovalKind.REVIEW, commit_sha=review_sha, approved=True,
                          requirements_version=2, report=REVIEW_REPORT)  # fmt: skip
        s.add_all([qa, review])
        await s.flush()
        s.add(Finding(task_id=task_id, approval_id=review.id, key="review-nit", severity="non_blocking",
                      category="style", description="Name the helper more clearly", file="src/cart.py", line=3,
                      evidence="src/cart.py:3", rationale="Readability.", blocking=False, status="info"))  # fmt: skip
        if open_finding:
            s.add(Finding(task_id=task_id, approval_id=qa.id, key="f9", severity="blocking", category="bug",
                          description="still broken", evidence="x", rationale="y", blocking=True,
                          status="open"))  # fmt: skip
        s.add(TaskEvent(task_id=task_id, kind="developer.completed", payload={"summary": summary}))
        if unvalidated:
            (await dev._load(s, task_id)).validated_requirements = None
        for role, cost in (("context_validator", 0.05), ("developer", 0.40), ("qa", 0.10), ("reviewer", 0.20)):
            s.add(TaskEvent(task_id=task_id, kind="agent.usage", payload={"role": role, "model": "claude-sonnet-5-5",
                                                                          "cost_usd": cost}))  # fmt: skip
        await s.commit()
    return task_id


async def _pr(
    sm: async_sessionmaker[AsyncSession], task_id: int, rig: ql.LoopRig, settings: Settings, *,
    checkpoint: Checkpoint | None = None, spent: float = 0.75,
) -> None:  # fmt: skip
    async with sm() as s:
        task = await dev._load(s, task_id)
        await s.commit()
        await run_pr(s, task, rig.github, rig.deps, settings, spent_usd=spent, run_id="p1-test", checkpoint=checkpoint)
        await s.commit()


rows = ql._rows


# --- the happy path ------------------------------------------------------------------------------------


async def test_approved_task_gets_a_ready_pr_after_odins_final_checks(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig()
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)

    task = await dev._state(sm, task_id)
    assert task.state is TaskState.PR_CREATED
    (pull,) = rig.github.pulls
    assert (pull["head"], pull["base"], pull["draft"], pull["title"]) == (BRANCH, "main", False, "Fix the cart")
    assert rig.github.pr_creates == 1
    assert (task.pr_number, task.pr_url) == (100, "https://gh/acme/shop/pull/100")
    # Odin's final checks: a fresh sandbox without an LLM gateway (zero tokens), no agent.
    (spec,) = rig.sandbox.specs
    assert spec.llm_budget_usd is None and spec.run_id == "p1-test"
    ws = rig.ws
    commands = [c for c, _ in ws.commands]
    assert TEST_CMD in commands and not ws.claude_ran and ws.destroyed == 1 and ws.exported == 0
    # The issue gets one comment linking the PR, with its decision-28 marker.
    (comment,) = rig.github.posted
    assert "#100" in comment and f"`{HEAD}`" in comment and "does not merge" in comment
    assert comment.endswith(post_marker(task_id, 0, "pr_created"))  # seeded without transitions: scope 0
    (clar,) = await rows(sm, Clarification, task_id)
    assert clar.kind == "pr_created"
    (event,) = await dev._events(sm, task_id, "pr.opened")
    assert event.payload["adopted"] is False and event.payload["pr_head_sha"] == HEAD
    assert event.payload["gate"] == {"allowed": True, "reasons": [], "head_sha": HEAD}
    assert event.payload["cost"]["by_role"]["developer"] == 0.4
    # The body (spec §9).
    body = pull["body"]
    parts = (
        "Closes #7", "Fixed the total for empty carts.", "Added a regression test.", "Fix the total",
        "modified: `src/cart.py`", "added: `tests/test_cart.py`", f"`tests` (`{TEST_CMD}`): passed",
        "approved commit", "1 fix round", "no test for an empty cart", "review `review-nit`",
        "$0.75 of this task's $1.00 budget", "`developer`: $0.40",
    )  # fmt: skip
    for part in parts:
        assert part in body, (part, body)


async def test_the_issue_keyword_and_templates_are_settings(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    settings = settings.model_copy(update={"pr_issue_keyword": "Refs", "pr_title_template": "Odin: {title} ({number})",
                                           "pr_body_template": "{link}\n\n{cost}",
                                           "pr_created_comment": "PR {link} for {sha}."})  # fmt: skip
    rig = _rig()
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    (pull,) = rig.github.pulls
    assert pull["title"] == "Odin: Fix the cart (7)"
    assert pull["body"].startswith("Refs #7\n\nOdin's agents spent $0.75") and "Closes" not in pull["body"]
    assert strip_post_marker(rig.github.posted[0]).endswith(f"PR #100 for `{HEAD}`.")


def test_pr_settings_validate_templates() -> None:
    for field, bad in (("pr_title_template", "{body}"), ("pr_body_template", "{secret}"),
                       ("pr_created_comment", "{label}"), ("pr_checks_failed_comment", "{reasons}"),
                       ("pr_gate_refused_comment", "{checks}")):  # fmt: skip
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: bad})  # type: ignore[call-arg, arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, pr_issue_keyword="Mentions")  # type: ignore[call-arg, arg-type]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, pr_body_max_chars=70_000)  # type: ignore[call-arg]


# --- refusals: no PR ------------------------------------------------------------------------------------


async def test_live_head_mismatch_blocks_before_any_sandbox(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(head=TIP2)  # someone pushed to the branch after the approvals
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    assert rig.sandbox.specs == [] and rig.github.pulls == [] and rig.github.pr_creates == 0
    (body,) = rig.github.posted
    assert "only opens a pull request for the approved commit" in body
    (event,) = await dev._events(sm, task_id, "pr.failed")
    assert event.payload["found_sha"] == TIP2 and event.payload["failure"] == "pr_branch_moved"


async def test_deleted_branch_blocks(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    rig = _rig(head=None)
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED and rig.github.pulls == []


async def test_sandbox_head_mismatch_blocks(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    rig = _rig(ql.LoopScript(head=TIP2))  # moved between the live read and the clone
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    assert TEST_CMD not in [c for c, _ in rig.ws.commands] and rig.github.pulls == []


async def test_final_check_failure_blocks_without_a_pr_or_a_fix_round(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(ql.LoopScript(head=HEAD, check_exit={TEST_CMD: 1}, check_output="1 failed"))
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.fix_iterations == 1
    assert rig.github.pulls == [] and rig.github.pr_creates == 0
    (body,) = rig.github.posted
    assert "final run of the checks failed" in body and "`tests`" in body and "flaky" in body
    (event,) = await dev._events(sm, task_id, "pr.checks_failed")
    assert event.payload["checks"][0]["output_tail"] == "1 failed"


async def test_invalid_operator_checks_block(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    rig = _rig(ql.LoopScript(head=HEAD))
    task_id = await _seed_approved(sm)
    async with sm() as s:
        task = await dev._load(s, task_id)
        task.repository.checks = {"install": "make deps"}  # reserved name: invalid
        await s.commit()
    await _pr(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED and rig.github.pulls == []
    assert "check commands configured for this repository" in rig.github.posted[0]


@pytest.mark.parametrize(
    ("seed", "reason"),
    [
        ({"review_sha": TIP2}, "review approval is stale"),
        ({"open_finding": True}, "1 blocking finding(s) unresolved"),
        ({"validated_requirements": None}, "context validation has not passed"),
    ],
)
async def test_gate_refusal_blocks_with_the_reasons_and_no_pr(
    sm: async_sessionmaker[AsyncSession], settings: Settings, seed: dict[str, Any], reason: str
) -> None:
    rig = _rig()
    task_id = await _seed_approved(sm, **seed)
    await _pr(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    assert rig.github.pulls == [] and rig.github.pr_creates == 0
    (body,) = rig.github.posted
    assert "approval gate refused" in body and reason in body
    (event,) = await dev._events(sm, task_id, "pr.gate_refused")
    assert event.payload["allowed"] is False and any(reason in r for r in event.payload["reasons"])


async def test_every_pr_path_calls_the_gate_and_honours_a_refusal(
    sm: async_sessionmaker[AsyncSession], settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G2: with the stored records allowing, a gate that refuses still stops the PR (the step decides
    on the gate's answer, not on its own reading); and the gate gets the live head."""
    seen: list[str | None] = []

    async def refusing(session: AsyncSession, task: Task, *, head_sha: str | None) -> GateDecision:
        seen.append(head_sha)
        return GateDecision(allowed=False, reasons=["spy says no"])

    monkeypatch.setattr(pr_module, "pr_gate", refusing)
    rig = _rig()
    rig.github.pulls.append({"repo": "acme/shop", "number": 50, "head": BRANCH, "base": "main", "title": "t",
                             "body": "b", "state": "open", "draft": False})  # fmt: skip
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    assert seen == [HEAD]
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.pr_number is None  # not even the existing PR is adopted
    assert rig.github.pr_creates == 0 and rig.github.pr_closes == [50]  # Odin's open PR is closed (ADR-0020)


async def test_open_pull_request_refuses_a_gate_that_does_not_allow() -> None:
    gh = FakeGitHub()
    with pytest.raises(PullRequestRefused, match="stale"):
        await open_pull_request(gh, "acme/shop", head=BRANCH, base="main", title="t", body="b",
                                gate=GateDecision(allowed=False, reasons=["QA approval is stale"]),
                                own=lambda pull: True)  # fmt: skip
    assert gh.pr_creates == 0 and gh.pulls == []


def test_g2_no_code_path_creates_a_pr_without_the_gate() -> None:
    """Static: ``create_pull_request`` is called only by ``github.writes.open_pull_request`` (which
    takes the gate decision and refuses unless it allows), and that only by the PR step, right after
    ``pr_gate`` in the same function."""
    src = Path(__file__).resolve().parents[1] / "src" / "odin"
    callers: dict[str, list[str]] = {"create_pull_request": [], "open_pull_request": []}
    gate_before_open: list[bool] = []
    for path in src.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
            names = [c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "") for c in calls]
            for name in callers:
                if name in names:
                    callers[name].append(f"{path.relative_to(src)}:{fn.name}")
            if "open_pull_request" in names:
                gate_before_open.append("GateDecision" in ast.unparse(fn) or "gate" in ast.unparse(fn.args))
    assert callers["create_pull_request"] == ["github/writes.py:open_pull_request"]
    assert callers["open_pull_request"] == ["orchestrator/pr.py:_open"]
    assert all(gate_before_open)
    run_src = ast.unparse(next(n for n in ast.walk(ast.parse((src / "orchestrator/pr.py").read_text()))
                               if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_pr"))  # fmt: skip
    assert run_src.index("pr_gate(") < run_src.index("_open(")
    assert "if not gate.allowed" in run_src


# --- idempotent PR creation (decision 28) -------------------------------------------------------------


async def test_an_existing_open_pr_is_adopted_not_duplicated(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig()
    rig.github.pulls.append({"repo": "acme/shop", "number": 42, "head": BRANCH, "base": "main", "title": "old",
                             "body": "earlier attempt", "state": "open", "draft": False})  # fmt: skip
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.PR_CREATED and task.pr_number == 42
    assert rig.github.pr_creates == 0 and len(rig.github.pulls) == 1
    (event,) = await dev._events(sm, task_id, "pr.adopted")
    assert event.payload["adopted"] is True
    assert "#42" in rig.github.posted[0]


class RaceGitHub(FakeGitHub):
    """Another attempt opened the PR between Odin's look and its create: GitHub answers 422."""

    async def find_open_pull_request(self, repo_full_name: str, *, head: str, base: str) -> Any:
        if self.pr_creates == 0:
            self.pulls.append({"repo": repo_full_name, "number": 77, "head": head, "base": base, "title": "x",
                               "body": "y", "state": "open", "draft": False})  # fmt: skip
            return None
        return await super().find_open_pull_request(repo_full_name, head=head, base=base)


async def test_422_already_exists_is_looked_up_and_adopted(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(github=RaceGitHub())
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.PR_CREATED and task.pr_number == 77 and len(rig.github.pulls) == 1


class AmbiguousCreate(FakeGitHub):
    """GitHub created the PR, but the response was lost. ``hide``: the next lookup misses it."""

    def __init__(self, error: Exception, hide: bool = False) -> None:
        super().__init__()
        self.error, self.hide, self.hidden = error, hide, False

    async def create_pull_request(self, repo_full_name: str, **kw: Any) -> Any:
        pull = await super().create_pull_request(repo_full_name, **kw)
        if self.pr_creates == 1:
            self.hidden = self.hide
            raise self.error
        return pull

    async def find_open_pull_request(self, repo_full_name: str, *, head: str, base: str) -> Any:
        if self.hidden:
            self.hidden = False
            return None
        return await super().find_open_pull_request(repo_full_name, head=head, base=base)


def _http(status: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.github.com/repos/acme/shop/pulls")
    return httpx.HTTPStatusError(str(status), request=req, response=httpx.Response(status, request=req))


@pytest.mark.parametrize("error", [httpx.ReadTimeout("lost"), _http(502), ValueError("unreadable response")])
async def test_ambiguous_create_failure_looks_up_and_never_creates_twice(
    sm: async_sessionmaker[AsyncSession], settings: Settings, error: Exception
) -> None:
    rig = _rig(github=AmbiguousCreate(error))
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.PR_CREATED and task.pr_number == 100
    assert rig.github.pr_creates == 1 and len(rig.github.pulls) == 1


async def test_ambiguous_failure_not_yet_visible_is_retried_and_adopted_without_a_second_sandbox(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The lookup after the failure misses the new PR: the error goes up (transient: the worker
    retries); the retry resumes from the checks checkpoint and adopts the PR."""
    rig = _rig(github=AmbiguousCreate(httpx.ReadTimeout("lost"), hide=True))
    task_id = await _seed_approved(sm)
    with pytest.raises(httpx.ReadTimeout):
        await _pr(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.APPROVED
    final = FinalChecks("ran", HEAD, (CheckRun("tests", TEST_CMD, 0, False, "ok"),), (ChangedFile("M", "a.py"),))
    await _pr(sm, task_id, rig, settings, checkpoint=Checkpoint(PR_CHECKS_CHECKPOINT, final.as_dict()))
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.PR_CREATED and task.pr_number == 100
    assert rig.github.pr_creates == 1 and len(rig.sandbox.specs) == 1
    assert [e.kind for e in await dev._events(sm, task_id) if e.kind.startswith("pr.")] == ["pr.adopted"]


async def test_a_permanent_create_error_is_raised_without_a_lookup_loop(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    class Forbidden(FakeGitHub):
        async def create_pull_request(self, repo_full_name: str, **kw: Any) -> Any:
            self.pr_creates += 1
            raise _http(403)

    rig = _rig(github=Forbidden())
    task_id = await _seed_approved(sm)
    with pytest.raises(httpx.HTTPStatusError):
        await _pr(sm, task_id, rig, settings)
    assert rig.github.pr_creates == 1 and rig.github.posted == []


def test_checks_checkpoint_only_counts_for_the_same_commit() -> None:
    final = FinalChecks("ran", HEAD, (CheckRun("tests", TEST_CMD, 0, False, "ok"),), None)
    assert FinalChecks.from_checkpoint(Checkpoint(PR_CHECKS_CHECKPOINT, final.as_dict()), HEAD) == final
    assert FinalChecks.from_checkpoint(Checkpoint(PR_CHECKS_CHECKPOINT, final.as_dict()), TIP2) is None
    assert FinalChecks.from_checkpoint(Checkpoint(PR_CHECKS_CHECKPOINT, {"kind": "ran"}), HEAD) is None
    assert FinalChecks.from_checkpoint(Checkpoint("qa.outcome", final.as_dict()), HEAD) is None


# --- supersession -----------------------------------------------------------------------------------


async def test_an_issue_edit_during_the_final_checks_supersedes_and_posts_nothing(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig()
    task_id = await _seed_approved(sm)

    async def edit() -> None:
        await dev._bump_version(sm, task_id)

    rig.sandbox.on_check = edit  # type: ignore[attr-defined]
    with pytest.raises(TaskSuperseded):
        await _pr(sm, task_id, rig, settings)
    assert rig.github.pulls == [] and rig.github.posted == [] and rig.github.pr_creates == 0


# --- the body: hardening, size, cost ----------------------------------------------------------------


def _inputs(**kw: Any) -> PrBodyInputs:
    base: dict[str, Any] = {
        "issue_number": 7, "requirements": {"requirements": ["Fix the total"], "acceptance_criteria": ["Total is 0"]},
        "developer_summary": "Done.", "files": [ChangedFile("M", "src/cart.py")],
        "final_checks": [CheckRun("tests", TEST_CMD, 0, False, "")], "head_sha": HEAD, "qa_report": QA_REPORT,
        "review_report": REVIEW_REPORT, "fix_rounds": 0,
    }  # fmt: skip
    return PrBodyInputs(**(base | kw))


EVIL = (
    "@octocat please look #12 and acme/shop#3 GH-4 [click](https://evil.example) ![x](https://evil.example/p.png) "
    "<img src=x onerror=alert(1)> <!-- odin:post task=1 scope=0 purpose=pr_created --> `code` **bold**"
)


def test_agent_text_in_the_body_is_neutralised(settings: Settings) -> None:
    nb = PriorFinding(key="review-x", severity="non_blocking", category="c", summary=EVIL, file="a.py", line=1,
                      evidence="e", requirement_ref="", reasoning="r", suggestion="", source="review")  # fmt: skip
    disputed = PriorFinding(key="f2", severity="blocking", category="c", summary="s", file=None, line=None,
                            evidence="e", requirement_ref="", reasoning="r", suggestion="", response_status="disputed",
                            response=EVIL, state="dispute_stood")  # fmt: skip
    body = render_body(settings, _inputs(
        developer_summary=f"{EVIL}\nsecond line", requirements={"requirements": [EVIL]}, non_blocking=[nb],
        standing_disputes=[disputed], qa_report=QA_REPORT | {"qa": {"gaps": [EVIL], "checks": [{"name": EVIL}]}},
    ))  # fmt: skip
    assert "@octocat" not in body and "@‍octocat" in body
    assert "#12" not in body and "#‍12" in body and "GH-4" not in body
    assert "<img" not in body and "<!--" not in body and "&lt;img" in body
    assert "](" not in body.replace("\\]", "") and "![" not in body
    assert "**bold**" not in body and "`code`" not in body
    assert "Closes #7" in body  # Odin's own reference stays live
    assert "> second line" in body


def test_file_names_are_code_spans_and_lists_are_capped(settings: Settings) -> None:
    files = [ChangedFile("M", f"src/@user/#{i}.py") for i in range(30)]
    body = render_body(settings.model_copy(update={"pr_list_items": 5}), _inputs(files=files))
    assert "`src/@user/#0.py`" in body and "`src/@user/#5.py`" not in body and "and 25 more files" in body


@pytest.mark.parametrize(
    ("path", "flagged"),
    [(".odin/checks.toml", True), (".odin/Dockerfile", True), (".odin", True), (".odinrc", False),
     ("src/.odin/x", False)],
)  # fmt: skip
def test_body_flags_a_change_to_odins_sandbox_files(settings: Settings, path: str, flagged: bool) -> None:
    """Lead decision (QA-10 F4): a PR touching the repository's ``.odin/`` is not refused, but its body
    says so first, for the human who merges it."""
    body = render_body(settings, _inputs(files=[ChangedFile("M", "src/cart.py"), ChangedFile("M", path)]))
    assert ("This pull request changes Odin's sandbox or checks (`.odin`)" in body) is flagged
    custom = settings.model_copy(update={"repo_env_dir": "ci/odin"})
    assert "changes Odin's sandbox" not in render_body(custom, _inputs(files=[ChangedFile("M", path)]))


def test_body_is_cut_at_a_line_under_the_cap(settings: Settings) -> None:
    files = [ChangedFile("A", "x" * 250 + str(i)) for i in range(200)]
    capped = settings.model_copy(update={"pr_list_items": 200, "pr_body_max_chars": 5000})
    body = render_body(capped, _inputs(files=files))
    assert len(body) <= 5000 and body.endswith(TRUNCATED_NOTE)
    assert all(line.count("`") % 2 == 0 for line in body.splitlines())  # no code span cut in half


def test_summary_is_capped(settings: Settings) -> None:
    body = render_body(settings.model_copy(update={"pr_summary_max_chars": 200}),
                       _inputs(developer_summary="word " * 500))  # fmt: skip
    summary = body.split("## Summary and approach\n\n", 1)[1].split("\n\n## ", 1)[0]
    assert len(summary) < 300


def test_cost_section_lists_the_total_and_each_role(settings: Settings) -> None:
    body = render_body(settings, _inputs(spent_usd=1.234, budget_usd=5.0,
                                         spend_by_role={"developer": 1.0, "qa": 0.234}))  # fmt: skip
    assert "spent $1.23 of this task's $5.00 budget" in body
    assert "- `developer`: $1.00" in body and "- `qa`: $0.23" in body


def test_unreadable_diff_and_empty_summary_have_honest_text(settings: Settings) -> None:
    body = render_body(settings, _inputs(files=None, developer_summary=""))
    assert "could not read the list of changed files" in body and "left no summary" in body


def test_name_status_parsing_skips_garbage() -> None:
    assert parse_name_status("M\ta.py\nA\tb c.py\nbogus\nX\tz\n\t\nD\t\"q\\tq\"\n") == [
        ChangedFile("M", "a.py"), ChangedFile("A", "b c.py"), ChangedFile("D", '"q\\tq"'),
    ]  # fmt: skip


def test_title_is_plain_and_capped() -> None:
    assert render_title("{title}", issue_title="Fix #12 for @bob\nnow‮", number=7) == "Fix #‍12 for @‍bob now"
    assert render_title("{title}", issue_title="  ", number=7) == "Issue 7"
    assert len(render_title("{title}", issue_title="x" * 1000, number=7)) == MAX_TITLE_CHARS


# --- through the worker -------------------------------------------------------------------------------


async def _run_worker(sm: async_sessionmaker[AsyncSession], settings: Settings, deps: WorkerDeps) -> Any:
    now = datetime.now(UTC)
    async with sm() as s:
        claim = await claim_next(s, worker_id="w1", states=set(TaskState), now=now, lease_seconds=300)
    assert claim is not None
    return await run_claimed(sm, claim, default_steps(), deps, now)


async def test_worker_runs_the_pr_step_for_approved_tasks(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig()
    task_id = await _seed_approved(sm)
    await _run_worker(sm, settings, dev._worker_deps(settings, rig))  # type: ignore[arg-type]
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.PR_CREATED and rig.sandbox.specs[0].run_id.startswith("p")
    # Nothing more to do: PR_CREATED is terminal and never claimed again (decision 8).
    async with sm() as s:
        assert await claim_next(s, worker_id="w1", states=set(default_steps()), now=datetime.now(UTC),
                                lease_seconds=300) is None  # fmt: skip


async def test_scenario_a_sufficient_context_end_to_end(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Spec §16 A: the label -> context validated -> implementation -> QA and review approve the same
    commit -> Odin's final checks -> a PR, ready for review, linking the issue."""
    async with sm() as s:
        s.add(Repository(full_name="acme/shop", trigger_label="agent", installation_id=7))
        await s.commit()
    app = create_app(settings=settings, sessionmaker=sm)
    async with app.router.lifespan_context(app), AsyncClient(transport=ASGITransport(app=app),
                                                             base_url="http://test") as client:  # fmt: skip
        assert (await send_webhook(client, "issues", issue_payload("labeled"), "a1")).status_code == 202
    tip = dev.TIP
    rig = _rig(
        ql.LoopScript(resumed=False),  # the developer run
        ql.LoopScript(head=tip, report=ql.raw(ql.report(sha=tip))),  # QA approves
        ql.LoopScript(head=tip, review=json.dumps({"commit_sha": tip, "checks": [], "decision": "approve",
                                                   "findings": [], "gaps": [], "environment_problems": []}).encode()),
        ql.LoopScript(head=tip),  # Odin's final checks
        head=None,
    )  # fmt: skip

    async def resolve(session: AsyncSession, repo: Repository) -> FakeGitHub:
        return rig.github  # type: ignore[no-any-return]

    deps = WorkerDeps(settings=settings, github=resolve, context_validator=ScriptedValidator(SUFFICIENT),
                      developer=rig.deps)  # fmt: skip
    states = []
    for _ in range(6):
        await _run_worker(sm, settings, deps)
        async with sm() as s:
            states.append((await s.execute(select(Task.state))).scalar_one())
    assert states == [TaskState.READY_TO_START, TaskState.IMPLEMENTING, TaskState.QA_IN_PROGRESS,
                      TaskState.REVIEW_IN_PROGRESS, TaskState.APPROVED, TaskState.PR_CREATED]  # fmt: skip
    async with sm() as s:
        task = (await s.execute(select(Task))).scalar_one()
    approvals = await rows(sm, Approval, task.id)
    assert [(a.kind, a.commit_sha, a.approved) for a in approvals] == [
        (ApprovalKind.QA, tip, True), (ApprovalKind.REVIEW, tip, True)
    ]  # fmt: skip
    (pull,) = rig.github.pulls
    assert pull["draft"] is False and pull["head"] == BRANCH and "Closes #7" in pull["body"]
    assert task.pr_number == pull["number"] and rig.github.pr_creates == 1
    assert "cart icon shows item count" in pull["body"]  # the validated requirements
    (comment,) = rig.github.posted
    assert f"#{pull['number']}" in comment


async def test_scenario_f_round_limit_blocks_without_a_pr(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Spec §16 F: the agents reach the fix-round limit -> Odin stops (BLOCKED), the unresolved
    findings and history stay recorded, and no PR is created (none is ever attempted)."""
    rig = _rig(ql.LoopScript(head=HEAD, report=ql.raw(ql.report(decision="changes_requested",
                                                                findings=[ql.finding()]))))  # fmt: skip
    task_id = await ql._seed_qa(sm, fix_iterations=3)
    await ql._qa(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.pr_number is None
    (f1,) = await rows(sm, Finding, task_id)
    assert (f1.key, f1.status) == ("f1", "open")
    assert [e.kind for e in await dev._events(sm, task_id) if e.kind.startswith("qa.")] == ["qa.round_limit"]
    assert rig.github.pulls == [] and rig.github.pr_creates == 0
    # BLOCKED has no step: nothing more runs (no PR) until a maintainer re-triggers.
    async with sm() as s:
        assert await claim_next(s, worker_id="w1", states=set(default_steps()), now=datetime.now(UTC),
                                lease_seconds=300) is None  # fmt: skip


# --- ADR-0020 invariant: an open Odin PR exists only while its task is PR_CREATED (QA-9 F1) ------------


def _open_pull(gh: FakeGitHub, number: int = 42, *, author: str = "odin-bot") -> None:
    gh.pulls.append({"repo": "acme/shop", "number": number, "head": BRANCH, "base": "main", "title": "old",
                     "body": "earlier attempt", "state": "open", "draft": False, "author": author})  # fmt: skip


def _state_of(gh: FakeGitHub, number: int) -> str:
    return str(next(p["state"] for p in gh.pulls if p["number"] == number))


async def _validate(
    sm: async_sessionmaker[AsyncSession], task_id: int, gh: FakeGitHub, settings: Settings, *verdicts: Any
) -> None:
    async with sm() as s:
        task = await dev._load(s, task_id)
        await s.commit()
        await run_context_validation(s, task, gh, ScriptedValidator(*verdicts), settings, spent_usd=0.0)
        await s.commit()


async def _to_validation(sm: async_sessionmaker[AsyncSession], task_id: int, trigger: str) -> None:
    async with sm() as s:
        task = await dev._load(s, task_id)
        task.state = TaskState.VALIDATING_CONTEXT
        s.add(TaskEvent(task_id=task_id, kind=trigger, payload={}))
        await s.commit()


class EditAfterCreateCloseFails(FakeGitHub):
    """An issue edit lands right after GitHub created the PR, and the step's best-effort close fails."""

    def __init__(self, sm: async_sessionmaker[AsyncSession]) -> None:
        super().__init__()
        self.sm, self.task_id, self.close_fails = sm, 0, True

    async def create_pull_request(self, repo_full_name: str, **kw: Any) -> Any:
        pull = await super().create_pull_request(repo_full_name, **kw)
        await dev._bump_version(self.sm, self.task_id)
        return pull

    async def close_pull_request(self, repo_full_name: str, number: int) -> None:
        if self.close_fails:
            raise httpx.ReadTimeout("lost")
        await super().close_pull_request(repo_full_name, number)


async def test_edit_after_create_supersedes_and_the_pr_step_closes_its_pr(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    gh = EditAfterCreateCloseFails(sm)
    gh.close_fails = False
    rig = _rig(github=gh)
    task_id = await _seed_approved(sm)
    gh.task_id = task_id
    with pytest.raises(TaskSuperseded):
        await _pr(sm, task_id, rig, settings)
    assert gh.pr_closes == [100] and _state_of(gh, 100) == "closed"
    assert (await dev._state(sm, task_id)).pr_number is None and gh.posted == []


async def test_edit_after_create_the_context_backstop_closes_a_pr_left_open(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The step's own close failed: the PR stays open while the task is not PR_CREATED, until the
    task re-enters validation (the edit). The context step closes it before anything else, records
    ``pr.closed_stale`` and says so in its comment."""
    gh = EditAfterCreateCloseFails(sm)
    rig = _rig(github=gh)
    task_id = await _seed_approved(sm)
    gh.task_id = task_id
    with pytest.raises(TaskSuperseded):
        await _pr(sm, task_id, rig, settings)
    assert _state_of(gh, 100) == "open"
    gh.close_fails = False
    await _to_validation(sm, task_id, "intake.edited")
    await _validate(sm, task_id, gh, settings, SUFFICIENT)
    assert _state_of(gh, 100) == "closed"
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.pr_number is None  # decision 23: an edit waits for the label
    (comment,) = gh.posted
    assert "closed its earlier pull request #100" in comment
    (event,) = await dev._events(sm, task_id, "pr.closed_stale")
    assert event.payload["number"] == 100
    (clar,) = await dev._clarifications(sm, task_id)
    assert "closed its earlier pull request" in clar.body


async def test_blocked_then_relabelled_closes_the_stale_pr_and_is_idempotent(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    gh = FakeGitHub()
    task_id = await dev._seed(sm, state=TaskState.BLOCKED)
    _open_pull(gh)
    await _to_validation(sm, task_id, "intake.unblocked")
    await _validate(sm, task_id, gh, settings, SUFFICIENT)
    assert (await dev._state(sm, task_id)).state is TaskState.READY_TO_START
    assert gh.pr_closes == [42] and gh.posted == []
    assert len(await dev._events(sm, task_id, "pr.closed_stale")) == 1
    # Again (say the step is retried): nothing open, nothing closed twice.
    await _to_validation(sm, task_id, "intake.unblocked")
    await _validate(sm, task_id, gh, settings, SUFFICIENT)
    assert gh.pr_closes == [42] and len(await dev._events(sm, task_id, "pr.closed_stale")) == 1


async def test_backstop_leaves_someone_elses_pr_alone(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    gh = FakeGitHub()
    task_id = await dev._seed(sm, state=TaskState.VALIDATING_CONTEXT)
    _open_pull(gh, author="mallory")
    await _validate(sm, task_id, gh, settings, SUFFICIENT)
    assert gh.pr_closes == [] and _state_of(gh, 42) == "open"
    assert await dev._events(sm, task_id, "pr.closed_stale") == []


async def test_a_pr_step_block_closes_odins_open_pr(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    """A PR from an earlier attempt is open, then the final checks fail: BLOCKED and the PR closed."""
    rig = _rig(ql.LoopScript(head=HEAD, check_exit={TEST_CMD: 1}, check_output="1 failed"))
    _open_pull(rig.github)
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    assert _state_of(rig.github, 42) == "closed"
    assert "closed its earlier pull request #42" in rig.github.posted[0]
    assert len(await dev._events(sm, task_id, "pr.closed_stale")) == 1


async def test_someone_elses_open_pr_is_never_adopted(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    rig = _rig()
    _open_pull(rig.github, author="mallory")
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.pr_number is None
    assert rig.github.pr_creates == 0 and rig.github.pr_closes == [] and _state_of(rig.github, 42) == "open"
    assert "Odin did not open" in rig.github.posted[0]
    (event,) = await dev._events(sm, task_id, "pr.failed")
    assert event.payload["failure"] == "pr_foreign" and event.payload["author"] == "mallory"


class PushRace(FakeGitHub):
    """Someone pushes to the branch between the gate and GitHub creating the PR."""

    async def create_pull_request(self, repo_full_name: str, **kw: Any) -> Any:
        self.branches[BRANCH] = TIP2
        return await super().create_pull_request(repo_full_name, **kw)


async def test_head_mismatch_after_create_closes_the_pr_and_blocks(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(github=PushRace())
    task_id = await _seed_approved(sm)
    await _pr(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.pr_number is None
    assert rig.github.pr_closes == [100] and _state_of(rig.github, 100) == "closed"
    (event,) = await dev._events(sm, task_id, "pr.failed")
    assert event.payload["failure"] == "pr_branch_moved" and event.payload["found_sha"] == TIP2
    assert "someone else" in rig.github.posted[0]


def test_comment_templates_say_a_relabel_reruns_the_agents(settings: Settings) -> None:
    for template in (settings.pr_checks_failed_template(), settings.pr_gate_refused_template()):
        assert "developer, QA and review agents again" in template and "costs tokens" in template


def test_developer_prompt_forbids_closing_keywords_in_commit_messages() -> None:
    prompt = system_prompt(repository="acme/shop", branch=BRANCH, agent_docs=["CLAUDE.md"], workspace="/w")
    assert "closing keywords" in prompt and "Fixes #12" in prompt


def test_since_is_sent_in_githubs_utc_format() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    assert since_param(datetime(2026, 12, 6, 5, 30, 1, 999, tzinfo=ist)) == "2026-12-06T00:00:01Z"
    assert since_param(datetime(2026, 12, 6, 0, 0, 1)) == "2026-12-06T00:00:01Z"  # naive = UTC


async def test_list_issue_comments_sends_since_in_utc_z_format() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    client = ar._client(handler)
    await client.list_issue_comments("acme/shop", 7, since=datetime(2026, 12, 6, 1, 2, 3, 456789, tzinfo=UTC))
    assert seen[0].url.params["since"] == "2026-12-06T01:02:03Z"


async def test_client_close_pull_request_patches_state_closed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    await ar._client(handler).close_pull_request("acme/shop", 42)
    assert (seen[0].method, seen[0].url.path) == ("PATCH", "/repos/acme/shop/pulls/42")
    assert json.loads(seen[0].content) == {"state": "closed"}


async def test_client_reads_the_pr_author() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pull = {"number": 5, "html_url": "https://github.com/acme/shop/pull/5",
                "head": {"sha": HEAD, "ref": BRANCH}, "user": {"login": "odin[bot]"}}  # fmt: skip
        return httpx.Response(200, json=[pull])

    pull = await ar._client(handler).find_open_pull_request("acme/shop", head=BRANCH, base="main")
    assert pull is not None and (pull.number, pull.author, pull.via_app_id) == (5, "odin[bot]", None)


def test_urls_are_not_live_in_comments_or_the_body() -> None:
    """QA-9 F2: a ZWJ after the scheme's colon and inside ``www.``: GitHub autolinks neither, and a
    closing keyword followed by a full issue URL no longer closes that issue."""
    text = sanitize_question("Fixes https://github.com/acme/shop/issues/1, see HTTP://x.org and www.example.com")
    assert "https:‍//github.com" in text and "HTTP:‍//x.org" in text and "www‍.example" in text
    assert "://" not in text and "www." not in text
