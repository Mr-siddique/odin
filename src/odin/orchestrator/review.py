"""Senior review step (chunk 8, product decisions 24-26, ADR-0019): after QA approved a commit,
Claude Code as Odin's senior reviewer reviews the change; Odin turns that into a verdict bound to the
commit and the requirements version (G2), and either approves the task or sends it back through
developer -> QA -> reviewer.

Flow of ``run_review`` (state REVIEW_IN_PROGRESS; caller commits; steps 1, 3 and 4's shell are
``agent_run.run_agent_step``, shared with QA):

1. Decision 22: an earlier attempt's ``review.outcome`` checkpoint finishes without a run; any other
   checkpoint (``review.agent_started`` without an outcome) = interrupted: failed comment + BLOCKED,
   never a re-run.
2. Precondition (G2), before any token or sandbox: the latest QA verdict (``LoopContext.latest_qa``,
   read by the runner) must be an approval of ``task.head_sha`` for the current requirements
   version. Otherwise failed comment (``qa_approval_missing``) + BLOCKED: REVIEW_IN_PROGRESS ->
   QA_IN_PROGRESS is not a legal transition, and a task can only get here without such an approval
   through a bug or a manual change, so a human looks.
3. Budget left = task budget - spend so far. None left: stopped comment + BLOCKED, no sandbox.
4. Slow work, no database statement yet (ADR-0012): GitHub reads (agent guides, the issue with
   trusted comments only, an installation token), then a fresh sandbox cloned from the pushed branch
   with the run's LLM gateway. Branch missing: transient (nothing spent); its head not
   ``task.head_sha``: ``branch_moved``, failed comment + BLOCKED before the agent. Odin runs the
   install command (zero tokens) so the reviewer can run the checks; it does **not** run the checks
   again: QA's step ran them on this very commit for this requirements version (the precondition),
   and their results are in the reviewer's prompt (with the install's exit code: an environment
   failure goes under ``environment_problems``). Then ``agent_run.run_readonly_agent`` with the
   reviewer's prompts (``agents.claude_review``), ``ODIN_REVIEWER_MODEL`` and limits, the
   ``review.agent_started`` marker, the report ``.git/odin/review-report.json`` validated as a
   ``ReviewReport`` (the QA protocol, ids ``review-*``), usage with role ``reviewer``. The sandbox is
   never exported (the reviewer cannot change the branch); a changed git state is recorded
   (``review.repository_changed``). The outcome is checkpointed (``review.outcome``).
5. Outcome:
   - approved (no accepted blocking finding) -> ``Approval(REVIEW)`` on the commit + requirements
     version, the reviewer's earlier findings resolved, APPROVED. The PR gate
     (``services.findings.pr_gate``, G2) is evaluated by the PR step (chunk 9) right before it opens
     the pull request, not here;
   - changes requested -> ``Approval(REVIEW, not approved)`` + findings; ``fix_iterations`` (the
     same per-task counter as QA's rounds, never reset: decision 12) at the repository's
     ``max_fix_iterations``: round-limit comment listing the open findings + BLOCKED; else + 1 and
     FIXING (the developer answers them, then QA, then the reviewer again);
   - limit (budget, time, turns): stopped comment + BLOCKED; failure, invalid report, interrupted:
     failed comment + BLOCKED; never a re-run (decision 22).
   ``ensure_not_superseded`` before every comment and state change (decision 23: an edit stops the
   loop; the review changes nothing on the branch, so nothing is lost).
"""

from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.claude_review import (
    REVIEW_REPORT_EXAMPLE,
    REVIEW_REPORT_FILE,
    review_system_prompt,
    review_user_prompt,
)
from odin.config import Settings
from odin.db.models import Task
from odin.domain.gates import ApprovalKind
from odin.domain.qa import ReviewReport, Verdict, judge, render_round_limit, resolve_checks
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway
from odin.orchestrator.agent_run import (
    AgentLimits,
    AgentOutcome,
    AgentRole,
    AgentRun,
    comment_context,
    findings_list,
    finish_stop_or_failure,
    post_comment,
    progress_line,
    run_agent_step,
)
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.develop import DeveloperDeps
from odin.services.checkpoints import Checkpoint
from odin.services.findings import LoopContext, record_round
from odin.services.tasks import ensure_not_superseded, record_event, transition

