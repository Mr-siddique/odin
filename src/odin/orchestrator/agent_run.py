"""What the read-only agent steps share (QA, ADR-0018; the senior reviewer, ADR-0019), plus the
sandbox helpers the developer step uses too.

``run_agent_step`` is the outer shell of a QA or review step (state QA_IN_PROGRESS /
REVIEW_IN_PROGRESS; caller commits):

1. Decision 22: the role's outcome checkpoint finishes without a run; any other checkpoint (the
   ``<role>.agent_started`` marker without an outcome) = interrupted: failed comment + BLOCKED, never
   a re-run.
2. The role's precondition, if any (the reviewer's: QA approved this head, G2).
3. Budget left = task budget - spend so far. None left: stopped comment + BLOCKED, no sandbox.
4. Slow work, no database statement yet (ADR-0012): GitHub reads (agent guides, the issue with
   trusted comments only, an installation token), then a fresh sandbox cloned from the pushed branch
   ``odin/issue-<n>`` with the run's LLM gateway (budget = what is left). The branch missing is
   transient (retried by the worker, nothing spent); its head not being ``task.head_sha`` is
   ``branch_moved``: failed comment + BLOCKED before any agent (G2). The repository's sandbox files
   missing/invalid or its image failing to build (decision 31, ``RepoEnvironmentError``): comment +
   BLOCKED, no agent (``orchestrator.environment``). Then the role's own work
   (``run``), which ends in ``run_readonly_agent``; the sandbox is always destroyed and its usage
   reported. The outcome is checkpointed (``<role>.outcome``): a failed comment or commit is retried
   without another run.
5. The role's ``finish`` (``finish_stop_or_failure`` covers the limit and failure outcomes both
   roles share).
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

import structlog
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.claude_code import (
    PROMPT_FILE,
    STREAM_TAIL_FILE,
    SYSTEM_FILE,
    TAIL_COMMAND,
    StreamSummary,
    budget_refused,
    classify_run,
    claude_command,
    parse_stream,
    result_text,
)
from odin.agents.claude_qa import GIT_STATE_COMMAND, remove_file_command, report_repair_prompt
from odin.agents.usage import report_usage
from odin.config import Settings
from odin.db.models import Task
from odin.domain.agent_docs import ready_docs
from odin.domain.developer import LIMIT_ENDS, Progress, RunEnd, render_failed, render_stopped, stop_reason_text
from odin.domain.qa import (
    CheckRun,
    Finding,
    Floor,
    InvalidAgentFile,
    PriorFinding,
    QAReport,
    floor_violation,
    parse_report,
    report_floor,
)
from odin.domain.resume import NOT_RESUMABLE_FAILURES, RESUME_POINT_EVENT, ResumePoint
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway, IssueSnapshot
from odin.orchestrator.comments import CLARIFICATION_MARKER, code_span, post_and_record
from odin.orchestrator.context import sanitize_question, trusted_view
from odin.orchestrator.environment import block_on_environment
from odin.redaction import printable, redact_secrets
from odin.sandbox.clone import branch_for_issue
from odin.sandbox.errors import RepoEnvironmentError, SandboxError, SandboxInfraError, SandboxSecurityError
from odin.sandbox.gateway import GatewayLedger, GatewayUsage
from odin.sandbox.protocols import ExecResult, Workspace, WorkspaceSpec
from odin.services.budget import budget_for
from odin.services.checkpoints import Checkpoint, checkpoint_scope, save_checkpoint
from odin.services.findings import LoopContext
from odin.services.tasks import record_event, transition

if TYPE_CHECKING:
    from odin.orchestrator.develop import DeveloperDeps

log = structlog.get_logger()

# Findings listed in a round-limit comment (the rest are counted).
MAX_LISTED_FINDINGS = 10

OutcomeKind = Literal["verdict", "limit", "failed", "no_checks"]


@dataclass(frozen=True)
class AgentLimits:
    model: str
    max_turns: int
    timeout_seconds: float


@dataclass(frozen=True)
class AgentRole:
    """One read-only agent role. ``name``: usage role and failure prefix (``qa``, ``reviewer``);
    ``prefix``: log, event and comment-kind prefix (``qa``, ``review``); ``title``: in transition
    reasons and errors (``QA``, ``review``); ``agent``: whose limit, in the stopped comment."""

    name: str
    prefix: str
    title: str
    agent: str
    state: TaskState
    started_checkpoint: str
    outcome_checkpoint: str
    report_file: str
    report_model: type[QAReport]
    limits: Callable[[Settings], AgentLimits]
    # The report's shape as the role's prompt shows it, for a report repair call (ADR-0023).
    report_example: Mapping[str, Any] = field(default_factory=dict)


class AgentOutcome(BaseModel):
    """A finished QA or review run whose comment / state change is still to be done (checkpointed)."""

    model_config = ConfigDict(extra="forbid")

    kind: OutcomeKind
    end: RunEnd
    failure: str | None = None
    tested_sha: str = ""
    spent_usd: float
    budget_usd: float
    payload: dict[str, Any]
    checks: list[dict[str, Any]] = []
    # The validated report (``QAReport`` / ``ReviewReport`` dump), for a verdict.
    report: dict[str, Any] | None = None

    @classmethod
    def from_checkpoint(cls, checkpoint: Checkpoint | None, role: AgentRole) -> "AgentOutcome | None":
        """None unless ``checkpoint`` is a well-formed outcome of ``role`` (Odin wrote it; still
        checked)."""
        if checkpoint is None or checkpoint.name != role.outcome_checkpoint:
            return None
        try:
            outcome = cls.model_validate(dict(checkpoint.data))
            if outcome.kind == "verdict":
                role.report_model.model_validate(outcome.report)
                [CheckRun.from_dict(c) for c in outcome.checks]
        except (ValidationError, ValueError, KeyError, TypeError):
            return None
        return outcome


class OutcomeFactory(Protocol):
    def __call__(self, kind: OutcomeKind, end: RunEnd, **kw: Any) -> AgentOutcome: ...


def outcome_factory(
    ws: Workspace, task: Task, *, spent_usd: float, budget: float, run_id: str,
    checks: Sequence[dict[str, Any]] = (), payload: dict[str, Any] | None = None,
) -> OutcomeFactory:  # fmt: skip
    """Builds the run's ``AgentOutcome``s: the tested commit, the spend so far plus ``cost``, the
    run's base payload plus ``payload``, and Odin's ``checks`` (QA's own check runs)."""
    base = {"run_id": run_id, "budget_usd": budget, "tested_sha": ws.head_sha, "expected_sha": task.head_sha}
    base |= payload or {}

    def outcome(kind: OutcomeKind, end: RunEnd, **kw: Any) -> AgentOutcome:
        extra = base | kw.pop("payload", {})
        cost = kw.pop("cost", 0.0)
        return AgentOutcome(kind=kind, end=end, tested_sha=ws.head_sha, spent_usd=spent_usd + cost, budget_usd=budget,
                            checks=list(checks), payload=extra | {"spent_usd": round(spent_usd + cost, 6)},
                            **kw)  # fmt: skip

    return outcome


@dataclass(frozen=True)
class AgentRun:
    """What a role's ``run`` gets inside the sandbox (the shell already checked the branch)."""

    ws: Workspace
    deps: "DeveloperDeps"
    settings: Settings
    task: Task
    role: AgentRole
    snapshot: IssueSnapshot
    docs: Sequence[str]
    loop: LoopContext
    spent_usd: float
    budget: float
    run_id: str

    def outcomes(
        self, *, checks: Sequence[dict[str, Any]] = (), payload: dict[str, Any] | None = None
    ) -> OutcomeFactory:
        return outcome_factory(self.ws, self.task, spent_usd=self.spent_usd, budget=self.budget, run_id=self.run_id,
                               checks=checks, payload=payload)  # fmt: skip

    async def agent(self, *, binary: str, rules: str, prompt: str, outcome: OutcomeFactory) -> AgentOutcome:
        return await run_readonly_agent(self.ws, self.settings, self.task, role=self.role, binary=binary, rules=rules,
                                        prompt=prompt, run_id=self.run_id, outcome=outcome)  # fmt: skip


Precheck = Callable[[Task, LoopContext], tuple[str, dict[str, Any]] | None]
RunFn = Callable[[AgentRun], Awaitable[AgentOutcome]]
FinishFn = Callable[[AsyncSession, Task, GitHubGateway, Settings, int, AgentOutcome, LoopContext], Awaitable[None]]


async def run_agent_step(
    session: AsyncSession, task: Task, github: GitHubGateway, deps: "DeveloperDeps", settings: Settings, *,
    role: AgentRole, spent_usd: float, run_id: str, checkpoint: Checkpoint | None, loop: LoopContext | None,
    run: RunFn, finish: FinishFn, precheck: Precheck | None = None,
) -> None:  # fmt: skip
    """The outer shell of a QA or review step (module docstring). Raises ``SandboxError`` / GitHub
    errors for infrastructure before the agent starts, ``TaskSuperseded`` when the task changed
    before a comment or state change. Caller commits. ``precheck`` returns ``(failure, payload)`` to
    refuse the step before any sandbox."""
    if task.state is not role.state:
        raise ValueError(f"task {task.id} is {task.state}, expected {role.state.value}")
    if session.is_modified(task):
        raise ValueError(f"task {task.id} has unflushed changes; the {role.title} step needs a clean task")
    loop = loop or LoopContext()
    claimed_version = task.version
    repo = task.repository
    budget = budget_for(settings, repo)
    remaining = budget - spent_usd

    pending = AgentOutcome.from_checkpoint(checkpoint, role)
    refused = None
    if checkpoint is not None and pending is None:
        # Decision 22: an earlier attempt started the agent and never recorded an outcome.
        prior_run = checkpoint.data.get("run_id")
        log.warning(f"{role.prefix}.interrupted", task_id=task.id, run_id=prior_run, checkpoint=checkpoint.name)
        pending = AgentOutcome(
            kind="failed", end=RunEnd.FAILED, failure=f"{role.name}_interrupted", spent_usd=spent_usd,
            budget_usd=budget,
            payload={"run_id": prior_run if isinstance(prior_run, str) else None, "resumed_from_checkpoint": True},
        )  # fmt: skip
    elif pending is not None:
        log.info(f"{role.prefix}.resuming", task_id=task.id, kind=pending.kind)
    elif precheck is not None and (refused := precheck(task, loop)) is not None:
        failure, payload = refused
        pending = AgentOutcome(kind="failed", end=RunEnd.FAILED, failure=failure, spent_usd=spent_usd,
                               budget_usd=budget, payload=payload)  # fmt: skip
    elif remaining <= 0:
        pending = AgentOutcome(kind="limit", end=RunEnd.BUDGET, spent_usd=spent_usd, budget_usd=budget,
                               payload={"ran": False, "spent_usd": round(spent_usd, 6)})  # fmt: skip
    if pending is not None:
        await finish(session, task, github, settings, claimed_version, pending, loop)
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
        source=source, llm_budget_usd=remaining,
    )  # fmt: skip
    try:
        ws = await deps.sandbox.create(spec)
    except RepoEnvironmentError as exc:
        # Decision 31: the repository's sandbox files or image; before any agent, zero tokens.
        log.warning(f"{role.prefix}.environment_failed", task_id=task.id, kind=exc.kind, error=str(exc))
        await block_on_environment(session, task, github, settings, claimed_version, exc, step=role.prefix)
        return
    try:
        ctx = AgentRun(ws=ws, deps=deps, settings=settings, task=task, role=role, snapshot=snapshot, docs=docs,
                       loop=loop, spent_usd=spent_usd, budget=budget, run_id=run_id)  # fmt: skip
        outcome = await _checked_run(ctx, run)
    finally:
        await asyncio.shield(cleanup_workspace(ws, role.name, role.prefix))
    log.info(f"{role.prefix}.run_ended", task_id=task.id, run_id=run_id, kind=outcome.kind, end=outcome.end.value,
             failure=outcome.failure)  # fmt: skip
    await save_checkpoint(role.outcome_checkpoint, outcome.model_dump(mode="json"))
    await finish(session, task, github, settings, claimed_version, outcome, loop)


