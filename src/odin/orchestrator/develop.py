"""Developer step (chunk 6b, ADR-0017; fix rounds chunk 7, ADR-0018): Claude Code implements the
issue (or answers QA's open findings) in the task's sandbox and Odin publishes ``odin/issue-<n>``.

Flow of ``run_development`` (state IMPLEMENTING or FIXING; caller commits):

0. Fix round (ADR-0018): when the latest QA round left blocking findings open (``LoopContext``, read
   by the runner), the prompt carries only those findings with their reasoning (spec §8) and Odin's
   rules ask for one answer per finding (fixed / disputed + why) in ``.git/odin/responses.json``,
   which Odin validates (``domain.qa.parse_responses``) and stores on the findings for QA's next
   round. This happens in FIXING and also in IMPLEMENTING when a BLOCKED task was resumed by the
   label (the resumed run gets the still-open findings).

1. Budget left = task budget - spend so far (decision 15). None left: comment + BLOCKED, no sandbox.
2. Slow work, no database statement yet (ADR-0012): GitHub reads (agent guides, the issue with
   trusted comments only, an installation token for the host-side clone), then the sandbox with
   the run's LLM gateway (budget = what is left), Claude Code copied in, run headless with a
   wall-clock limit, uncommitted leftovers committed, the branch exported as a bundle. Usage is
   reported for every gateway record (idempotent, ``services.budget.record_usage``) before and
   after the sandbox is destroyed; the sandbox and gateway are always cleaned up (destroy collects
   the gateway's records first: drained, never just removed).
3. Outcome (``domain.developer.RunEnd``):
   - completed with new commits (the branch tip moved from the head the run started at): publish
     it from the host (``sandbox.push``), record the head, move to QA_IN_PROGRESS (the QA step,
     ``orchestrator.qa``; no PR, that is chunk 9);
   - completed without a new commit on a branch that already holds work (a fix round whose answers
     are disputes, a resumed task): QA_IN_PROGRESS on the existing head (QA decides);
   - completed without a new commit and no earlier work: comment + BLOCKED (nothing to review);
   - budget refused by the gateway, time limit, turn limit: publish what there is (decision 20:
     the partial branch, no PR), comment with spend and progress, BLOCKED;
   - anything else after Claude Code started (it failed, e.g. API errors after its own retries;
     the sandbox broke mid-run): publish what was committed, if anything, comment
     (``ODIN_DEVELOPER_FAILED_COMMENT``) + BLOCKED. Never an automatic retry (decision 22: Claude
     Code runs only when a maintainer triggers it; re-adding the label resumes from the branch);
   - GitHub rejected the push by policy (``PushRejected``: workflow files without the
     ``workflows`` permission, push protection, file size, ruleset, pre-receive hook): comment
     (``ODIN_DEVELOPER_PUSH_REJECTED_COMMENT``) + BLOCKED, never a retry (it would run the agent
     again for the same refusal).
   Decision 22 (Odin never re-runs Claude Code by itself), with ``services.checkpoints``:
   - right before Claude Code starts, a durable ``developer.agent_started`` marker is saved (its
     own transaction, only while this worker still holds the claim; not saved = not launched). A
     later attempt that finds any checkpoint other than a readable outcome (the worker crashed, the
     lease was lost, the step failed before saving an outcome) does not run Claude Code again: it
     comments (the run was interrupted) and BLOCKS;
   - the push runs right after the run, from the bundle in the step's private temp directory,
     with up to ``ODIN_DEVELOPER_PUSH_ATTEMPTS`` tries ``ODIN_DEVELOPER_PUSH_RETRY_SECONDS`` apart
     for transient failures. It is shielded from cancellation (an issue edit, a shutdown): the push
     in flight finishes (each git command has its own timeout), no further try starts. If it still
     fails: comment (``push_error``) + BLOCKED, never a re-run;
   - then the outcome is checkpointed: a failed comment or commit is retried without a new
     sandbox, Claude Code run or push.
   Only infrastructure failures *before* Claude Code starts (GitHub reads, clone, sandbox,
   install) are retried by the worker as before.
   Decision 23: an issue edit keeps the superseded run's work. The push happens whether or not the
   task changed meanwhile; only then is the version checked (``ensure_not_superseded``) before
   every comment, so an edit during the run drops the comment and state change (G8), not the work.
   The context step finds the branch on GitHub and names it in its comment.
"""

import asyncio
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

