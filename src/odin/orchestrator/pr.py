"""PR step (chunk 9, product decisions 24-26, 28, 29, ADR-0020): APPROVED -> PR_CREATED.

No agent runs here (decision 22 does not apply; nothing costs tokens). Flow of ``run_pr`` (state
APPROVED; caller commits):

1. The head of ``odin/issue-<n>`` read **live from GitHub** must be ``task.head_sha`` (the commit QA
   and the reviewer approved). Missing or different: ``pr_branch_moved`` failed comment + BLOCKED.
2. Odin's final checks (decision 25), zero tokens: a fresh sandbox **without an LLM gateway** cloned
   from the branch (its head must again be ``task.head_sha``), the checks resolved like QA's
   (the operator's repository ``checks`` -> the default branch's ``.odin/checks.toml``, decision 31;
   the image and install command from that default branch too), install + every check
   run by Odin, and the changed files read (``git diff --name-status`` against the default branch,
   for the body). This repeats QA's own run of the checks on the same commit on purpose: a PR never
   rests on a result produced inside an agent's step (decision 25). A failure here is not a code
   finding (QA passed on this very commit): comment (flaky test or environment) + BLOCKED, no fix
   round. The result is checkpointed (``pr.checks``), so a retry after a GitHub failure does not
   run the sandbox again.
3. The head is read live again; then (first database statements) the version check and the G2
   gate, ``services.findings.pr_gate`` with that live head. Refused: comment with the reasons +
   BLOCKED. Every PR path goes through here; ``github.writes.open_pull_request`` refuses a gate
   decision that does not allow.
4. The title and body (``domain.pr``, ``orchestrator.pr_body``; agent text neutralised, size
   capped), then (version checked again) ``open_pull_request``: Odin's own open PR from the branch
   is adopted (anyone else's: ``pr_foreign`` comment + BLOCKED), else one is created ready for
   review (decision 29); 422 "already exists" and ambiguous failures look again, never create twice
   (decision 28). If GitHub's PR head is not the approved commit (a push raced the gate), the PR is
   closed and the task BLOCKED (``pr_branch_moved``).
5. One issue comment linking the PR (``post_and_record``: posted once per scope, decision 28),
   ``pr_number``/``pr_url`` recorded, PR_CREATED. A comment GitHub refuses for good (4xx) does not
   stop that: ``pr.comment_failed`` is recorded and the task still moves on.

Invariant (ADR-0020): an open Odin PR exists only while its task is PR_CREATED. Every BLOCKED exit
here first closes Odin's open PR from the branch (``_block``); an edit that supersedes the step after
the PR was opened closes it too (best effort); and the context step closes any that is left when the
task re-enters validation (the backstop). No database statement runs during the sandbox or the
GitHub reads before the gate; the gate's reads, the PR write and the comment share one short
transaction, like every step's comment (ADR-0012).
"""

import asyncio
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings
from odin.db.models import Task
from odin.domain.developer import Progress, render_failed
from odin.domain.gates import GateDecision
from odin.domain.pr import render_checks_failed, render_created, render_gate_refused, render_title, stale_pr_note
from odin.domain.qa import CheckRun, render_no_checks, resolve_checks
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway
from odin.github.errors import classify_response
from odin.github.writes import ForeignPullRequest, OpenedPullRequest, close_own_pull_request, open_pull_request
from odin.orchestrator.comments import CLARIFICATION_MARKER, code_span, own_pull, post_and_record
from odin.orchestrator.develop import DeveloperDeps
from odin.orchestrator.environment import environment_event, render_environment_comment
from odin.orchestrator.pr_body import ChangedFile, PrBodyInputs, parse_name_status, render_body
from odin.orchestrator.qa import run_checks
from odin.redaction import printable
from odin.sandbox.clone import branch_for_issue
from odin.sandbox.errors import RepoEnvironmentError, SandboxInfraError
from odin.sandbox.protocols import Workspace, WorkspaceSpec
from odin.services.budget import budget_for, spend_by_role
from odin.services.checkpoints import Checkpoint, save_checkpoint
from odin.services.findings import LoopContext, pr_gate, pr_inputs
from odin.services.tasks import TaskSuperseded, ensure_not_superseded, record_event, transition