async def _checked_run(ctx: AgentRun, run: RunFn) -> AgentOutcome:
    ws, task = ctx.ws, ctx.task
    if not ws.resumed:
        # The developer pushed the branch; GitHub not showing it yet (or a hiccup) is retried by the
        # worker: nothing was spent (review L3).
        raise SandboxInfraError(f"branch {ws.branch} not found on GitHub", transient=True)
    if task.head_sha and task.head_sha != ws.head_sha:
        # G2: only the commit the developer pushed (and QA approved, for the reviewer) is checked.
        # Someone else moved the branch: stop before any token; never adopt the other head silently.
        log.warning(f"{ctx.role.prefix}.branch_moved", task_id=task.id, expected=task.head_sha, found=ws.head_sha)
        return ctx.outcomes()("failed", RunEnd.FAILED, failure="branch_moved")
    return await run(ctx)


async def run_readonly_agent(
    ws: Workspace, settings: Settings, task: Task, *, role: AgentRole, binary: str, rules: str, prompt: str,
    run_id: str, outcome: OutcomeFactory,
) -> AgentOutcome:  # fmt: skip
    """The agent run QA and the reviewer share (ADR-0019): Odin's rules and the task written into
    the sandbox, the git state recorded, the required ``role.started_checkpoint`` (decision 22: from
    here on the agent is never re-run by Odin), Claude Code with the developer's hardened flags and
    the role's model/limits, then the git state compared (audit only: nothing from this sandbox is
    ever exported), the report at ``role.report_file`` validated strictly (``role.report_model``),
    usage reported per gateway record as ``role.name``. Failures after the start are outcomes
    (``<name>_error``, ``<name>_report_invalid``), never retried."""
    limits = role.limits(settings)
    await ws.exec(remove_file_command(role.report_file), timeout=settings.sandbox_docker_timeout_seconds)
    await ws.write_file(SYSTEM_FILE, rules.encode())
    await ws.write_file(PROMPT_FILE, prompt.encode())
    before = await ws.exec(GIT_STATE_COMMAND, timeout=settings.sandbox_docker_timeout_seconds)
    # Decision 22: from here on Odin never runs this agent again by itself (claim-checked). A report
    # repair (ADR-0023) is part of this same run, before the sandbox is destroyed.
    await save_checkpoint(role.started_checkpoint, {"run_id": run_id}, required=True)
    exited: ExecResult | None = None
    repairs: list[dict[str, Any]] = []
    try:
        # The session is kept (in the sandbox's home, destroyed with it) so a repair can resume it.
        command = claude_command(binary, settings, model=limits.model, max_turns=limits.max_turns,
                                 persist_session=True)  # fmt: skip
        exited = await ws.exec(command, timeout=limits.timeout_seconds)
        summary, _ = await read_stream(ws, 1, role.prefix)
        report, report_error = await read_report(ws, settings, role.report_file, role.report_model)
        ledger = await ws.llm_ledger()
        end = classify_run(
            timed_out=exited.timed_out, exit_code=exited.exit_code, summary=summary or StreamSummary(),
            over_budget=budget_refused(ledger.budget_stop),
        )  # fmt: skip
        if end is RunEnd.COMPLETED and report is None and settings.report_repair_attempts > 0:
            # Decision 33: a formatting slip never stops the pipeline by itself.
            fixed = await repair_report(
                ws, settings, task, role=role, binary=binary, prompt=prompt, error=report_error or "invalid report",
                session_id=(summary or StreamSummary()).session_id, attempts=repairs,
            )  # fmt: skip
            report, report_error, ledger = fixed.report, fixed.error, fixed.ledger
            if fixed.over_budget:
                end = RunEnd.BUDGET
        events = await gateway_events(ws, role.prefix)
        # After any repair: the git state covers the repair calls too (audit; nothing is exported).
        after = await ws.exec(GIT_STATE_COMMAND, timeout=settings.sandbox_docker_timeout_seconds)
        changed = repository_changed(ws, task, before, after, role.prefix)
        cost = await report_gateway_usage(ledger.usage, role.name)
    except SandboxSecurityError:
        raise
    except Exception as exc:
        # The agent started: no retry (decision 22). Count what the gateway recorded.
        log.error(f"{role.prefix}.run_broken", container=ws.name, exc_info=True)
        cost, over = 0.0, False
        try:
            ledger = await ws.llm_ledger()
            cost = await report_gateway_usage(ledger.usage, role.name)
            over = budget_refused(ledger.budget_stop)
        except Exception:
            log.warning(f"{role.prefix}.usage_unreadable", container=ws.name, exc_info=True)
        error = printable(redact_secrets(f"{type(exc).__name__}: {exc}"))[:500]
        broken: dict[str, Any] = {"error": error}
        if repairs:
            broken["report_repairs"] = repairs  # R7: the repair audit survives a broken sandbox
        if over:
            return outcome("limit", RunEnd.BUDGET, cost=cost, payload=broken)
        return outcome("failed", RunEnd.FAILED, failure=f"{role.name}_error", cost=cost, payload=broken)
    payload: dict[str, Any] = {
        "exit_code": exited.exit_code, "timed_out": exited.timed_out,
        "duration_seconds": round(exited.duration_seconds, 1), "repository_changed": changed,
        "gateway_refusals": [{"status": e.get("status"), "reason": e.get("reason")}
                             for e in events if e.get("event") == "refused"][-10:],
        **(summary or StreamSummary()).as_payload(),
    }  # fmt: skip
    if repairs:
        payload["report_repairs"] = repairs
    if end in LIMIT_ENDS:
        return outcome("limit", end, cost=cost, payload=payload)
    if end is RunEnd.FAILED:
        return outcome("failed", end, failure=f"{role.name}_error", cost=cost, payload=payload)
    if report is None:
        return outcome("failed", RunEnd.FAILED, failure=f"{role.name}_report_invalid", cost=cost,
                       payload=payload | {"report_error": report_error})  # fmt: skip
    return outcome("verdict", end, cost=cost, report=report.model_dump(mode="json"), payload=payload)