import structlog
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.claude_code import (
    PROMPT_FILE,
    RESPONSES_FILE,
    STREAM_TAIL_FILE,
    SYSTEM_FILE,
    TAIL_COMMAND,
    StreamSummary,
    budget_refused,
    classify_run,
    claude_command,
    commit_leftovers_command,
    fix_rules,
    parse_stream,
    result_text,
    resumed_note,
    system_prompt,
    user_prompt,
)
from odin.agents.claude_qa import remove_file_command
from odin.agents.usage import report_usage
from odin.config import Settings
from odin.db.models import Clarification, Task
from odin.domain.agent_docs import ready_docs
from odin.domain.developer import (
    LIMIT_ENDS,
    Progress,
    RunEnd,
    render_failed,
    render_no_changes,
    render_push_rejected,
    render_stopped,
    stop_reason_text,
)
from odin.domain.qa import FindingResponse, InvalidAgentFile, PriorFinding, parse_responses, resolve_checks
from odin.domain.states import TaskState
from odin.failures import classify_failure
from odin.github.client import GitHubGateway
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import code_span, trusted_view
from odin.redaction import printable, redact_secrets
from odin.sandbox.clone import CloneSource, branch_for_issue, github_clone_source
from odin.sandbox.detect import SandboxOverrides
from odin.sandbox.errors import SandboxError, SandboxSecurityError
from odin.sandbox.gateway import GatewayUsage
from odin.sandbox.protocols import ExecResult, Sandbox, Workspace, WorkspaceSpec
from odin.sandbox.push import REJECTION_KINDS, BranchPublisher, PushRejected, PushResult
from odin.services.budget import budget_for
from odin.services.checkpoints import Checkpoint, save_checkpoint
from odin.services.findings import LoopContext, record_responses
from odin.services.tasks import ensure_not_superseded, record_event, transition

log = structlog.get_logger()


class ToolInstaller(Protocol):
    async def install(self, ws: Workspace) -> str:
        """Put the agent CLI into ``ws``; return its in-container path."""
        ...


@dataclass(frozen=True)
class DeveloperDeps:
    """What the developer step needs besides GitHub; built once per worker (``odin-worker``)."""

    sandbox: Sandbox
    installer: ToolInstaller
    publisher: BranchPublisher
    # Where the run's bundle is staged on the host until pushed (None = system temp dir).
    tmp_dir: Path | None = None
    # ``(full_name, token) -> CloneSource``; None = GitHub (``ODIN_SANDBOX_GIT_BASE_URL``). Tests
    # point it at a local repository.
    clone_source: Callable[[str, SecretStr], CloneSource] | None = None

    def source(self, settings: Settings, full_name: str, token: SecretStr) -> CloneSource:
        if self.clone_source is not None:
            return self.clone_source(full_name, token)
        return github_clone_source(settings.sandbox_git_base_url, full_name, token)


@dataclass
class RunReport:
    """What happened in the sandbox (no repository or model text)."""

    end: RunEnd
    summary: StreamSummary
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    resumed: bool
    base_sha: str
    head_sha: str
    # The branch tip moved from ``head_sha`` (this run committed something): a bundle to publish.
    has_bundle: bool
    leftovers_committed: bool
    gateway_events: list[dict[str, object]] = field(default_factory=list)
    llm_cost_usd: float = 0.0
    # Set when the run broke after Claude Code started (redacted, capped).
    error: str | None = None
    # Set when the run's work could not be exported from the sandbox (redacted, capped): failure
    # export_error.
    export_error: str | None = None
    # The agent's closing message (agent text: for QA's prompt only, never logged; not in as_payload).
    summary_text: str = ""
    # A fix round's validated answers (``FindingResponse`` dumps), or why the file was refused.
    responses: list[dict[str, Any]] | None = None
    responses_error: str | None = None

    def as_payload(self) -> dict[str, Any]:
        refusals = [e for e in self.gateway_events if e.get("event") == "refused"]
        stripped: set[str] = set()
        for e in self.gateway_events:
            betas = e.get("betas")
            if e.get("event") == "betas_stripped" and isinstance(betas, list):
                stripped.update(b for b in betas if isinstance(b, str))
        return (
            {
                "end": self.end.value,
                "exit_code": self.exit_code,
                "timed_out": self.timed_out,
                "duration_seconds": round(self.duration_seconds, 1),
                "resumed": self.resumed,
                "base_sha": self.base_sha,
                "start_sha": self.head_sha,
                "has_new_commits": self.has_bundle,
                "leftovers_committed": self.leftovers_committed,
                "run_cost_usd": round(self.llm_cost_usd, 6),
                "gateway_refusals": [{"status": e.get("status"), "reason": e.get("reason")} for e in refusals][-10:],
                "betas_stripped": sorted(stripped),
                **self.summary.as_payload(),
            }
            | ({"error": self.error} if self.error else {})
            | ({"export_error": self.export_error} if self.export_error else {})
        )


def new_run_id(claim_version: int, prefix: str = "d") -> str:
    """Unique per attempt: gateway usage records are identified by ``(task, run_id, seq)``, so a
    retry must never reuse an earlier attempt's run id (its records would be taken as duplicates).
    ``prefix``: ``d`` developer, ``q`` QA."""
    return f"{prefix}{claim_version}-{uuid.uuid4().hex[:10]}"