log = structlog.get_logger()

PR_CHECKS_CHECKPOINT = "pr.checks"
_SHA = re.compile(r"^[0-9a-f]{40,64}$")

ChecksKind = Literal["ran", "no_checks", "moved"]


@dataclass(frozen=True)
class FinalChecks:
    """Odin's final run of the checks on one commit (or why it did not run)."""

    kind: ChecksKind
    sha: str
    runs: tuple[CheckRun, ...] = ()
    files: tuple[ChangedFile, ...] | None = None

    @property
    def passed(self) -> bool:
        return self.kind == "ran" and bool(self.runs) and all(r.passed for r in self.runs)

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "sha": self.sha, "runs": [r.as_dict() for r in self.runs],
                "files": None if self.files is None else [[f.status, f.path] for f in self.files]}  # fmt: skip

    @classmethod
    def from_checkpoint(cls, checkpoint: Checkpoint | None, sha: str) -> "FinalChecks | None":
        """A readable ``pr.checks`` checkpoint of a run on ``sha`` that ran the checks; else None
        (run them again: zero tokens)."""
        if checkpoint is None or checkpoint.name != PR_CHECKS_CHECKPOINT:
            return None
        data = checkpoint.data
        try:
            if data["kind"] != "ran" or data["sha"] != sha:
                return None
            runs = tuple(CheckRun.from_dict(r) for r in data["runs"])
            raw = data["files"]
            files = None if raw is None else tuple(ChangedFile(str(s), str(p)) for s, p in raw)
        except (KeyError, TypeError, ValueError):
            return None
        return cls("ran", sha, runs, files)