@dataclass(frozen=True)
class RepairResult:
    report: QAReport | None
    error: str | None
    ledger: GatewayLedger
    over_budget: bool = False


async def _original_floor(ws: Workspace, report_file: str) -> Floor | None:
    """The agent's own report as it left it, read once before any repair (R1); None if missing,
    unreadable or not a JSON object."""
    try:
        return report_floor(await ws.read_file(report_file))
    except (FileNotFoundError, SandboxError):
        return None


async def repair_report(
    ws: Workspace, settings: Settings, task: Task, *, role: AgentRole, binary: str, prompt: str, error: str,
    session_id: str | None, attempts: list[dict[str, Any]],
) -> RepairResult:  # fmt: skip
    """Decision 33 (ADR-0023): the agent finished normally but its report is missing or invalid. Up
    to ``ODIN_REPORT_REPAIR_ATTEMPTS`` short follow-up Claude Code calls in the same sandbox (same
    gateway and budget, the role's model and rules, ``ODIN_REPORT_REPAIR_MAX_TURNS`` /
    ``ODIN_REPORT_REPAIR_TIMEOUT_SECONDS``), each told Odin's validation errors and the schema and to
    rewrite only the report file.

    - ``--resume`` of the agent's session when its id is known. A resumed call that FAILED is redone
      at once as a fresh call within the attempt; one that ended otherwise without completing (time,
      turns) makes later attempts fresh (R6).
    - After every call the report is read and checked against the ORIGINAL report's floor (R1,
      ``domain.qa.floor_violation``): a repair may never be more permissive than what the agent first
      wrote, and with no readable original a fresh call may only request changes. A valid report ends
      the repair at once, so a fresh call never overwrites one (R5).
    - Every attempt is appended to ``attempts`` (caller-owned, so the audit survives an exception,
      R7) for the ``<role>.report_repair`` events (Odin's own strings only)."""
    limits = role.limits(settings)
    floor = await _original_floor(ws, role.report_file)
    ledger = await ws.llm_ledger()
    resume = session_id
    for attempt in range(1, settings.report_repair_attempts + 1):
        if budget_refused(ledger.budget_stop):
            return RepairResult(None, error, ledger, over_budget=True)
        entry: dict[str, Any] = {"attempt": attempt, "errors": error}
        attempts.append(entry)
        modes: list[str | None] = [resume, None] if resume else [None]
        end = RunEnd.FAILED
        for mode in modes:
            text = report_repair_prompt(report_file=role.report_file, errors=[error], example=role.report_example,
                                        resumed=mode is not None, task_prompt=prompt)  # fmt: skip
            await ws.write_file(PROMPT_FILE, text.encode())
            command = claude_command(binary, settings, model=limits.model, max_turns=settings.report_repair_max_turns,
                                     persist_session=True, resume=mode)  # fmt: skip
            entry["mode"] = "resume" if mode is not None else "fresh"
            exited = await ws.exec(command, timeout=settings.report_repair_timeout_seconds)
            summary, _ = await read_stream(ws, 1, role.prefix)
            ledger = await ws.llm_ledger()
            end = classify_run(
                timed_out=exited.timed_out, exit_code=exited.exit_code, summary=summary or StreamSummary(),
                over_budget=budget_refused(ledger.budget_stop),
            )  # fmt: skip
            entry["end"] = end.value
            if end is RunEnd.BUDGET:
                entry["outcome"] = "budget"
                return RepairResult(None, error, ledger, over_budget=True)
            report, new_error = await read_report(ws, settings, role.report_file, role.report_model)
            if report is not None and (violation := floor_violation(report, floor, resumed=mode is not None)):
                report, new_error = None, violation
            if report is not None:
                entry["outcome"] = "valid"
                log.info(f"{role.prefix}.report_repaired", task_id=task.id, attempt=attempt)
                return RepairResult(report, None, ledger)
            error = new_error or "invalid report"
            entry["report_error"] = error
            if mode is not None:
                resume = None if end is not RunEnd.COMPLETED else resume
                if end is RunEnd.FAILED:
                    # The session could not be resumed (or the call broke): the fresh form, same attempt.
                    log.info(f"{role.prefix}.report_repair_resume_failed", task_id=task.id, attempt=attempt)
                    entry["resume_failed"] = True
                    continue
            break
        entry["outcome"] = "invalid"
        log.warning(f"{role.prefix}.report_repair_failed", task_id=task.id, attempt=attempt, error=error)
    return RepairResult(None, error, ledger)


