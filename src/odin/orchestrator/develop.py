"""Developer step (chunk 6b, ADR-0017): Claude Code implements the issue in the task's sandbox and
Odin publishes ``odin/issue-<n>``.

Flow of ``run_development`` (state IMPLEMENTING; caller commits):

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
     it from the host (``sandbox.push``), record the head, move to QA_IN_PROGRESS (chunk 7 picks
     it up; no PR, that is chunk 10);
   - completed without a new commit (on a resumed branch the earlier runs' commits don't count):
     comment + BLOCKED (nothing new to review);
   - budget refused by the gateway, time limit, turn limit: publish what there is (decision 20:
     the partial branch, no PR), comment with spend and progress, BLOCKED;
   - anything else (Claude Code failed, e.g. API errors after its own retries): a transient
     ``AgentError``; the worker retries with backoff, then FAILED;
   - GitHub rejected the push by policy (``PushRejected``: workflow files without the
     ``workflows`` permission, push protection, file size, ruleset, pre-receive hook): comment
     (``ODIN_DEVELOPER_PUSH_REJECTED_COMMENT``) + BLOCKED, never a retry (it would run the agent
     again for the same refusal).
   Once the run and the push are done, the outcome is checkpointed (``services.checkpoints``): if
   the comment or the commit then fails, the worker's retry resumes from the checkpoint and only
   posts / transitions, without a new sandbox or Claude Code run.
   Before every outward action (push, comment) the task's version is re-checked
   (``ensure_not_superseded``): an issue edit during the run drops the result (G8). The check
   before the push ends its read transaction right away, so none stays open during the push.
"""

import asyncio
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import structlog
from pydantic import SecretStr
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
    commit_leftovers_command,
    parse_stream,
    system_prompt,
    user_prompt,
)
from odin.agents.errors import AgentError
from odin.agents.usage import report_usage
from odin.config import Settings
from odin.db.models import Clarification, Task
from odin.domain.agent_docs import ready_docs
from odin.domain.developer import (
    LIMIT_ENDS,
    Progress,
    RunEnd,
    render_no_changes,
    render_push_rejected,
    render_stopped,
    stop_reason_text,
)
from odin.domain.states import TaskState
from odin.github.client import GitHubGateway
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import code_span, trusted_view
from odin.redaction import printable, redact_secrets
from odin.sandbox.clone import CloneSource, branch_for_issue, github_clone_source
from odin.sandbox.detect import SandboxOverrides
from odin.sandbox.errors import SandboxError
from odin.sandbox.gateway import GatewayUsage
from odin.sandbox.protocols import Sandbox, Workspace, WorkspaceSpec
from odin.sandbox.push import REJECTION_KINDS, BranchPublisher, PushRejected, PushResult
from odin.services.budget import budget_for
from odin.services.checkpoints import Checkpoint, save_checkpoint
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
    # Where bundles are staged on the host (None = system temp dir).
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

    def as_payload(self) -> dict[str, Any]:
        refusals = [e for e in self.gateway_events if e.get("event") == "refused"]
        stripped: set[str] = set()
        for e in self.gateway_events:
            betas = e.get("betas")
            if e.get("event") == "betas_stripped" and isinstance(betas, list):
                stripped.update(b for b in betas if isinstance(b, str))
        return {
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


def new_run_id(claim_version: int) -> str:
    """Unique per attempt: gateway usage records are identified by ``(task, run_id, seq)``, so a
    retry must never reuse an earlier attempt's run id (its records would be taken as duplicates)."""
    return f"d{claim_version}-{uuid.uuid4().hex[:10]}"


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
) -> None:
    """Implement the issue (see the module docstring). Raises ``AgentError`` (transient) when
    Claude Code failed, ``SandboxError`` / GitHub errors for infrastructure, ``TaskSuperseded``
    when the task changed before an outward action. Caller commits.

    ``checkpoint``: what an earlier attempt of this step saved (``services.checkpoints``). With an
    outcome checkpoint the run and the push are already done: only the comment and the state
    change are left, so no sandbox is started again."""
    if task.state is not TaskState.IMPLEMENTING:
        raise ValueError(f"task {task.id} is {task.state}, expected IMPLEMENTING")
    if session.is_modified(task):
        raise ValueError(f"task {task.id} has unflushed changes; the developer step needs a clean task")
    claimed_version = task.version
    repo = task.repository
    budget = budget_for(settings, repo)
    remaining = budget - spent_usd
    branch = branch_for_issue(task.issue_number)

    pending = PendingOutcome.from_checkpoint(checkpoint)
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

    # -- slow work: GitHub reads and the sandbox run (no DB statement before it ends) ---------------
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
    rejected: PushRejected | None = None
    with tempfile.TemporaryDirectory(prefix="odin-dev-", dir=deps.tmp_dir) as tmp:
        bundle = Path(tmp) / "branch.bundle"
        prompt = user_prompt(snapshot, task.validated_requirements, settings)
        report = await _run_in_sandbox(
            deps, spec, settings, bundle, docs=docs, prompt=prompt, repository=repo.full_name
        )
        spent_after = spent_usd + report.llm_cost_usd
        log.info("developer.run_ended", task_id=task.id, run_id=run_id, **report.as_payload())

        if report.end is RunEnd.FAILED:
            # The step's DB writes roll back with the failure; the run's facts go to the log above
            # and the usage events (already committed). The worker retries, then FAILED.
            raise AgentError(
                f"Claude Code did not finish (exit {report.exit_code}, result {report.summary.subtype}, "
                f"{report.summary.api_retries} API retries, statuses {list(report.summary.api_error_statuses)[-3:]})",
                kind="transient",
            )

        pushed: PushResult | None = None
        if report.has_bundle:
            await ensure_not_superseded(session, task.id, claimed_version)
            await _end_read_transaction(session)
            # A fresh token: the clone's may be close to its expiry after a long run.
            push_source = deps.source(settings, repo.full_name, await github.git_token())
            try:
                pushed = await deps.publisher.publish(
                    push_source,
                    bundle,
                    issue_number=task.issue_number,
                    base_sha=report.base_sha,
                    start_sha=report.head_sha,
                    resumed=report.resumed,
                )
            except PushRejected as exc:
                # Permanent: a retry would run the agent again and get the same answer.
                log.warning("developer.push_rejected", task_id=task.id, kind=exc.kind, detail=exc.detail)
                rejected = exc

    payload = report.as_payload() | {"run_id": run_id, "budget_usd": budget, "spent_usd": round(spent_after, 6)}
    if pushed is not None:
        payload |= {"branch": pushed.branch, "head_sha": pushed.tip, "commits": pushed.commits,
                    "new_commits": pushed.new_commits, "pushed": pushed.pushed}  # fmt: skip
    if rejected is not None:
        payload |= {"push_rejected": rejected.kind, "push_rejected_detail": rejected.detail}
    outcome = PendingOutcome(
        end=report.end, pushed=pushed, push_rejected=rejected.kind if rejected else None, spent_usd=spent_after,
        budget_usd=budget, payload=payload,
    )  # fmt: skip
    # The expensive part is done (and the branch pushed). If what follows fails (a comment POST, the
    # commit), the retry resumes here instead of running Claude Code again.
    await save_checkpoint(OUTCOME_CHECKPOINT, outcome.as_data())
    await _finish(session, task, github, settings, claimed_version, outcome)