async def run_pr(
    session: AsyncSession, task: Task, github: GitHubGateway, deps: DeveloperDeps, settings: Settings, *,
    spent_usd: float, run_id: str, checkpoint: Checkpoint | None = None, loop: LoopContext | None = None,
) -> None:  # fmt: skip
    """Open the pull request for an approved task (module docstring). Raises ``SandboxError`` /
    GitHub errors for infrastructure (retried by the worker), ``TaskSuperseded`` when the task
    changed before a GitHub write or the state change. Caller commits."""
    if task.state is not TaskState.APPROVED:
        raise ValueError(f"task {task.id} is {task.state}, expected APPROVED")
    if session.is_modified(task):
        raise ValueError(f"task {task.id} has unflushed changes; the PR step needs a clean task")
    claimed_version = task.version
    repo = task.repository
    branch = branch_for_issue(task.issue_number)
    approved = task.head_sha

    # -- slow work: GitHub reads and the sandbox (no database statement before they end) -------------
    head = await github.branch_head(repo.full_name, branch)
    if head is None or head != approved:
        log.warning("pr.branch_moved", task_id=task.id, expected=approved, found=head)
        await _failed(session, task, github, settings, claimed_version, spent_usd, "pr_branch_moved",
                      {"expected_sha": approved, "found_sha": head})  # fmt: skip
        return
    final = FinalChecks.from_checkpoint(checkpoint, head)
    if final is None:
        try:
            final = await _final_checks(task, github, deps, settings, run_id)
        except RepoEnvironmentError as exc:
            # Decision 31: the repository's sandbox files or image (zero tokens, not a fix round).
            log.warning("pr.environment_failed", task_id=task.id, kind=exc.kind, error=str(exc))
            await _block(session, task, github, settings, claimed_version,
                         render_environment_comment(settings, task, exc), f"pr_env_{exc.kind}",
                         environment_event(exc, "pr"), "PR: repository sandbox could not be prepared")  # fmt: skip
            return
        log.info("pr.final_checks", task_id=task.id, kind=final.kind, passed=final.passed)
        if final.kind == "ran":
            await save_checkpoint(PR_CHECKS_CHECKPOINT, final.as_dict())
    else:
        log.info("pr.resuming", task_id=task.id, sha=head)
    if final.kind == "moved":
        await _failed(session, task, github, settings, claimed_version, spent_usd, "pr_branch_moved",
                      {"expected_sha": approved, "found_sha": final.sha})  # fmt: skip
        return
    label = code_span(repo.trigger_label)
    progress = f"The approved work is on the branch {code_span(branch)}."
    if final.kind == "no_checks":
        body = render_no_checks(settings.no_checks_comment_template(), label=label)
        await _block(session, task, github, settings, claimed_version, body, "pr_no_checks", {"sha": head},
                     "PR: no valid checks configured")  # fmt: skip
        return
    if not final.passed:
        failing = ", ".join(code_span(r.name[:100]) for r in final.runs if not r.passed)
        body = render_checks_failed(settings.pr_checks_failed_template(), checks=failing, progress=progress,
                                    label=label)  # fmt: skip
        await _block(session, task, github, settings, claimed_version, body, "pr_checks_failed",
                     {"sha": head, "checks": [r.as_dict() for r in final.runs]},
                     "PR: Odin's final checks failed on the approved commit")  # fmt: skip
        return
    live = await github.branch_head(repo.full_name, branch)

    # -- G2: the gate on the live head, right before the PR ------------------------------------------
    await ensure_not_superseded(session, task.id, claimed_version)
    gate = await pr_gate(session, task, head_sha=live)
    gate_event = {"allowed": gate.allowed, "reasons": gate.reasons, "head_sha": live}
    if not gate.allowed:
        log.warning("pr.gate_refused", task_id=task.id, reasons=gate.reasons)
        reasons = "\n".join(f"- {printable(r)[:300]}" for r in gate.reasons)
        body = render_gate_refused(settings.pr_gate_refused_template(), reasons=reasons, progress=progress,
                                   label=label)  # fmt: skip
        await _block(session, task, github, settings, claimed_version, body, "pr_gate_refused", gate_event,
                     "PR: the approval gate refused")  # fmt: skip
        return
    assert live is not None  # the gate refuses a missing head
    title, body, cost = await _contents(session, task, settings, final, live)
    await _open(session, task, github, settings, claimed_version, spent_usd, gate, title=title, body=body,
                event={"gate": gate_event, "checks": [r.as_dict() for r in final.runs], "cost": cost})  # fmt: skip


async def _open(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    spent_usd: float, gate: GateDecision, *, title: str, body: str, event: dict[str, Any],
) -> None:  # fmt: skip
    repo = task.repository
    branch = branch_for_issue(task.issue_number)
    await ensure_not_superseded(session, task.id, claimed_version)
    try:
        opened = await open_pull_request(github, repo.full_name, head=branch, base=repo.default_branch, title=title,
                                         body=body, gate=gate, own=own_pull(settings))  # fmt: skip
    except ForeignPullRequest as exc:
        log.warning("pr.foreign", task_id=task.id, number=exc.pull.number, author=exc.pull.author)
        await _failed(session, task, github, settings, claimed_version, spent_usd, "pr_foreign",
                      {"number": exc.pull.number, "author": exc.pull.author[:100]})  # fmt: skip
        return
    pull = opened.pull
    log.info("pr.opened", task_id=task.id, number=pull.number, adopted=opened.adopted)
    try:
        await _record_open(session, task, github, settings, claimed_version, spent_usd, opened, title, body, event)
    except TaskSuperseded:
        # An edit landed after GitHub created (or Odin adopted) the PR: the task leaves APPROVED, so
        # the PR must not stay open (ADR-0020 invariant). Best effort; the context step's backstop
        # closes it otherwise.
        await _close_quietly(github, task, settings)
        raise