async def run_development(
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
    """Implement the issue (see the module docstring). Raises ``SandboxError`` / GitHub errors for
    infrastructure before Claude Code starts, ``TaskSuperseded`` when the task changed before a
    comment or state change. Caller commits.

    ``loop``: earlier QA rounds (``services.findings.load_loop_context``, read by the runner); its
    open findings make this a fix round.

    ``checkpoint``: what an earlier attempt of this step saved (``services.checkpoints``). An
    outcome checkpoint means the run and its push are done (only the comment and the state change
    are left); anything else means an earlier attempt started Claude Code and never recorded an
    outcome. Neither starts a sandbox again (decision 22)."""
    if task.state not in (TaskState.IMPLEMENTING, TaskState.FIXING):
        raise ValueError(f"task {task.id} is {task.state}, expected IMPLEMENTING or FIXING")
    if session.is_modified(task):
        raise ValueError(f"task {task.id} has unflushed changes; the developer step needs a clean task")
    claimed_version = task.version
    repo = task.repository
    budget = budget_for(settings, repo)
    remaining = budget - spent_usd
    branch = branch_for_issue(task.issue_number)

    pending = PendingOutcome.from_checkpoint(checkpoint)
    if checkpoint is not None and pending is None:
        # Decision 22: an earlier attempt started Claude Code and never got to a usable outcome
        # (the worker crashed or lost the task mid-run or mid-push). Only the developer saves
        # checkpoints in this state, and only once Claude Code is about to start, so any checkpoint
        # that is not a readable outcome (the marker, a malformed or unknown one, e.g. from a newer
        # worker) means exactly that (QA-22 F2). Its sandbox is gone (the startup sweep drains its
        # gateway's usage); never run the agent again by ourselves.
        run = checkpoint.data.get("run_id")
        log.warning("developer.interrupted", task_id=task.id, run_id=run, checkpoint=checkpoint.name)
        interrupted = PendingOutcome(
            end=RunEnd.FAILED, pushed=None, push_rejected=None, spent_usd=spent_usd, budget_usd=budget,
            payload={"end": RunEnd.FAILED.value, "run_id": run if isinstance(run, str) else None,
                     "budget_usd": budget, "spent_usd": round(spent_usd, 6), "resumed_from_checkpoint": True},
            failure="interrupted",
        )  # fmt: skip
        await _finish(session, task, github, settings, claimed_version, interrupted)
        return

    if pending is not None:
        log.info("developer.resuming", task_id=task.id, end=pending.end.value, run_id=pending.payload.get("run_id"))
        await _finish(session, task, github, settings, claimed_version, pending)
        return

    if remaining <= 0:
        # Decision 20 without a run: nothing new to push, so only the comment and BLOCKED.
        await _stop(session, task, github, settings, RunEnd.BUDGET, claimed_version,
                    spent_usd=spent_usd, budget=budget, progress=Progress(code_span(branch), False, 0),
                    payload={"end": RunEnd.BUDGET.value, "ran": False, "spent_usd": round(spent_usd, 6)})  # fmt: skip
        return

    # -- slow work: GitHub reads, the sandbox run and the push (no DB statement before they end) -----
    docs: list[str] = []
    if settings.agent_docs_required:
        found = await github.find_agent_docs(
            repo.full_name, settings.agent_docs_files, min_bytes=settings.agent_docs_min_bytes
        )
        docs = [f.path for f in ready_docs(found, settings.agent_docs_min_bytes)]
    snapshot = trusted_view(await github.get_issue_snapshot(repo.full_name, task.issue_number), settings)
    source = deps.source(settings, repo.full_name, await github.git_token())
    spec = WorkspaceSpec(
        task_id=task.id,
        run_id=run_id,
        issue_number=task.issue_number,
        default_branch=repo.default_branch,
        source=source,
        overrides=SandboxOverrides(
            image=repo.sandbox_image, install_command=repo.install_command, test_command=repo.test_command
        ),
        llm_budget_usd=remaining,
    )
    findings = loop.open_findings if loop is not None else ()
    prompt = user_prompt(snapshot, task.validated_requirements, settings, findings=findings)
    checks = _checks_for_hint(settings, repo.checks)
    with tempfile.TemporaryDirectory(prefix="odin-dev-", dir=deps.tmp_dir) as tmp:
        bundle = Path(tmp) / "branch.bundle"
        report = await _run_in_sandbox(
            deps, spec, settings, bundle, docs=docs, prompt=prompt, repository=repo.full_name, findings=findings,
            checks=checks,
        )  # fmt: skip
        spent_after = spent_usd + report.llm_cost_usd
        log.info("developer.run_ended", task_id=task.id, run_id=run_id, **report.as_payload())
        payload = report.as_payload() | {
            "run_id": run_id, "budget_usd": budget, "spent_usd": round(spent_after, 6),
            "fix_round": bool(findings), "open_findings": [f.key for f in findings], "summary": report.summary_text,
        }  # fmt: skip
        if findings:
            payload |= {"responses": report.responses, "responses_error": report.responses_error}
        failure = "export_error" if report.export_error else "agent_error" if report.end is RunEnd.FAILED else None
        outcome = PendingOutcome(
            end=RunEnd.FAILED if failure else report.end, pushed=None, push_rejected=None, spent_usd=spent_after,
            budget_usd=budget, payload=payload, failure=failure,
        )  # fmt: skip
        if report.has_bundle:
            # Decision 23: pushed whether or not the task was superseded meanwhile (the work is kept).
            outcome = await _publish(task, github, deps, settings, outcome, report, bundle)
    # The expensive part is done. If what follows fails (a comment POST, the commit), the retry
    # resumes here instead of running Claude Code or pushing again. Not required: without it the
    # retry takes the "interrupted" path, whose comment points at the branch.
    await save_checkpoint(OUTCOME_CHECKPOINT, outcome.as_data())
    await _finish(session, task, github, settings, claimed_version, outcome)


async def _publish(
    task: Task, github: GitHubGateway, deps: DeveloperDeps, settings: Settings, outcome: "PendingOutcome",
    report: RunReport, bundle: Path,
) -> "PendingOutcome":  # fmt: skip
    """Push the run's bundle (``_push``), shielded from cancellation: a supersession or shutdown
    lets the push in flight finish and starts no further try; its outcome is then checkpointed
    (refused if the task changed: the context step finds the branch on GitHub) and the
    cancellation goes on. A second cancellation aborts the push."""
    stop = asyncio.Event()
    push = asyncio.ensure_future(_push(task, github, deps, settings, outcome, report, bundle, stop))
    try:
        return await asyncio.shield(push)
    except asyncio.CancelledError:
        stop.set()
        log.info("developer.push_finishing_before_cancel", task_id=task.id)
        result = await push
        await save_checkpoint(OUTCOME_CHECKPOINT, result.as_data())
        raise


async def _push(
    task: Task, github: GitHubGateway, deps: DeveloperDeps, settings: Settings, outcome: "PendingOutcome",
    report: RunReport, bundle: Path, stop: asyncio.Event,
) -> "PendingOutcome":  # fmt: skip
    """Publish the bundle with up to ``ODIN_DEVELOPER_PUSH_ATTEMPTS`` tries. Returns the outcome
    with the push's result, its policy rejection, or ``push_failed`` (a permanent failure, or the
    tries ran out). Only ``SandboxSecurityError`` is raised."""
    repo = task.repository
    payload = dict(outcome.payload)
    attempts = settings.developer_push_attempts
    for attempt in range(1, attempts + 1):
        try:
            # A fresh token: the clone's may be close to its expiry after a long run.
            push_source = deps.source(settings, repo.full_name, await github.git_token())
            pushed = await deps.publisher.publish(
                push_source, bundle, issue_number=task.issue_number, base_sha=report.base_sha,
                start_sha=report.head_sha, resumed=report.resumed,
            )  # fmt: skip
        except PushRejected as exc:
            # Permanent: a retry would get the same answer.
            log.warning("developer.push_rejected", task_id=task.id, kind=exc.kind, detail=exc.detail)
            payload |= {"push_rejected": exc.kind, "push_rejected_detail": exc.detail}
            return replace(outcome, push_rejected=exc.kind, payload=payload)
        except SandboxSecurityError:
            raise
        except Exception as exc:
            error = printable(redact_secrets(f"{type(exc).__name__}: {exc}"))[:500]
            # Network, timeouts, 5xx: worth another try. Permanent GitHub errors and App-wide auth
            # errors are not (an App-wide one also fails the comment that follows: the worker pauses).
            transient = classify_failure(exc, phase="step", now=time.time()).kind == "transient"
            if transient and attempt < attempts and not stop.is_set():
                log.warning("developer.push_retry", task_id=task.id, attempt=attempt, error=error)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.developer_push_retry_seconds)
                except TimeoutError:
                    continue
            log.warning("developer.push_failed", task_id=task.id, attempt=attempt, error=error)
            return replace(outcome, push_failed="push_error", payload=payload | {"push_error": error})
        payload |= {"branch": pushed.branch, "head_sha": pushed.tip, "commits": pushed.commits,
                    "new_commits": pushed.new_commits, "pushed": pushed.pushed}  # fmt: skip
        return replace(outcome, pushed=pushed, payload=payload)
    raise AssertionError("unreachable: the last try returns")