OUTCOME_CHECKPOINT = "developer.outcome"


@dataclass(frozen=True)
class PendingOutcome:
    """A finished run whose comment / state change is still to be done (checkpointed)."""

    end: RunEnd
    pushed: PushResult | None
    # ``PushRejected.kind`` if GitHub rejected the push by policy.
    push_rejected: str | None
    spent_usd: float
    budget_usd: float
    payload: Mapping[str, Any]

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
        }

    @classmethod
    def from_checkpoint(cls, checkpoint: Checkpoint | None) -> "PendingOutcome | None":
        """None unless ``checkpoint`` is a well-formed outcome checkpoint (Odin wrote it; still
        checked, a malformed one means starting over)."""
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
        except (KeyError, TypeError, ValueError):
            return None
        if end is RunEnd.FAILED or not isinstance(payload, Mapping):
            return None
        if rejected is not None and rejected not in REJECTION_KINDS:
            return None
        if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in (spent, budget)):
            return None
        return cls(
            end, pushed, rejected, float(spent), float(budget), dict(payload) | {"resumed_from_checkpoint": True}
        )


async def _finish(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int,
    outcome: PendingOutcome,
) -> None:  # fmt: skip
    """The outward part after the run: comment and/or state change (see the module docstring)."""
    repo = task.repository
    payload, pushed = outcome.payload, outcome.pushed
    branch = branch_for_issue(task.issue_number)
    label = code_span(repo.trigger_label)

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

    if outcome.end in LIMIT_ENDS:
        progress = Progress(code_span(branch), pushed is not None, pushed.commits if pushed else 0)
        await _stop(session, task, github, settings, outcome.end, claimed_version, spent_usd=outcome.spent_usd,
                    budget=outcome.budget_usd, progress=progress, payload=payload, pushed=pushed)  # fmt: skip
        return

    if pushed is None or pushed.new_commits == 0:
        # Nothing new to review (``new_commits`` 0 is defensive: the export and the publisher's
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