async def _record_open(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    spent_usd: float, opened: OpenedPullRequest, title: str, body: str, event: dict[str, Any],
) -> None:  # fmt: skip
    pull = opened.pull
    if pull.head_sha != task.head_sha:
        # Someone pushed between the gate and GitHub creating the PR (or to an adopted PR's branch):
        # the PR shows a commit the agents did not approve. ``_block`` closes it (ADR-0020).
        log.error("pr.head_mismatch", task_id=task.id, approved=task.head_sha, pr_head=pull.head_sha)
        await _failed(session, task, github, settings, claimed_version, spent_usd, "pr_branch_moved",
                      {"expected_sha": task.head_sha, "found_sha": pull.head_sha, "number": pull.number})  # fmt: skip
        return
    text = f"{CLARIFICATION_MARKER}\n" + render_created(
        settings.pr_created_template(), link=f"#{pull.number}", sha=code_span(task.head_sha or "")
    )
    comment_id: int | None
    try:
        comment_id = (await post_and_record(session, task, github, settings, claimed_version, text,
                                            "pr_created")).comment_id  # fmt: skip
    except httpx.HTTPStatusError as exc:
        if not _permanent(exc):
            raise
        # GitHub refused the comment for good (a locked issue, say): the PR is open and must be
        # recorded anyway (ADR-0020 invariant), so the task still moves to PR_CREATED.
        log.error("pr.comment_failed", task_id=task.id, number=pull.number, status=exc.response.status_code)
        record_event(session, task, "pr.comment_failed", {"number": pull.number, "status": exc.response.status_code})
        comment_id = None
    payload = event | {
        "number": pull.number, "url": pull.url, "adopted": opened.adopted, "approved_sha": task.head_sha,
        "pr_head_sha": pull.head_sha, "title": title, "body_chars": len(body), "comment_id": comment_id,
    }  # fmt: skip
    task.pr_number, task.pr_url = pull.number, pull.url[:1024]
    record_event(session, task, "pr.adopted" if opened.adopted else "pr.opened", payload)
    how = "adopted" if opened.adopted else "opened"
    await transition(
        session, task, TaskState.PR_CREATED, f"pull request #{pull.number} {how} for {approved_short(task)}"
    )


def _permanent(exc: httpx.HTTPStatusError) -> bool:
    """A 4xx GitHub will keep returning (not 401: App-wide auth, the worker pauses; not a rate
    limit: retried)."""
    status = exc.response.status_code
    return 400 <= status < 500 and status != 401 and not classify_response(exc.response, now=time.time()).transient


async def _close_quietly(github: GitHubGateway, task: Task, settings: Settings) -> None:
    repo = task.repository
    try:
        await close_own_pull_request(github, repo.full_name, head=branch_for_issue(task.issue_number),
                                     base=repo.default_branch, own=own_pull(settings))  # fmt: skip
    except Exception:
        log.warning("pr.close_failed", task_id=task.id, exc_info=True)


def approved_short(task: Task) -> str:
    return (task.head_sha or "")[:12]


async def _contents(
    session: AsyncSession, task: Task, settings: Settings, final: FinalChecks, head: str
) -> tuple[str, str, dict[str, Any]]:
    inputs = await pr_inputs(session, task)
    by_role = await spend_by_role(session, task.id, settings.price_table())
    spent, budget = sum(by_role.values()), budget_for(settings, task.repository)
    body = render_body(settings, PrBodyInputs(
        issue_number=task.issue_number, requirements=task.validated_requirements,
        developer_summary=inputs.developer_summary, files=final.files, final_checks=final.runs, head_sha=head,
        qa_report=inputs.qa_report, review_report=inputs.review_report, fix_rounds=task.fix_iterations,
        non_blocking=inputs.non_blocking, standing_disputes=inputs.standing_disputes, spent_usd=spent,
        budget_usd=budget, spend_by_role=by_role,
    ))  # fmt: skip
    title = render_title(settings.pr_title(), issue_title=task.issue_title, number=task.issue_number)
    cost = {"spent_usd": round(spent, 6), "budget_usd": budget, "by_role": {k: round(v, 6) for k, v in by_role.items()}}
    return title, body, cost