OUTCOME_CHECKPOINT = "developer.outcome"
# Saved (required, own transaction, only while the claim is held) right before Claude Code starts
# (decision 22).
AGENT_STARTED_CHECKPOINT = "developer.agent_started"
FAILURES = ("agent_error", "interrupted", "export_error")
PUSH_FAILURES = ("push_error",)


@dataclass(frozen=True)
class PendingOutcome:
    """A finished (and, if there was work, pushed) run whose comment / state change is still to be
    done (checkpointed)."""

    end: RunEnd
    pushed: PushResult | None
    # ``PushRejected.kind`` if GitHub rejected the push by policy.
    push_rejected: str | None
    spent_usd: float
    budget_usd: float
    payload: Mapping[str, Any]
    # Why a run failed after Claude Code started (``FAILURES``; end is FAILED).
    failure: str | None = None
    # Why the run's work could not be pushed (``PUSH_FAILURES``).
    push_failed: str | None = None

    def as_data(self) -> dict[str, Any]:
        pushed = None
        if self.pushed is not None:
            p = self.pushed
            pushed = {"branch": p.branch, "tip": p.tip, "pushed": p.pushed, "commits": p.commits,
                      "new_commits": p.new_commits}  # fmt: skip
        return {
            "end": self.end.value,
            "pushed": pushed,
            "push_rejected": self.push_rejected,
            "spent_usd": self.spent_usd,
            "budget_usd": self.budget_usd,
            "payload": dict(self.payload),
            "failure": self.failure,
            "push_failed": self.push_failed,
        }

    @classmethod
    def from_checkpoint(cls, checkpoint: Checkpoint | None) -> "PendingOutcome | None":
        """None unless ``checkpoint`` is a well-formed outcome checkpoint (Odin wrote it; still
        checked: anything else means the run was interrupted)."""
        if checkpoint is None or checkpoint.name != OUTCOME_CHECKPOINT:
            return None
        data = checkpoint.data
        try:
            end = RunEnd(data["end"])
            raw, spent, budget, payload = data["pushed"], data["spent_usd"], data["budget_usd"], data["payload"]
            pushed = None
            if raw is not None:
                pushed = PushResult(branch=raw["branch"], tip=raw["tip"], pushed=raw["pushed"], commits=raw["commits"],
                                    new_commits=raw["new_commits"])  # fmt: skip
                if not (
                    isinstance(pushed.branch, str) and isinstance(pushed.tip, str) and isinstance(pushed.pushed, bool)
                    and isinstance(pushed.commits, int) and isinstance(pushed.new_commits, int)
                ):  # fmt: skip
                    return None
            rejected = data["push_rejected"]
            failure, push_failed = data.get("failure"), data.get("push_failed")
        except (KeyError, TypeError, ValueError):
            return None
        if not isinstance(payload, Mapping):
            return None
        if rejected is not None and rejected not in REJECTION_KINDS:
            return None
        if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in (spent, budget)):
            return None
        if end is RunEnd.FAILED and failure is None:
            failure = "agent_error"
        if failure is not None and failure not in FAILURES:
            return None
        if push_failed is not None and push_failed not in PUSH_FAILURES:
            return None
        return cls(
            end, pushed, rejected, float(spent), float(budget), dict(payload) | {"resumed_from_checkpoint": True},
            failure=failure, push_failed=push_failed,
        )  # fmt: skip


