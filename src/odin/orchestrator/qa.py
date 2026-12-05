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
   - the checks (``domain.qa.resolve_checks``: repository ``checks``, ``ODIN_QA_CHECKS``, the
     stack's test command); none at all: comment + BLOCKED (QA never approves on zero checks);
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
     tested commit, earlier findings resolved, REVIEW_IN_PROGRESS (the reviewer is chunk 8);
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

import asyncio
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.claude_code import (
    PROMPT_FILE,
    SYSTEM_FILE,
    StreamSummary,
    budget_refused,
    classify_run,
    claude_command,
)
from odin.agents.claude_qa import (
    GIT_STATE_COMMAND,
    REPORT_FILE,
    qa_system_prompt,
    qa_user_prompt,
    remove_file_command,
)
from odin.config import Settings
from odin.db.models import Clarification, Task
from odin.domain.agent_docs import ready_docs
from odin.domain.developer import LIMIT_ENDS, Progress, RunEnd, render_failed, render_stopped, stop_reason_text
from odin.domain.qa import (
    INSTALL_CHECK,
    CheckRun,
    InvalidAgentFile,
    QAReport,
    Verdict,
    judge,
    parse_report,
    render_environment,
    render_no_checks,
    render_round_limit,
    resolve_checks,
    tail,
)
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway, IssueSnapshot
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import code_span, sanitize_question, trusted_view
from odin.orchestrator.develop import DeveloperDeps, _cleanup, _gateway_events, _read_stream, _report_usage
from odin.redaction import printable, redact_secrets
from odin.sandbox.clone import branch_for_issue
from odin.sandbox.detect import SandboxOverrides
from odin.sandbox.errors import SandboxError, SandboxInfraError, SandboxSecurityError
from odin.sandbox.protocols import ExecResult, Workspace, WorkspaceSpec
from odin.services.budget import budget_for
from odin.services.checkpoints import Checkpoint, save_checkpoint
from odin.services.findings import LoopContext, record_qa_round
from odin.services.tasks import ensure_not_superseded, record_event, transition

log = structlog.get_logger()

ROLE = "qa"
QA_STARTED_CHECKPOINT = "qa.agent_started"
QA_OUTCOME_CHECKPOINT = "qa.outcome"
# Findings listed in the round-limit comment (the rest are counted).
MAX_LISTED_FINDINGS = 10


class QAOutcome(BaseModel):
    """A finished QA run whose comment / state change is still to be done (checkpointed)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["verdict", "limit", "failed", "no_checks"]
    end: RunEnd
    failure: str | None = None
    tested_sha: str = ""
    spent_usd: float
    budget_usd: float
    payload: dict[str, Any]
    checks: list[dict[str, Any]] = []
    # The validated report (``QAReport`` dump), for a verdict.
    report: dict[str, Any] | None = None

    @classmethod
    def from_checkpoint(cls, checkpoint: Checkpoint | None) -> "QAOutcome | None":
        """None unless ``checkpoint`` is a well-formed outcome (Odin wrote it; still checked)."""
        if checkpoint is None or checkpoint.name != QA_OUTCOME_CHECKPOINT:
            return None
        try:
            outcome = cls.model_validate(dict(checkpoint.data))
            if outcome.kind == "verdict":
                QAReport.model_validate(outcome.report)
                [CheckRun.from_dict(c) for c in outcome.checks]
        except (ValidationError, ValueError, KeyError, TypeError):
            return None
        return outcome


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
    """Check the developer's work (module docstring). Raises ``SandboxError`` / GitHub errors for
    infrastructure before the QA agent starts, ``TaskSuperseded`` when the task changed before a
    comment or state change. Caller commits."""
    if task.state is not TaskState.QA_IN_PROGRESS:
        raise ValueError(f"task {task.id} is {task.state}, expected QA_IN_PROGRESS")
    if session.is_modified(task):
        raise ValueError(f"task {task.id} has unflushed changes; the QA step needs a clean task")
    loop = loop or LoopContext()
    claimed_version = task.version
    repo = task.repository
    budget = budget_for(settings, repo)
    remaining = budget - spent_usd

    pending = QAOutcome.from_checkpoint(checkpoint)
    if checkpoint is not None and pending is None:
        # Decision 22: an earlier attempt started the QA agent and never recorded an outcome.
        run = checkpoint.data.get("run_id")
        log.warning("qa.interrupted", task_id=task.id, run_id=run, checkpoint=checkpoint.name)
        pending = QAOutcome(
            kind="failed", end=RunEnd.FAILED, failure="qa_interrupted", spent_usd=spent_usd, budget_usd=budget,
            payload={"run_id": run if isinstance(run, str) else None, "resumed_from_checkpoint": True},
        )  # fmt: skip
        await _finish(session, task, github, settings, claimed_version, pending, loop)
        return
    if pending is not None:
        log.info("qa.resuming", task_id=task.id, kind=pending.kind)
        await _finish(session, task, github, settings, claimed_version, pending, loop)
        return
    if remaining <= 0:
        stop = QAOutcome(kind="limit", end=RunEnd.BUDGET, spent_usd=spent_usd, budget_usd=budget,
                         payload={"ran": False, "spent_usd": round(spent_usd, 6)})  # fmt: skip
        await _finish(session, task, github, settings, claimed_version, stop, loop)
        return

    # -- slow work: GitHub reads and the sandbox (no DB statement before they end) -----------------
    docs: list[str] = []
    if settings.agent_docs_required:
        found = await github.find_agent_docs(
            repo.full_name, settings.agent_docs_files, min_bytes=settings.agent_docs_min_bytes
        )
        docs = [f.path for f in ready_docs(found, settings.agent_docs_min_bytes)]
    snapshot = trusted_view(await github.get_issue_snapshot(repo.full_name, task.issue_number), settings)
    source = deps.source(settings, repo.full_name, await github.git_token())
    spec = WorkspaceSpec(
        task_id=task.id, run_id=run_id, issue_number=task.issue_number, default_branch=repo.default_branch,
        source=source,
        overrides=SandboxOverrides(image=repo.sandbox_image, install_command=repo.install_command,
                                   test_command=repo.test_command),
        llm_budget_usd=remaining,
    )  # fmt: skip
    ws = await deps.sandbox.create(spec)
    try:
        outcome = await _run(ws, deps, settings, task, snapshot, docs, loop, spent_usd, budget, run_id)
    finally:
        await asyncio.shield(_cleanup(ws, ROLE))
    log.info("qa.run_ended", task_id=task.id, run_id=run_id, kind=outcome.kind, end=outcome.end.value,
             failure=outcome.failure)  # fmt: skip
    await save_checkpoint(QA_OUTCOME_CHECKPOINT, outcome.model_dump(mode="json"))
    await _finish(session, task, github, settings, claimed_version, outcome, loop)


async def _run(
    ws: Workspace, deps: DeveloperDeps, settings: Settings, task: Task, snapshot: IssueSnapshot, docs: Sequence[str],
    loop: LoopContext, spent_usd: float, budget: float, run_id: str,
) -> QAOutcome:  # fmt: skip
    base = {"run_id": run_id, "budget_usd": budget, "tested_sha": ws.head_sha, "expected_sha": task.head_sha}

    def outcome(kind: Literal["verdict", "limit", "failed", "no_checks"], end: RunEnd, **kw: Any) -> QAOutcome:
        payload = base | kw.pop("payload", {})
        cost = kw.pop("cost", 0.0)
        return QAOutcome(kind=kind, end=end, tested_sha=ws.head_sha, spent_usd=spent_usd + cost, budget_usd=budget,
                         payload=payload | {"spent_usd": round(spent_usd + cost, 6)}, **kw)  # fmt: skip

    if not ws.resumed:
        # The developer pushed the branch; GitHub not showing it yet (or a hiccup) is retried by the
        # worker: nothing was spent (review L3).
        raise SandboxInfraError(f"branch {ws.branch} not found on GitHub", transient=True)
    if task.head_sha and task.head_sha != ws.head_sha:
        # G2: QA approves only the commit the developer pushed. Someone else moved the branch: stop
        # before any token is spent; never adopt the other head silently.
        log.warning("qa.branch_moved", task_id=task.id, expected=task.head_sha, found=ws.head_sha)
        return outcome("failed", RunEnd.FAILED, failure="branch_moved")
    try:
        checks = resolve_checks(task.repository.checks, settings.qa_checks, ws.profile.test_command)
    except ValueError as exc:
        log.warning("qa.invalid_repository_checks", task_id=task.id, error=str(exc))
        checks = {}
    if not checks:
        return outcome("no_checks", RunEnd.FAILED)
    binary = await deps.installer.install(ws)
    runs = await _run_checks(ws, settings, checks)
    rules = qa_system_prompt(
        repository=task.repository.full_name, branch=ws.branch, sha=ws.head_sha, base_sha=ws.base_sha,
        agent_docs=docs, workspace=settings.sandbox_workspace_dir,
    )  # fmt: skip
    prompt = qa_user_prompt(snapshot, task.validated_requirements, settings, checks=checks,
                            developer_summary=loop.developer_summary,
                            prior=loop.open_findings + loop.standing_disputes)  # fmt: skip
    await ws.exec(remove_file_command(REPORT_FILE), timeout=settings.sandbox_docker_timeout_seconds)
    await ws.write_file(SYSTEM_FILE, rules.encode())
    await ws.write_file(PROMPT_FILE, prompt.encode())
    before = await ws.exec(GIT_STATE_COMMAND, timeout=settings.sandbox_docker_timeout_seconds)
    check_dicts = [r.as_dict() for r in runs]
    # Decision 22: from here on Odin never runs QA's Claude Code again by itself (claim-checked).
    await save_checkpoint(QA_STARTED_CHECKPOINT, {"run_id": run_id}, required=True)
    exited: ExecResult | None = None
    try:
        command = claude_command(binary, settings, model=settings.qa_model, max_turns=settings.qa_max_turns)
        exited = await ws.exec(command, timeout=settings.qa_timeout_seconds)
        summary, _ = await _read_stream(ws, 1)
        events = await _gateway_events(ws)
        after = await ws.exec(GIT_STATE_COMMAND, timeout=settings.sandbox_docker_timeout_seconds)
        changed = _repository_changed(ws, task, before, after)
        report, report_error = await _read_report(ws, settings)
        ledger = await ws.llm_ledger()
        cost = await _report_usage(ledger.usage, ROLE)
        end = classify_run(
            timed_out=exited.timed_out, exit_code=exited.exit_code, summary=summary or StreamSummary(),
            over_budget=budget_refused(ledger.budget_stop),
        )  # fmt: skip
    except SandboxSecurityError:
        raise
    except Exception as exc:
        # The QA agent started: no retry (decision 22). Count what the gateway recorded.
        log.error("qa.run_broken", container=ws.name, exc_info=True)
        cost, over = 0.0, False
        try:
            ledger = await ws.llm_ledger()
            cost = await _report_usage(ledger.usage, ROLE)
            over = budget_refused(ledger.budget_stop)
        except Exception:
            log.warning("qa.usage_unreadable", container=ws.name, exc_info=True)
        error = printable(redact_secrets(f"{type(exc).__name__}: {exc}"))[:500]
        if over:
            return outcome("limit", RunEnd.BUDGET, cost=cost, checks=check_dicts, payload={"error": error})
        return outcome("failed", RunEnd.FAILED, failure="qa_error", cost=cost, checks=check_dicts,
                       payload={"error": error})  # fmt: skip
    payload: dict[str, Any] = {
        "exit_code": exited.exit_code, "timed_out": exited.timed_out,
        "duration_seconds": round(exited.duration_seconds, 1), "repository_changed": changed,
        "gateway_refusals": [{"status": e.get("status"), "reason": e.get("reason")}
                             for e in events if e.get("event") == "refused"][-10:],
        **(summary or StreamSummary()).as_payload(),
    }  # fmt: skip
    if end in LIMIT_ENDS:
        return outcome("limit", end, cost=cost, checks=check_dicts, payload=payload)
    if end is RunEnd.FAILED:
        return outcome("failed", end, failure="qa_error", cost=cost, checks=check_dicts, payload=payload)
    if report is None:
        return outcome("failed", RunEnd.FAILED, failure="qa_report_invalid", cost=cost, checks=check_dicts,
                       payload=payload | {"report_error": report_error})  # fmt: skip
    return outcome("verdict", end, cost=cost, checks=check_dicts, report=report.model_dump(mode="json"),
                   payload=payload)  # fmt: skip


async def _run_checks(ws: Workspace, settings: Settings, checks: Mapping[str, str]) -> list[CheckRun]:
    """Odin's own run of the install command and every check (decision 25), on the clean checkout,
    before any agent touches the sandbox. Output kept as a cleaned tail."""
    runs: list[CheckRun] = []
    limit = settings.qa_output_tail_chars
    install = ws.profile.install_command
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


def _repository_changed(ws: Workspace, task: Task, before: ExecResult, after: ExecResult) -> bool:
    """Did HEAD or the files change during QA's run? Audit only (``qa.repository_changed``): the QA
    sandbox is never exported or pushed, so such changes never reach the branch (S1)."""
    if before.ok and after.ok and before.stdout == after.stdout:
        return False
    log.warning("qa.repository_changed", task_id=task.id, container=ws.name)
    return True


async def _read_report(ws: Workspace, settings: Settings) -> tuple[QAReport | None, str | None]:
    try:
        raw = await ws.read_file(REPORT_FILE)
        return parse_report(raw, max_bytes=settings.qa_report_max_bytes, tested_sha=ws.head_sha), None
    except FileNotFoundError:
        return None, "no report file"
    except InvalidAgentFile as exc:
        return None, exc.reason
    except SandboxError as exc:
        # e.g. larger than ODIN_SANDBOX_MAX_FILE_BYTES, or not a regular file
        return None, printable(redact_secrets(str(exc)))[:300]


# -- the outward part ---------------------------------------------------------------------------------


async def _finish(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    outcome: QAOutcome, loop: LoopContext,
) -> None:  # fmt: skip
    repo = task.repository
    label = code_span(repo.trigger_label)
    branch_span = code_span(branch_for_issue(task.issue_number))
    progress = Progress(branch_span, pushed=True, commits=0, unknown=True)
    payload = dict(outcome.payload)
    if payload.pop("repository_changed", False):
        record_event(session, task, "qa.repository_changed", {"tested_sha": outcome.tested_sha,
                                                              "run_id": payload.get("run_id")})  # fmt: skip

    if outcome.kind == "no_checks":
        body = f"{CLARIFICATION_MARKER}\n" + render_no_checks(settings.no_checks_comment_template(), label=label)
        await _comment(session, task, github, claimed_version, body, "qa_no_checks")
        record_event(session, task, "qa.no_checks", payload)
        await transition(session, task, TaskState.BLOCKED, "QA: no checks configured or detected")
        return

    if outcome.kind == "limit":
        reason = stop_reason_text(outcome.end, timeout_seconds=settings.qa_timeout_seconds,
                                  max_turns=settings.qa_max_turns, agent="QA ")  # fmt: skip
        text = render_stopped(settings.stopped_comment_template(), reason=reason, spent_usd=outcome.spent_usd,
                              budget_usd=outcome.budget_usd, progress=progress, label=label)  # fmt: skip
        await _comment(session, task, github, claimed_version, f"{CLARIFICATION_MARKER}\n{text}",
                       f"qa_{outcome.end.value}")  # fmt: skip
        record_event(session, task, "qa.stopped", payload | {"end": outcome.end.value})
        await transition(session, task, TaskState.BLOCKED, f"QA stopped: {reason}")
        return

    if outcome.kind == "failed":
        failure = outcome.failure or "qa_error"
        text = render_failed(settings.failed_comment_template(), failure=failure, spent_usd=outcome.spent_usd,
                             budget_usd=outcome.budget_usd, progress=progress, label=label)  # fmt: skip
        await _comment(session, task, github, claimed_version, f"{CLARIFICATION_MARKER}\n{text}", "qa_failed")
        record_event(session, task, "qa.failed", payload | {"failure": failure})
        await transition(session, task, TaskState.BLOCKED, f"QA failed: {failure}")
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
        await _comment(session, task, github, claimed_version, body, "qa_environment")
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
        # Spec §8 / scenario F: the branch is already pushed (decision 26); list what is open.
        body = f"{CLARIFICATION_MARKER}\n" + render_round_limit(
            settings.round_limit_comment_template(), rounds=task.fix_iterations,
            findings=_findings_list(verdict), progress=_progress_line(branch_span), label=label,
        )  # fmt: skip
        await _comment(session, task, github, claimed_version, body, "qa_round_limit")
        await _record_round(session, task, sha, verdict, round_report)
        record_event(session, task, "qa.round_limit", event | {"max_fix_iterations": limit})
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


async def _comment(
    session: AsyncSession, task: Task, github: GitHubGateway, claimed_version: int, body: str, kind: str
) -> None:
    await ensure_not_superseded(session, task.id, claimed_version)
    comment_id = await github.create_issue_comment(task.repository.full_name, task.issue_number, body)
    session.add(Clarification(task_id=task.id, kind=kind, github_comment_id=comment_id, body=body))


async def _record_round(
    session: AsyncSession, task: Task, sha: str, verdict: Verdict, report: dict[str, Any], *,
    resolve_earlier: bool = True,
) -> None:  # fmt: skip
    """After the last version check (an ORM change before it would autoflush and look like a
    supersession): the approval and the findings. ``sha`` is ``task.head_sha`` (or the branch head
    when the task had none yet; ``_run`` refuses a moved branch)."""
    await record_qa_round(session, task, sha=sha, verdict=verdict, report=report, resolve_earlier=resolve_earlier)
    if task.head_sha is None:
        task.head_sha = sha


def _round_report(outcome: QAOutcome, verdict: Verdict) -> dict[str, Any]:
    return {
        "odin_checks": outcome.checks,
        "qa": outcome.report,
        "rejected": [{"id": r.id, "reason": r.reason} for r in verdict.rejected],
        "environment": verdict.environment,
        "run": {k: v for k, v in outcome.payload.items() if k != "repository_changed"},
    }


def _progress_line(branch_span: str) -> str:
    return f"The work so far is on the branch {branch_span}."


def _inert(summary: str) -> str:
    """Agent text as one inert line in a public comment: the context validator's hardening (no HTML,
    links, mentions or cross-references), backticks as apostrophes (no code span pairing with the
    ids'), and emphasis characters escaped."""
    text = sanitize_question(summary.replace("`", "'"), 200)
    return re.sub(r"([*_~])", r"\\\1", text)


def _findings_list(verdict: Verdict) -> str:
    """The open blocking findings as a Markdown list: ids and locations as code spans, the summary
    hardened like the context validator's questions (agent text in a public comment)."""
    lines = []
    for f in verdict.blocking[:MAX_LISTED_FINDINGS]:
        where = ""
        if f.file:
            loc = f"{f.file}:{f.line}" if f.line else f.file
            where = f" ({code_span(loc[:200])})"
        lines.append(f"- {code_span(f.id)}{where}: {_inert(f.summary)}")
    more = len(verdict.blocking) - MAX_LISTED_FINDINGS
    if more > 0:
        lines.append(f"- and {more} more (in Odin's task log)")
    return "\n".join(lines) or "- (none listed)"
