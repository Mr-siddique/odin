"""QA step (chunk 7, product decisions 24-26, ADR-0018): Odin runs the checks, then Claude Code as
the QA agent checks the developer's pushed commit; Odin turns that into a verdict bound to the
commit and the requirements version (G2).

Flow of ``run_qa`` (state QA_IN_PROGRESS; caller commits):

1. Budget left = task budget - spend so far. None left: stopped comment + BLOCKED, no sandbox.
2. Slow work, no database statement yet (ADR-0012): GitHub reads (agent guides, the issue with
   trusted comments only, an installation token), then a fresh sandbox cloned from the pushed
   branch ``odin/issue-<n>`` (so QA tests exactly what Odin published, ``ws.head_sha``) with the
   run's LLM gateway (budget = what is left). The branch missing is transient (retried by the
   worker, nothing spent); its head not being the commit the developer pushed (``task.head_sha``)
   is ``branch_moved``: failed comment + BLOCKED before any agent (G2, someone else pushed);
   - the checks (``domain.qa.resolve_checks``: the operator's repository ``checks``, else the
     default branch's ``.odin/checks.toml``, decision 31); none (invalid operator checks): comment +
     BLOCKED (QA never approves on zero checks); the install command is ``checks.toml``'s;
   - Odin runs the install command and every check itself (zero tokens, decision 25) **before**
     the agent, on the clean checkout: nothing the agent does can change those results;
   - the git state is recorded, ``qa.agent_started`` is saved (decision 22: from here on QA's
     Claude Code is never re-run by Odin), the QA agent runs (``agents.claude_qa``: the developer's
     hardened flags, ``ODIN_QA_MODEL``, its own time and turn limits);
   - if the git state changed (HEAD, tracked or untracked files), ``qa.repository_changed`` is
     recorded (audit only: nothing from the QA sandbox is ever exported or pushed, which is what
     keeps QA from changing the code); its report (``.git/odin/qa-report.json``) is validated strictly
     (``domain.qa.parse_report``); usage is reported per gateway record (role ``qa``); the
     sandbox is always destroyed.
   The outcome is checkpointed (``qa.outcome``): a failed comment or commit is retried without
   another run.
3. Outcome:
   - verdict (``domain.qa.judge``, with the per-finding history from ``LoopContext``):
     approved (no blocking finding, every Odin check passed) -> ``Approval(QA, approved)`` on the
     tested commit, earlier QA findings resolved, REVIEW_IN_PROGRESS (``orchestrator.review``);
     changes requested -> ``Approval(QA, not approved)`` + findings; if the task's ``fix_iterations``
     already reached the repository's ``max_fix_iterations``: comment listing the open findings +
     BLOCKED (the branch is already pushed); else ``fix_iterations`` + 1 and FIXING (the developer
     answers the open findings, ``orchestrator.develop``);
     environment (checks failed, QA blames the environment, no code finding): comment + BLOCKED;
   - QA hit the budget, time or turn limit: stopped comment + BLOCKED;
   - QA failed, its report is missing or invalid, or an earlier attempt was interrupted after the
     marker: failed comment + BLOCKED, never a re-run (decision 22).
   ``ensure_not_superseded`` before every comment and state change (decision 23: an edit stops the
   loop; QA changes nothing on the branch, so nothing is lost).
"""

from collections.abc import Mapping
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.claude_qa import REPORT_EXAMPLE, REPORT_FILE, qa_system_prompt, qa_user_prompt
from odin.config import Settings
from odin.db.models import Task
from odin.domain.developer import RunEnd
from odin.domain.gates import ApprovalKind
from odin.domain.qa import (
    INSTALL_CHECK,
    CheckRun,
    QAReport,
    Verdict,
    judge,
    render_environment,
    render_no_checks,
    render_round_limit,
    resolve_checks,
    tail,
)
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
from odin.orchestrator.comments import CLARIFICATION_MARKER, code_span
from odin.orchestrator.develop import DeveloperDeps
from odin.sandbox.protocols import ExecResult, Workspace
from odin.services.checkpoints import Checkpoint
from odin.services.findings import LoopContext, record_round
from odin.services.tasks import ensure_not_superseded, record_event, transition

log = structlog.get_logger()