async def _finish(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    outcome: PendingOutcome,
) -> None:  # fmt: skip
    """The outward part after the run: comment and/or state change (see the module docstring)."""
    repo = task.repository
    payload, pushed = outcome.payload, outcome.pushed
    branch = branch_for_issue(task.issue_number)
    label = code_span(repo.trigger_label)
    await _store_responses(session, task, payload)

    if outcome.push_rejected is not None:
        kind = outcome.push_rejected
        body = f"{CLARIFICATION_MARKER}\n" + render_push_rejected(
            settings.push_rejected_comment_template(), kind=kind, label=label
        )
        await ensure_not_superseded(session, task.id, claimed_version)
        comment_id = await github.create_issue_comment(repo.full_name, task.issue_number, body)
        session.add(
            Clarification(task_id=task.id, kind="developer_push_rejected", github_comment_id=comment_id, body=body)
        )
        record_event(session, task, "developer.push_rejected", dict(payload) | {"comment_id": comment_id})
        await transition(session, task, TaskState.BLOCKED, f"push rejected by GitHub ({kind})")
        return

    why = outcome.push_failed or outcome.failure
    if why is not None:
        # Decision 22: no automatic re-run of Claude Code; the work so far (if pushed) stays on the
        # branch and re-adding the label resumes from it.
        progress = Progress(code_span(branch), pushed is not None, pushed.commits if pushed else 0,
                            unknown=why == "interrupted")  # fmt: skip
        text = render_failed(settings.failed_comment_template(), failure=why, spent_usd=outcome.spent_usd,
                             budget_usd=outcome.budget_usd, progress=progress, label=label)  # fmt: skip
        body = f"{CLARIFICATION_MARKER}\n{text}"
        await ensure_not_superseded(session, task.id, claimed_version)
        comment_id = await github.create_issue_comment(repo.full_name, task.issue_number, body)
        session.add(Clarification(task_id=task.id, kind="developer_failed", github_comment_id=comment_id, body=body))
        _record_branch(task, pushed)
        record_event(session, task, "developer.failed", dict(payload) | {"comment_id": comment_id, "failure": why})
        await transition(session, task, TaskState.BLOCKED, f"developer failed: {why}")
        return

    if outcome.end in LIMIT_ENDS:
        progress = Progress(code_span(branch), pushed is not None, pushed.commits if pushed else 0)
        await _stop(session, task, github, settings, outcome.end, claimed_version, spent_usd=outcome.spent_usd,
                    budget=outcome.budget_usd, progress=progress, payload=payload, pushed=pushed)  # fmt: skip
        return

    if pushed is None or pushed.new_commits == 0:
        earlier = _earlier_work(payload, task.head_sha)
        if earlier is not None:
            # ADR-0018: nothing new, but the branch holds work (a fix round that only disputed, a
            # resumed task): QA tests the existing head and decides.
            await ensure_not_superseded(session, task.id, claimed_version)
            task.branch_name, task.head_sha = branch, earlier
            record_event(session, task, "developer.completed", dict(payload) | {"head_sha": earlier, "new_commits": 0})
            await transition(session, task, TaskState.QA_IN_PROGRESS, f"no new commit; QA on {earlier[:12]}")
            return
        # Nothing to review (``new_commits`` 0 is defensive: the export and the publisher's
        # ancestry check make it at least 1 whenever there is a push).
        body = f"{CLARIFICATION_MARKER}\n" + render_no_changes(settings.no_changes_comment_template(), label=label)
        await ensure_not_superseded(session, task.id, claimed_version)
        comment_id = await github.create_issue_comment(repo.full_name, task.issue_number, body)
        session.add(
            Clarification(task_id=task.id, kind="developer_no_changes", github_comment_id=comment_id, body=body)
        )
        record_event(session, task, "developer.no_changes", dict(payload) | {"comment_id": comment_id})
        await transition(session, task, TaskState.BLOCKED, "developer made no changes")
        return

    # No comment here, but the state change must not be made for stale context either (decision 23:
    # the work is on the branch; the context step takes it from there).
    await ensure_not_superseded(session, task.id, claimed_version)
    _record_branch(task, pushed)
    record_event(session, task, "developer.completed", dict(payload))
    await transition(session, task, TaskState.QA_IN_PROGRESS, f"implemented on {pushed.branch} at {pushed.tip[:12]}")