def _record_branch(task: Task, pushed: PushResult | None) -> None:
    """Only after the last pre-post version check: changing the task earlier would autoflush and
    make the check report the task as superseded by this very step."""
    if pushed is not None:
        task.branch_name = pushed.branch
        task.head_sha = pushed.tip


async def _end_read_transaction(session: AsyncSession) -> None:
    """End the transaction the supersession check began, so none stays open during the push
    (review 6b L4). Nothing is written before the push (the step's writes all come after it), so
    this commit writes nothing; it is a commit, not a rollback, because a rollback would expire
    the loaded task (async: no lazy loads afterwards). Checked rather than assumed."""
    if session.new or session.dirty or session.deleted:
        raise ValueError("the developer step wrote before its push; refusing to commit mid-step")
    await session.commit()


async def _report_usage(records: Sequence[GatewayUsage]) -> float:
    """Report every gateway record (idempotent downstream). Returns the run's total so far."""
    for record in records:
        await report_usage(record.as_agent_usage())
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
) -> RunReport:
    ws = await deps.sandbox.create(spec)
    cost = 0.0
    try:
        binary = await deps.installer.install(ws)
        rules = system_prompt(
            repository=repository, branch=ws.branch, agent_docs=docs, workspace=settings.sandbox_workspace_dir
        )
        await ws.write_file(SYSTEM_FILE, (rules + _commands_hint(ws)).encode())
        await ws.write_file(PROMPT_FILE, prompt.encode())
        res = await ws.exec(claude_command(binary, settings), timeout=settings.developer_timeout_seconds)
        summary = await _read_summary(ws)
        events = await _gateway_events(ws)  # diagnostics only
        leftovers = await ws.exec(commit_leftovers_command(settings), timeout=settings.sandbox_docker_timeout_seconds)
        if not leftovers.ok and leftovers.exit_code != 3:
            log.warning(
                "developer.leftover_commit_failed",
                exit_code=leftovers.exit_code,
                timed_out=leftovers.timed_out,
                stderr=printable(redact_secrets(leftovers.stderr[-300:])),
            )
        has_bundle = await ws.export_bundle(bundle)
        # One read of the gateway's usage file: the spend and its durable budget stop.
        ledger = await ws.llm_ledger()
        cost = await _report_usage(ledger.usage)
        end = classify_run(
            timed_out=res.timed_out,
            exit_code=res.exit_code,
            summary=summary,
            over_budget=budget_refused(ledger.budget_stop),
        )
        return RunReport(
            end=end,
            summary=summary,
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
        )
    finally:
        # Shielded: a cancellation (supersession, shutdown) must not skip the cleanup. ``destroy``
        # collects the gateway's records before removing it; they are reported again (no-op for
        # the ones already recorded, ``record_usage`` dedups).
        await asyncio.shield(_cleanup(ws))


async def _cleanup(ws: Workspace) -> None:
    await ws.destroy()
    try:
        await _report_usage(await ws.llm_usage())
    except Exception:
        log.error("developer.usage_after_destroy_failed", container=ws.name, exc_info=True)


async def _read_summary(ws: Workspace) -> StreamSummary:
    tail = await ws.exec(TAIL_COMMAND)
    if not tail.ok:
        return StreamSummary()
    try:
        data = await ws.read_file(STREAM_TAIL_FILE)
    except (FileNotFoundError, SandboxError):
        return StreamSummary()
    return parse_stream(data.decode("utf-8", "replace").splitlines())


async def _gateway_events(ws: Workspace) -> list[dict[str, object]]:
    """The gateway's recent log events, for the run's event payload only (refusals, stripped
    betas); never a decision (the sandbox can flood the log; see ``budget_refused``)."""
    try:
        return await ws.llm_gateway_events()
    except SandboxError as exc:
        log.warning("developer.gateway_events_unreadable", container=ws.name, error=str(exc))
        return []


def _commands_hint(ws: Workspace) -> str:
    """The repository's install/test commands as Odin's configuration knows them (operator config
    or Odin's stack detection; no repository text)."""
    profile = ws.profile
    lines = []
    if profile.install_command:
        lines.append(f"- install dependencies: `{profile.install_command}`")
    if profile.test_command:
        lines.append(f"- run the tests: `{profile.test_command}`")
    if not lines:
        return ""
    return (
        "\nOdin's configuration for this repository (prefer the agent guide if it says otherwise):\n"
        + "\n".join(lines)
        + "\n"
    )