def repository_changed(ws: Workspace, task: Task, before: ExecResult, after: ExecResult, prefix: str) -> bool:
    """Did HEAD or the files change during the agent's run? Audit only (``<prefix>.repository_changed``):
    a QA or review sandbox is never exported or pushed, so such changes never reach the branch (S1)."""
    if before.ok and after.ok and before.stdout == after.stdout:
        return False
    log.warning(f"{prefix}.repository_changed", task_id=task.id, container=ws.name)
    return True


async def read_report(
    ws: Workspace, settings: Settings, report_file: str, model: type[QAReport]
) -> tuple[QAReport | None, str | None]:
    try:
        raw = await ws.read_file(report_file)
        report = parse_report(raw, max_bytes=settings.qa_report_max_bytes, tested_sha=ws.head_sha, model=model)
        return report, None
    except FileNotFoundError:
        return None, "no report file"
    except InvalidAgentFile as exc:
        return None, exc.reason
    except SandboxError as exc:
        # e.g. larger than ODIN_SANDBOX_MAX_FILE_BYTES, or not a regular file
        return None, printable(redact_secrets(str(exc)))[:300]


# -- sandbox helpers (the developer step uses them too) --------------------------------------------


async def report_gateway_usage(records: Sequence[GatewayUsage], role: str) -> float:
    """Report every gateway record (idempotent downstream). Returns the run's total so far."""
    for record in records:
        await report_usage(record.as_agent_usage(role))
    return sum(r.cost_usd for r in records)