ROLE = "qa"
QA_STARTED_CHECKPOINT = "qa.agent_started"
QA_OUTCOME_CHECKPOINT = "qa.outcome"

QA_ROLE = AgentRole(
    name=ROLE, prefix="qa", title="QA", agent="QA ", state=TaskState.QA_IN_PROGRESS,
    started_checkpoint=QA_STARTED_CHECKPOINT, outcome_checkpoint=QA_OUTCOME_CHECKPOINT, report_file=REPORT_FILE,
    report_model=QAReport, report_example=REPORT_EXAMPLE,
    limits=lambda s: AgentLimits(model=s.qa_model, max_turns=s.qa_max_turns, timeout_seconds=s.qa_timeout_seconds),
)  # fmt: skip


async def run_qa(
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
    """Check the developer's work (module docstring; the shell is ``agent_run.run_agent_step``).
    Raises ``SandboxError`` / GitHub errors for infrastructure before the QA agent starts,
    ``TaskSuperseded`` when the task changed before a comment or state change. Caller commits."""
    await run_agent_step(
        session, task, github, deps, settings, role=QA_ROLE, spent_usd=spent_usd, run_id=run_id,
        checkpoint=checkpoint, loop=loop, run=_run, finish=_finish,
    )  # fmt: skip


async def _run(ctx: AgentRun) -> AgentOutcome:
    ws, settings, task, loop = ctx.ws, ctx.settings, ctx.task, ctx.loop
    try:
        checks = resolve_checks(task.repository.checks, ws.environment.checks)
    except ValueError as exc:
        log.warning("qa.invalid_repository_checks", task_id=task.id, error=str(exc))
        checks = {}
    if not checks:
        return ctx.outcomes()("no_checks", RunEnd.FAILED)
    binary = await ctx.deps.installer.install(ws)
    runs = await run_checks(ws, settings, checks)
    rules = qa_system_prompt(
        repository=task.repository.full_name, branch=ws.branch, sha=ws.head_sha, base_sha=ws.base_sha,
        agent_docs=ctx.docs, workspace=settings.sandbox_workspace_dir,
    )  # fmt: skip
    prompt = qa_user_prompt(ctx.snapshot, task.validated_requirements, settings, checks=checks,
                            developer_summary=loop.developer_summary,
                            prior=loop.open_findings + loop.standing_disputes)  # fmt: skip
    outcome = ctx.outcomes(checks=[r.as_dict() for r in runs])
    return await ctx.agent(binary=binary, rules=rules, prompt=prompt, outcome=outcome)


async def run_checks(ws: Workspace, settings: Settings, checks: Mapping[str, str]) -> list[CheckRun]:
    """Odin's own run of the install command and every check (decision 25), on the clean checkout,
    before any agent touches the sandbox. Output kept as a cleaned tail."""
    runs: list[CheckRun] = []
    limit = settings.qa_output_tail_chars
    install = ws.environment.install_command
    if install:
        res = await ws.exec(install, timeout=settings.sandbox_exec_timeout_seconds)
        if not res.ok:
            runs.append(_check_run(INSTALL_CHECK, install, res, limit))
    for name, command in checks.items():
        res = await ws.exec(command, timeout=settings.qa_check_timeout_seconds)
        runs.append(_check_run(name, command, res, limit))
    return runs


def _check_run(name: str, command: str, res: ExecResult, limit: int) -> CheckRun:
    output = "\n".join(part for part in (res.stdout, res.stderr) if part)
    return CheckRun(name=name, command=command, exit_code=res.exit_code, timed_out=res.timed_out,
                    output_tail=tail(output, limit))  # fmt: skip


# -- the outward part ---------------------------------------------------------------------------------


async def _finish(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    outcome: AgentOutcome, loop: LoopContext,
) -> None:  # fmt: skip
    payload = await finish_stop_or_failure(session, task, github, settings, claimed_version, outcome, QA_ROLE)
    if payload is None:
        return
    repo = task.repository
    label, branch_span, _ = comment_context(task)

    if outcome.kind == "no_checks":
        body = f"{CLARIFICATION_MARKER}\n" + render_no_checks(settings.no_checks_comment_template(), label=label)
        await post_comment(session, task, github, settings, claimed_version, body, "qa_no_checks")
        record_event(session, task, "qa.no_checks", payload)
        await transition(session, task, TaskState.BLOCKED, "QA: no valid checks configured")
        return

    report = QAReport.model_validate(outcome.report)
    runs = [CheckRun.from_dict(c) for c in outcome.checks]
    verdict = judge(report, runs, loop.history)
    sha = outcome.tested_sha
    round_report = _round_report(outcome, verdict)
    event = payload | {
        "approved": verdict.approved, "blocking": [f.id for f in verdict.blocking],
        "non_blocking": [f.id for f in verdict.non_blocking], "failed_checks": list(verdict.failed_checks),
        "rejected": [{"id": r.id, "reason": r.reason} for r in verdict.rejected],
        "fix_iterations": task.fix_iterations,
        "requirements_version": task.requirements_version,
    }  # fmt: skip

    if verdict.environment:
        checks = ", ".join(code_span(n) for n in verdict.failed_checks)
        body = f"{CLARIFICATION_MARKER}\n" + render_environment(
            settings.environment_comment_template(), checks=checks, label=label
        )
        await post_comment(session, task, github, settings, claimed_version, body, "qa_environment")
        await _record_round(session, task, sha, verdict, round_report, resolve_earlier=False)
        record_event(session, task, "qa.environment", event)
        await transition(session, task, TaskState.BLOCKED, "QA: checks failed because of the environment")
        return

    if verdict.approved:
        await ensure_not_superseded(session, task.id, claimed_version)
        await _record_round(session, task, sha, verdict, round_report)
        record_event(session, task, "qa.approved", event)
        await transition(session, task, TaskState.REVIEW_IN_PROGRESS, f"QA approved {sha[:12]}")
        return

    limit = repo.max_fix_iterations
    if task.fix_iterations >= limit:
        # Spec §8 / scenario F: the branch is already pushed (decision 26); list what is open: QA's
        # blocking findings and the reviewer's that are still open (a QA round never resolves them,
        # QA-8 F1).
        raised = {f.id for f in verdict.blocking}
        review_open = [p for p in loop.open_findings if p.source == "review" and p.key not in raised]
        body = f"{CLARIFICATION_MARKER}\n" + render_round_limit(
            settings.round_limit_comment_template(), rounds=task.fix_iterations,
            findings=findings_list([*verdict.blocking, *review_open]), progress=progress_line(branch_span),
            label=label,
        )  # fmt: skip
        await post_comment(session, task, github, settings, claimed_version, body, "qa_round_limit")
        await _record_round(session, task, sha, verdict, round_report)
        record_event(session, task, "qa.round_limit", event | {
            "max_fix_iterations": limit, "open_review_findings": [p.key for p in review_open],
        })  # fmt: skip
        await transition(session, task, TaskState.BLOCKED, f"QA: fix-round limit ({limit}) reached")
        return

    await ensure_not_superseded(session, task.id, claimed_version)
    await _record_round(session, task, sha, verdict, round_report)
    task.fix_iterations += 1  # decision 12: never reset
    record_event(session, task, "qa.changes_requested", event | {"fix_iterations": task.fix_iterations})
    await transition(
        session, task, TaskState.FIXING,
        f"QA requested changes on {sha[:12]} ({len(verdict.blocking)} blocking); fix round {task.fix_iterations}",
    )  # fmt: skip


async def _record_round(
    session: AsyncSession, task: Task, sha: str, verdict: Verdict, report: dict[str, Any], *,
    resolve_earlier: bool = True,
) -> None:  # fmt: skip
    """After the last version check (an ORM change before it would autoflush and look like a
    supersession): the approval and the findings. ``sha`` is ``task.head_sha`` (or the branch head
    when the task had none yet; the shell refuses a moved branch)."""
    await record_round(session, task, kind=ApprovalKind.QA, sha=sha, verdict=verdict, report=report,
                       resolve_earlier=resolve_earlier)  # fmt: skip
    if task.head_sha is None:
        task.head_sha = sha


def _round_report(outcome: AgentOutcome, verdict: Verdict) -> dict[str, Any]:
    return {
        "odin_checks": outcome.checks,
        "qa": outcome.report,
        "rejected": [{"id": r.id, "reason": r.reason} for r in verdict.rejected],
        "environment": verdict.environment,
        "run": {k: v for k, v in outcome.payload.items() if k != "repository_changed"},
    }