log = structlog.get_logger()

ROLE = "reviewer"
REVIEW_STARTED_CHECKPOINT = "review.agent_started"
REVIEW_OUTCOME_CHECKPOINT = "review.outcome"

REVIEW_ROLE = AgentRole(
    name=ROLE, prefix="review", title="review", agent="reviewer ", state=TaskState.REVIEW_IN_PROGRESS,
    started_checkpoint=REVIEW_STARTED_CHECKPOINT, outcome_checkpoint=REVIEW_OUTCOME_CHECKPOINT,
    report_file=REVIEW_REPORT_FILE, report_model=ReviewReport, report_example=REVIEW_REPORT_EXAMPLE,
    limits=lambda s: AgentLimits(model=s.reviewer_model, max_turns=s.reviewer_max_turns,
                                 timeout_seconds=s.reviewer_timeout_seconds),
)  # fmt: skip


def qa_approved_head(task: Task, loop: LoopContext) -> bool:
    """G2 precondition of a review: the latest QA verdict approved ``task.head_sha`` for the task's
    current requirements version."""
    qa = loop.latest_qa
    return (
        bool(task.head_sha)
        and qa is not None
        and qa.approved
        and qa.commit_sha == task.head_sha
        and qa.requirements_version == task.requirements_version
    )


async def run_review(
    session: AsyncSession,
    task: Task,
    github: GitHubGateway,
    deps: DeveloperDeps,
    settings: Settings,
    *,
    spent_usd: float,
    run_id: str,
    checkpoint: Checkpoint | None = None,
    loop: LoopContext | None = None,
) -> None:
    """Review QA's approved commit (module docstring). Raises ``SandboxError`` / GitHub errors for
    infrastructure before the reviewer starts, ``TaskSuperseded`` when the task changed before a
    comment or state change. Caller commits."""
    await run_agent_step(
        session, task, github, deps, settings, role=REVIEW_ROLE, spent_usd=spent_usd, run_id=run_id,
        checkpoint=checkpoint, loop=loop, run=_run, finish=_finish, precheck=_precheck,
    )  # fmt: skip


def _precheck(task: Task, loop: LoopContext) -> tuple[str, dict[str, Any]] | None:
    if qa_approved_head(task, loop):
        return None
    qa = loop.latest_qa
    log.warning("review.no_qa_approval", task_id=task.id, head=task.head_sha, qa=qa)
    return "qa_approval_missing", {
        "ran": False, "head_sha": task.head_sha, "requirements_version": task.requirements_version,
        "latest_qa": None if qa is None else {"commit_sha": qa.commit_sha, "approved": qa.approved,
                                              "requirements_version": qa.requirements_version},
    }  # fmt: skip