async def cleanup_workspace(ws: Workspace, role: str, prefix: str) -> None:
    """Destroy the sandbox, then report its usage again (``destroy`` collects the gateway's last
    records; the ones already recorded are a no-op downstream)."""
    await ws.destroy()
    try:
        await report_gateway_usage(await ws.llm_usage(), role)
    except Exception:
        log.error(f"{prefix}.usage_after_destroy_failed", container=ws.name, exc_info=True)


async def read_stream(ws: Workspace, text_limit: int, prefix: str) -> tuple[StreamSummary | None, str]:
    """Claude Code's result from its event stream (empty if there is none; None if the sandbox
    failed while reading it, review 22 L5) and its closing message (``result_text``, for the next
    agent)."""
    try:
        tail_res = await ws.exec(TAIL_COMMAND)
        if not tail_res.ok:
            return StreamSummary(), ""
        data = await ws.read_file(STREAM_TAIL_FILE)
    except FileNotFoundError:
        return StreamSummary(), ""
    except SandboxError:
        log.warning(f"{prefix}.stream_unreadable", container=ws.name, exc_info=True)
        return None, ""
    lines = data.decode("utf-8", "replace").splitlines()
    return parse_stream(lines), result_text(lines, text_limit)


async def gateway_events(ws: Workspace, prefix: str) -> list[dict[str, object]]:
    """The gateway's recent log events, for the run's event payload only (refusals, stripped
    betas); never a decision (the sandbox can flood the log; see ``budget_refused``)."""
    try:
        return await ws.llm_gateway_events()
    except SandboxError as exc:
        log.warning(f"{prefix}.gateway_events_unreadable", container=ws.name, error=str(exc))
        return []