async def _stop(
    session: AsyncSession,
    task: Task,
    github: GitHubGateway,
    settings: Settings,
    end: RunEnd,
    claimed_version: int,
    *,
    spent_usd: float,
    budget: float,
    progress: Progress,
    payload: Mapping[str, Any],
    pushed: PushResult | None = None,
) -> None:
    """Decision 20 (and the time/turn limits): comment with spend and progress, then BLOCKED."""
    repo = task.repository
    reason = stop_reason_text(
        end, timeout_seconds=settings.developer_timeout_seconds, max_turns=settings.developer_max_turns
    )
    text = render_stopped(
        settings.stopped_comment_template(),
        reason=reason,
        spent_usd=spent_usd,
        budget_usd=budget,
        progress=progress,
        label=code_span(repo.trigger_label),
    )
    body = f"{CLARIFICATION_MARKER}\n{text}"
    await ensure_not_superseded(session, task.id, claimed_version)
    comment_id = await github.create_issue_comment(repo.full_name, task.issue_number, body)
    session.add(Clarification(task_id=task.id, kind=f"developer_{end.value}", github_comment_id=comment_id, body=body))
    _record_branch(task, pushed)
    record_event(session, task, "developer.stopped", dict(payload) | {"comment_id": comment_id, "end": end.value})
    await transition(session, task, TaskState.BLOCKED, f"developer stopped: {reason}")


def _earlier_work(payload: Mapping[str, Any], task_head: str | None) -> str | None:
    """The head the run started at, if the branch already held **this task's** work then: resumed,
    ahead of the default branch, and at the head this task pushed (``task.head_sha``). A new task
    that found an old ``odin/issue-<n>`` from an earlier (failed/cancelled) task gets None (review
    L1): its run made no change, so the existing no-changes path applies."""
    start, base = payload.get("start_sha"), payload.get("base_sha")
    resumed = payload.get("resumed") is True
    if resumed and isinstance(start, str) and start and start != base and start == task_head:
        return start
    return None


async def _store_responses(session: AsyncSession, task: Task, payload: Mapping[str, Any]) -> None:
    """A fix round's validated answers onto the open findings they answer (``services.findings``).
    The payload was built by Odin (or read back from Odin's checkpoint): re-validated anyway."""
    raw = payload.get("responses")
    if not isinstance(raw, list) or not raw:
        return
    try:
        answers = [FindingResponse.model_validate(r) for r in raw]
    except ValueError:
        log.warning("developer.responses_unreadable", task_id=task.id)
        return
    await record_responses(session, task.id, answers)


def _checks_for_hint(settings: Settings, repository_checks: Mapping[str, Any] | None) -> dict[str, str]:
    """The checks QA will run, for the developer's prompt (the stack's test command is shown by
    ``_commands_hint`` anyway). Invalid stored checks: none shown (QA refuses them)."""
    try:
        return resolve_checks(repository_checks, settings.qa_checks, None)
    except ValueError:
        return {}


def _record_branch(task: Task, pushed: PushResult | None) -> None:
    """Only after the last pre-post version check: changing the task earlier would autoflush and
    make the check report the task as superseded by this very step."""
    if pushed is not None:
        task.branch_name = pushed.branch
        task.head_sha = pushed.tip


async def _report_usage(records: Sequence[GatewayUsage], role: str = "developer") -> float:
    """Report every gateway record (idempotent downstream). Returns the run's total so far."""
    for record in records:
        await report_usage(record.as_agent_usage(role))
    return sum(r.cost_usd for r in records)