async def _run(ctx: AgentRun) -> AgentOutcome:
    ws, settings, task, loop = ctx.ws, ctx.settings, ctx.task, ctx.loop
    try:
        checks = resolve_checks(task.repository.checks, ws.environment.checks)
    except ValueError as exc:
        # QA refused them already (it cannot have approved with them); the reviewer gets none to run.
        log.warning("review.invalid_repository_checks", task_id=task.id, error=str(exc))
        checks = {}
    binary = await ctx.deps.installer.install(ws)
    install_exit: int | None = None
    install = ws.environment.install_command
    if install:
        # Zero tokens: dependencies ready for the checks the reviewer may run. Not a verdict (QA's
        # step judged the install on this commit); its exit code is recorded and told to the reviewer.
        res = await ws.exec(install, timeout=settings.sandbox_exec_timeout_seconds)
        install_exit = res.exit_code
    rules = review_system_prompt(
        repository=task.repository.full_name, branch=ws.branch, sha=ws.head_sha, base_sha=ws.base_sha,
        agent_docs=ctx.docs, workspace=settings.sandbox_workspace_dir,
        has_install=bool(install), install_exit_code=install_exit,
    )  # fmt: skip
    prompt = review_user_prompt(
        ctx.snapshot, task.validated_requirements, settings, checks=checks, developer_summary=loop.developer_summary,
        qa_report=loop.qa_report, prior=loop.open_findings + loop.standing_disputes, install_command=install,
    )  # fmt: skip
    outcome = ctx.outcomes(payload={"install_exit_code": install_exit})
    return await ctx.agent(binary=binary, rules=rules, prompt=prompt, outcome=outcome)


# -- the outward part ---------------------------------------------------------------------------------


async def _finish(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    outcome: AgentOutcome, loop: LoopContext,
) -> None:  # fmt: skip
    payload = await finish_stop_or_failure(session, task, github, settings, claimed_version, outcome, REVIEW_ROLE)
    if payload is None:
        return
    report = ReviewReport.model_validate(outcome.report)
    verdict = judge(report, [], loop.history)
    sha = outcome.tested_sha
    round_report = _round_report(outcome, verdict)
    event = payload | {
        "approved": verdict.approved, "blocking": [f.id for f in verdict.blocking],
        "non_blocking": [f.id for f in verdict.non_blocking],
        "rejected": [{"id": r.id, "reason": r.reason} for r in verdict.rejected],
        "fix_iterations": task.fix_iterations, "requirements_version": task.requirements_version,
    }  # fmt: skip

    if verdict.approved:
        # The PR gate (G2) is the PR step's, right before it opens the pull request (chunk 9).
        await ensure_not_superseded(session, task.id, claimed_version)
        await record_round(session, task, kind=ApprovalKind.REVIEW, sha=sha, verdict=verdict, report=round_report)
        record_event(session, task, "review.approved", event)
        await transition(session, task, TaskState.APPROVED, f"review approved {sha[:12]}")
        return

    limit = task.repository.max_fix_iterations
    if task.fix_iterations >= limit:
        label, branch_span, _ = comment_context(task)
        body = f"{CLARIFICATION_MARKER}\n" + render_round_limit(
            settings.round_limit_comment_template(), rounds=task.fix_iterations,
            findings=findings_list(verdict.blocking), progress=progress_line(branch_span), label=label,
        )  # fmt: skip
        await post_comment(session, task, github, settings, claimed_version, body, "review_round_limit")
        await record_round(session, task, kind=ApprovalKind.REVIEW, sha=sha, verdict=verdict, report=round_report)
        record_event(session, task, "review.round_limit", event | {"max_fix_iterations": limit})
        await transition(session, task, TaskState.BLOCKED, f"review: fix-round limit ({limit}) reached")
        return

    await ensure_not_superseded(session, task.id, claimed_version)
    await record_round(session, task, kind=ApprovalKind.REVIEW, sha=sha, verdict=verdict, report=round_report)
    task.fix_iterations += 1  # decision 12: one counter for QA and review rounds, never reset
    record_event(session, task, "review.changes_requested", event | {"fix_iterations": task.fix_iterations})
    await transition(
        session, task, TaskState.FIXING,
        f"review requested changes on {sha[:12]} ({len(verdict.blocking)} blocking); fix round {task.fix_iterations}",
    )  # fmt: skip


def _round_report(outcome: AgentOutcome, verdict: Verdict) -> dict[str, Any]:
    return {
        "review": outcome.report,
        "rejected": [{"id": r.id, "reason": r.reason} for r in verdict.rejected],
        "run": {k: v for k, v in outcome.payload.items() if k != "repository_changed"},
    }