# -- the outward part ----------------------------------------------------------------------------


async def post_comment(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int, body: str,
    kind: str,
) -> None:  # fmt: skip
    """Post once (decision 28: ``kind`` is the marker's purpose) and record the ``Clarification``."""
    await post_and_record(session, task, github, settings, claimed_version, body, kind)


def comment_context(task: Task) -> tuple[str, str, Progress]:
    """The trigger label and the branch as code spans, and the progress line's input (the branch is
    pushed; QA and the reviewer add no commits)."""
    branch_span = code_span(branch_for_issue(task.issue_number))
    return code_span(task.repository.trigger_label), branch_span, Progress(branch_span, pushed=True, commits=0,
                                                                           unknown=True)  # fmt: skip


async def finish_stop_or_failure(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    outcome: AgentOutcome, role: AgentRole,
) -> dict[str, Any] | None:  # fmt: skip
    """What both roles do with an outcome first: a changed git state is recorded
    (``<prefix>.repository_changed``); a limit gets the stopped comment, a failure the failed comment,
    then BLOCKED (returns None). Otherwise returns the event payload for the role's own branches."""
    label, _, progress = comment_context(task)
    payload = dict(outcome.payload)
    if payload.pop("repository_changed", False):
        record_event(session, task, f"{role.prefix}.repository_changed",
                     {"tested_sha": outcome.tested_sha, "run_id": payload.get("run_id")})  # fmt: skip
    repairs = payload.pop("report_repairs", None)
    if isinstance(repairs, list):
        # Decision 33: one event per repair attempt (Odin's own error strings and outcomes).
        for attempt in repairs:
            if isinstance(attempt, dict):
                record_event(session, task, f"{role.prefix}.report_repair",
                             attempt | {"run_id": payload.get("run_id"), "tested_sha": outcome.tested_sha})  # fmt: skip
        payload["report_repair_attempts"] = len(repairs)

    if outcome.kind == "limit":
        limits = role.limits(settings)
        reason = stop_reason_text(outcome.end, timeout_seconds=limits.timeout_seconds, max_turns=limits.max_turns,
                                  agent=role.agent)  # fmt: skip
        text = render_stopped(settings.stopped_comment_template(), reason=reason, spent_usd=outcome.spent_usd,
                              budget_usd=outcome.budget_usd, progress=progress, label=label)  # fmt: skip
        await post_comment(session, task, github, settings, claimed_version, f"{CLARIFICATION_MARKER}\n{text}",
                           f"{role.prefix}_{outcome.end.value}")  # fmt: skip
        record_event(session, task, f"{role.prefix}.stopped", payload | {"end": outcome.end.value})
        await record_resume_point(session, task, role)
        await transition(session, task, TaskState.BLOCKED, f"{role.title} stopped: {reason}")
        return None

    if outcome.kind == "failed":
        failure = outcome.failure or f"{role.name}_error"
        text = render_failed(settings.failed_comment_template(), failure=failure, spent_usd=outcome.spent_usd,
                             budget_usd=outcome.budget_usd, progress=progress, label=label)  # fmt: skip
        await post_comment(session, task, github, settings, claimed_version, f"{CLARIFICATION_MARKER}\n{text}",
                           f"{role.prefix}_failed")  # fmt: skip
        record_event(session, task, f"{role.prefix}.failed", payload | {"failure": failure})
        if failure not in NOT_RESUMABLE_FAILURES:
            await record_resume_point(session, task, role)
        await transition(session, task, TaskState.BLOCKED, f"{role.title} failed: {failure}")
        return None
    return payload