async def _run_in_sandbox(
    deps: DeveloperDeps,
    spec: WorkspaceSpec,
    settings: Settings,
    bundle: Path,
    *,
    docs: Sequence[str],
    prompt: str,
    repository: str,
    findings: Sequence[PriorFinding] = (),
    checks: Mapping[str, str] | None = None,
) -> RunReport:
    ws = await deps.sandbox.create(spec)
    try:
        binary = await deps.installer.install(ws)
        rules = system_prompt(
            repository=repository, branch=ws.branch, agent_docs=docs, workspace=settings.sandbox_workspace_dir
        )
        rules += resumed_note(ws.resumed and ws.head_sha != ws.base_sha) + _commands_hint(ws, checks or {})
        if findings:
            rules += fix_rules()
            # Only this run's answers count: nothing the sandbox left there before.
            await ws.exec(remove_file_command(RESPONSES_FILE), timeout=settings.sandbox_docker_timeout_seconds)
        await ws.write_file(SYSTEM_FILE, rules.encode())
        await ws.write_file(PROMPT_FILE, prompt.encode())
        # Decision 22: from here on Odin never runs Claude Code again by itself. The marker is
        # committed before the launch (or nothing is launched), so even a crash mid-run is seen
        # by the next attempt (``AGENT_STARTED_CHECKPOINT``). The sink writes it only while this
        # worker still holds the claim (same version, lease not expired: QA-22 F1), so no separate
        # version check is needed before the exec.
        await save_checkpoint(AGENT_STARTED_CHECKPOINT, {"run_id": spec.run_id}, required=True)
        exited: ExecResult | None = None
        try:
            exited = await ws.exec(claude_command(binary, settings), timeout=settings.developer_timeout_seconds)
            return await _after_run(ws, exited, settings, bundle, findings)
        except SandboxSecurityError:
            raise
        except Exception as exc:
            # Claude Code started: no retry. Keep whatever was committed, then end the run.
            log.error("developer.run_broken", container=ws.name, exc_info=True)
            return await _salvage(ws, settings, bundle, exc, exited)
    finally:
        # Shielded: a cancellation (supersession, shutdown) must not skip the cleanup. ``destroy``
        # collects the gateway's records before removing it; they are reported again (no-op for
        # the ones already recorded, ``record_usage`` dedups).
        await asyncio.shield(_cleanup(ws))


def _exited_cleanly(res: ExecResult | None) -> bool:
    return res is not None and res.exit_code == 0 and not res.timed_out


async def _after_run(
    ws: Workspace, res: ExecResult, settings: Settings, bundle: Path, findings: Sequence[PriorFinding] = ()
) -> RunReport:
    summary, text = await _read_stream(ws, settings.qa_summary_max_chars)
    responses, responses_error = await _read_responses(ws, settings, findings) if findings else (None, None)
    events = await _gateway_events(ws)  # diagnostics only
    leftovers = await ws.exec(commit_leftovers_command(settings), timeout=settings.sandbox_docker_timeout_seconds)
    if not leftovers.ok and leftovers.exit_code != 3:
        log.warning(
            "developer.leftover_commit_failed",
            exit_code=leftovers.exit_code,
            timed_out=leftovers.timed_out,
            stderr=printable(redact_secrets(leftovers.stderr[-300:])),
        )
    export_error = None
    try:
        has_bundle = await ws.export_bundle(bundle)
    except SandboxSecurityError:
        raise
    except Exception as exc:
        # Too large for ODIN_SANDBOX_MAX_BUNDLE_BYTES, the host's disk, the container: the run's
        # work cannot leave the sandbox. Its own reason in the comment, not "an error".
        log.error("developer.export_failed", container=ws.name, error=type(exc).__name__)
        export_error = printable(redact_secrets(f"{type(exc).__name__}: {exc}"))[:500]
        has_bundle = False
    # One read of the gateway's usage file: the spend and its durable budget stop. If it cannot be
    # read now, the spend is reported after ``destroy`` (``_cleanup``).
    cost, over_budget = 0.0, False
    try:
        ledger = await ws.llm_ledger()
        cost = await _report_usage(ledger.usage)
        over_budget = budget_refused(ledger.budget_stop)
    except SandboxError:
        log.warning("developer.ledger_unreadable", container=ws.name, exc_info=True)
    end = classify_run(timed_out=res.timed_out, exit_code=res.exit_code, summary=summary or StreamSummary(),
                       over_budget=over_budget)  # fmt: skip
    if summary is None and end is RunEnd.FAILED and _exited_cleanly(res):
        # Review 22 L5: Claude Code exited 0 but its result could not be read afterwards (a
        # transient sandbox read): not "an error". Its commits are pushed and reviewed as usual.
        end = RunEnd.COMPLETED
    return RunReport(
        end=end,
        summary=summary or StreamSummary(),
        exit_code=res.exit_code,
        timed_out=res.timed_out,
        duration_seconds=res.duration_seconds,
        resumed=ws.resumed,
        base_sha=ws.base_sha,
        head_sha=ws.head_sha,
        has_bundle=has_bundle,
        leftovers_committed=leftovers.ok,
        gateway_events=events,
        llm_cost_usd=cost,
        export_error=export_error,
        summary_text=text,
        responses=responses,
        responses_error=responses_error,
    )