async def _final_checks(
    task: Task, github: GitHubGateway, deps: DeveloperDeps, settings: Settings, run_id: str
) -> FinalChecks:
    """Odin's own run of the checks on the approved commit, in a fresh sandbox without an LLM gateway
    (zero tokens). The branch missing on the clone is transient (the live read just saw it)."""
    repo = task.repository
    source = deps.source(settings, repo.full_name, await github.git_token())
    spec = WorkspaceSpec(
        task_id=task.id, run_id=run_id, issue_number=task.issue_number, default_branch=repo.default_branch,
        source=source, llm_budget_usd=None,
    )  # fmt: skip
    ws = await deps.sandbox.create(spec)
    try:
        if not ws.resumed:
            raise SandboxInfraError(f"branch {ws.branch} not found on GitHub", transient=True)
        if ws.head_sha != task.head_sha:
            return FinalChecks("moved", ws.head_sha)
        try:
            checks = resolve_checks(repo.checks, ws.environment.checks)
        except ValueError as exc:
            log.warning("pr.invalid_repository_checks", task_id=task.id, error=str(exc))
            checks = {}
        if not checks:
            return FinalChecks("no_checks", ws.head_sha)
        runs = await run_checks(ws, settings, checks)
        return FinalChecks("ran", ws.head_sha, tuple(runs), await _changed_files(ws, settings))
    finally:
        await asyncio.shield(ws.destroy())


async def _changed_files(ws: Workspace, settings: Settings) -> tuple[ChangedFile, ...] | None:
    """The files the PR changes (against the default branch's head at clone time, as GitHub's PR
    diff shows them). None if git could not tell."""
    if not _SHA.fullmatch(ws.base_sha):
        return None
    command = f"git -c core.quotepath=true diff --no-color --no-renames --name-status {ws.base_sha}...HEAD"
    res = await ws.exec(command, timeout=settings.sandbox_docker_timeout_seconds)
    if not res.ok:
        log.warning("pr.diff_unreadable", container=ws.name, exit_code=res.exit_code)
        return None
    return tuple(parse_name_status(res.stdout))


# -- the outward part on a refusal ---------------------------------------------------------------------


async def _failed(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    spent_usd: float, failure: str, payload: Mapping[str, Any],
) -> None:  # fmt: skip
    branch_span = code_span(branch_for_issue(task.issue_number))
    text = render_failed(settings.failed_comment_template(), failure=failure, spent_usd=spent_usd,
                         budget_usd=budget_for(settings, task.repository),
                         progress=Progress(branch_span, pushed=True, commits=0, unknown=True),
                         label=code_span(task.repository.trigger_label))  # fmt: skip
    await _block(session, task, github, settings, claimed_version, text, "pr_failed",
                 dict(payload) | {"failure": failure}, f"PR not opened: {failure}")  # fmt: skip


async def _block(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int, text: str,
    kind: str, payload: Mapping[str, Any], reason: str,
) -> None:  # fmt: skip
    """Comment + BLOCKED. Odin's own open PR from the branch, if any, is closed first: an open Odin
    PR exists only while its task is PR_CREATED (ADR-0020)."""
    repo = task.repository
    await ensure_not_superseded(session, task.id, claimed_version)
    closed = await close_own_pull_request(github, repo.full_name, head=branch_for_issue(task.issue_number),
                                          base=repo.default_branch, own=own_pull(settings))  # fmt: skip
    note = stale_pr_note(closed.number) if closed is not None else ""
    body = f"{CLARIFICATION_MARKER}\n{text}{note}"
    posted = await post_and_record(session, task, github, settings, claimed_version, body, kind)
    if closed is not None:
        record_event(session, task, "pr.closed_stale", {"number": closed.number, "url": closed.url,
                                                        "head_sha": closed.head_sha})  # fmt: skip
    record_event(session, task, kind.replace("pr_", "pr.", 1), dict(payload) | {"comment_id": posted.comment_id})
    await transition(session, task, TaskState.BLOCKED, reason)