async def record_resume_point(session: AsyncSession, task: Task, role: AgentRole) -> None:
    """Decision 33 (ADR-0023): this step instance blocks on its own agent's failure or stop; a
    re-trigger may resume right here if nothing it depended on changed (``domain.resume``). Called
    after the comment, right before the BLOCKED transition, so ``scope`` is the transition that
    started this step."""
    if not task.head_sha:
        return
    scope = await checkpoint_scope(session, task.id)
    point = ResumePoint(role.state, task.head_sha, task.requirements_version, scope)
    record_event(session, task, RESUME_POINT_EVENT, point.as_payload())


def progress_line(branch_span: str) -> str:
    return f"The work so far is on the branch {branch_span}."


def inert(summary: str, limit: int = 200) -> str:
    """Agent text as one inert line in a public comment: the context validator's hardening (no HTML,
    links, mentions or cross-references), backticks as apostrophes (no code span pairing with the
    ids'), and emphasis characters escaped. At most ``limit`` visible characters."""
    text = sanitize_question(summary.replace("`", "'"), limit)
    return re.sub(r"([*_~])", r"\\\1", text)


def findings_list(findings: Sequence[Finding | PriorFinding]) -> str:
    """Open blocking findings (this round's ``Finding``s, or earlier ones still open as
    ``PriorFinding``s) as a Markdown list: ids and locations as code spans, the summary hardened like
    the context validator's questions (agent text in a public comment)."""
    lines = []
    for f in findings[:MAX_LISTED_FINDINGS]:
        key = f.key if isinstance(f, PriorFinding) else f.id
        where = ""
        if f.file:
            loc = f"{f.file}:{f.line}" if f.line else f.file
            where = f" ({code_span(loc[:200])})"
        lines.append(f"- {code_span(key)}{where}: {inert(f.summary)}")
    more = len(findings) - MAX_LISTED_FINDINGS
    if more > 0:
        lines.append(f"- and {more} more (in Odin's task log)")
    return "\n".join(lines) or "- (none listed)"