async def _read_responses(
    ws: Workspace, settings: Settings, findings: Sequence[PriorFinding]
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """A fix round's answers file, validated (``domain.qa.parse_responses``): the answers, or why
    they were refused (then QA sees every open finding as unanswered)."""
    try:
        raw = await ws.read_file(RESPONSES_FILE)
        parsed = parse_responses(raw, max_bytes=settings.qa_report_max_bytes, open_ids=[f.key for f in findings])
    except FileNotFoundError:
        return None, "no responses file"
    except InvalidAgentFile as exc:
        return None, exc.reason
    except SandboxError as exc:
        log.warning("developer.responses_unreadable", container=ws.name, error=type(exc).__name__)
        return None, "responses file could not be read"
    return [r.model_dump() for r in parsed.responses], None


async def _salvage(
    ws: Workspace, settings: Settings, bundle: Path, exc: Exception, exited: ExecResult | None
) -> RunReport:
    """The run broke after Claude Code started (the sandbox failed, a read after it failed): best
    effort, commit and export what is there (decision 20/22: push the partial branch) and count
    the spend. ``exited``: Claude Code's own result if it got that far (exit 0 = completed, L5)."""
    has_bundle = committed = False
    export_error = None
    try:
        leftovers = await ws.exec(commit_leftovers_command(settings), timeout=settings.sandbox_docker_timeout_seconds)
        committed = leftovers.ok
        has_bundle = await ws.export_bundle(bundle)
    except SandboxSecurityError:
        raise
    except Exception as export_exc:
        log.warning("developer.salvage_export_failed", container=ws.name, error=type(export_exc).__name__)
        export_error = printable(redact_secrets(f"{type(export_exc).__name__}: {export_exc}"))[:500]
    cost = 0.0
    end = RunEnd.COMPLETED if _exited_cleanly(exited) else RunEnd.FAILED
    try:
        ledger = await ws.llm_ledger()
        cost = await _report_usage(ledger.usage)
        if budget_refused(ledger.budget_stop):
            # The gateway's durable budget stop is the real end of the run; a later read failing
            # does not make it "an error" (decision 20 wins).
            end = RunEnd.BUDGET
    except Exception:
        log.warning("developer.salvage_usage_failed", container=ws.name, exc_info=True)
    return RunReport(
        end=end,
        summary=StreamSummary(),
        exit_code=exited.exit_code if exited is not None else None,
        timed_out=exited.timed_out if exited is not None else False,
        duration_seconds=exited.duration_seconds if exited is not None else 0.0,
        resumed=ws.resumed,
        base_sha=ws.base_sha,
        head_sha=ws.head_sha,
        has_bundle=has_bundle,
        leftovers_committed=committed,
        llm_cost_usd=cost,
        error=printable(redact_secrets(f"{type(exc).__name__}: {exc}"))[:500],
        export_error=export_error,
    )


async def _cleanup(ws: Workspace, role: str = "developer") -> None:
    await ws.destroy()
    try:
        await _report_usage(await ws.llm_usage(), role)
    except Exception:
        log.error("developer.usage_after_destroy_failed", container=ws.name, exc_info=True)


async def _read_stream(ws: Workspace, text_limit: int) -> tuple[StreamSummary | None, str]:
    """Claude Code's result from its event stream (empty if there is none; None if the sandbox
    failed while reading it, review 22 L5) and its closing message (``result_text``, for the next
    agent)."""
    try:
        tail = await ws.exec(TAIL_COMMAND)
        if not tail.ok:
            return StreamSummary(), ""
        data = await ws.read_file(STREAM_TAIL_FILE)
    except FileNotFoundError:
        return StreamSummary(), ""
    except SandboxError:
        log.warning("developer.stream_unreadable", container=ws.name, exc_info=True)
        return None, ""
    lines = data.decode("utf-8", "replace").splitlines()
    return parse_stream(lines), result_text(lines, text_limit)


async def _gateway_events(ws: Workspace) -> list[dict[str, object]]:
    """The gateway's recent log events, for the run's event payload only (refusals, stripped
    betas); never a decision (the sandbox can flood the log; see ``budget_refused``)."""
    try:
        return await ws.llm_gateway_events()
    except SandboxError as exc:
        log.warning("developer.gateway_events_unreadable", container=ws.name, error=str(exc))
        return []


def _commands_hint(ws: Workspace, checks: Mapping[str, str] | None = None) -> str:
    """The repository's install/test commands as Odin's configuration knows them (operator config
    or Odin's stack detection; no repository text), and the checks Odin's QA runs."""
    profile = ws.profile
    lines = []
    if profile.install_command:
        lines.append(f"- install dependencies: `{profile.install_command}`")
    if profile.test_command:
        lines.append(f"- run the tests: `{profile.test_command}`")
    lines.extend(f"- QA check `{name}`: `{command}`" for name, command in (checks or {}).items())
    if not lines:
        return ""
    return (
        "\nOdin's configuration for this repository (prefer the agent guide if it says otherwise):\n"
        + "\n".join(lines)
        + "\n"
    )
