# ruff: noqa: ASYNC109
"""Decision 33 / ADR-0023: robust agent reports and resuming a re-triggered task at the failed step.

1. Harmless deviations in an agent's JSON report (null for an optional field, unknown keys, a
   number written as a string, a code fence) are tolerated (``domain.qa.tolerate``).
2. A report still missing or invalid after a normal finish gets up to ``ODIN_REPORT_REPAIR_ATTEMPTS``
   repair calls in the same sandbox (``agent_run.repair_report``).
3. A re-trigger of a task blocked by a QA or review agent failure resumes that step on the same
   commit when nothing it depended on changed (``domain.resume``).

Fakes only (no Docker, network, Anthropic or GitHub): the chunk 7/8 loop fakes, extended so the fake
"Claude Code" writes another report on each repair call.
"""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import tests.test_developer as dev
import tests.test_qa_loop as ql
import tests.test_review as tr
from odin.agents.claude_code import PROMPT_FILE, SESSION_ID_RE, claude_argv, parse_stream
from odin.agents.claude_qa import GIT_STATE_COMMAND, REPORT_FILE, report_repair_prompt
from odin.agents.claude_review import REVIEW_REPORT_FILE, review_system_prompt
from odin.agents.protocols import ContextVerdict
from odin.config import Settings
from odin.db.models import Task, TaskTransition
from odin.domain.qa import (
    MSG_APPROVE_WITH_BLOCKING,
    MSG_FRESH_ONLY_CHANGES,
    ODIN_MESSAGES,
    DeveloperResponses,
    Floor,
    InvalidAgentFile,
    QAReport,
    ReviewReport,
    parse_report,
    parse_responses,
    report_floor,
)
from odin.domain.resume import (
    RESUME_POINT_EVENT,
    QAVerdict,
    ResumeFacts,
    ResumePoint,
    context_fingerprint,
    resume_target,
    same_requirements,
)
from odin.domain.states import TaskState, allowed_transitions
from odin.orchestrator.context import run_context_validation
from odin.sandbox.errors import SandboxInfraError
from odin.sandbox.gateway import GatewayUsage
from odin.sandbox.protocols import ExecResult, WorkspaceSpec
from odin.services.tasks import record_event, transition

HEAD = ql.HEAD
TIP2 = ql.TIP2
SESSION = "0b6f6a43-7c1e-4a4e-9d55-2f1f6f7f2a10"


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async for maker in dev.sm.__wrapped__(tmp_path):  # type: ignore[attr-defined]
        yield maker


# --- fakes ------------------------------------------------------------------------------------------


@dataclass
class RepairScript(ql.LoopScript):
    """``LoopScript`` plus what each report repair call does."""

    # The report file the repair calls write (the role's).
    target: str = REVIEW_REPORT_FILE
    # What the n-th repair call writes (the last one repeats; None: leaves the file as it is).
    repaired: list[bytes | None] = field(default_factory=list)
    # Exit code of the n-th repair call (default 0).
    repair_exits: list[int] = field(default_factory=list)
    # Gateway spend per repair call.
    repair_cost: float = 0.0
    # A repair call edits a tracked file (Odin records it; nothing is exported).
    dirty_on_repair: bool = False
    # The n-th repair call hits its time limit / raises (the sandbox broke).
    repair_timeouts: list[bool] = field(default_factory=list)
    repair_error_at: int | None = None


class RepairWorkspace(ql.LoopWorkspace):
    def __init__(self, spec: WorkspaceSpec, script: RepairScript) -> None:
        super().__init__(spec, script)
        self.rs = script
        self.claude_calls: list[str] = []
        self.repair_prompts: list[str] = []

    async def exec(self, command: str, *, timeout: float | None = None) -> ExecResult:
        if command == GIT_STATE_COMMAND and self.rs.dirty_on_repair and len(self.claude_calls) > 1:
            self.commands.append((command, timeout))
            return ExecResult(command, 0, f"{self.head_sha}\n M src/cart.py\n", "", False, False, 0.1, False)
        if command.startswith("env "):
            n = len(self.claude_calls)
            self.claude_calls.append(command)
            if n >= 1:  # a repair call
                self.commands.append((command, timeout))
                self.repair_prompts.append(self.files[PROMPT_FILE].decode())
                i = n - 1
                if self.rs.repair_error_at == i:
                    raise SandboxInfraError("the sandbox went away", transient=False)
                if self.rs.repaired:
                    data = self.rs.repaired[min(i, len(self.rs.repaired) - 1)]
                    if data is not None:
                        self.files[self.rs.target] = data
                code = self.rs.repair_exits[i] if i < len(self.rs.repair_exits) else 0
                late = i < len(self.rs.repair_timeouts) and self.rs.repair_timeouts[i]
                return ExecResult(command, None if late else code, "", "", False, False, 1.0, late)
        return await super().exec(command, timeout=timeout)

    async def llm_usage(self) -> list[GatewayUsage]:
        base = await super().llm_usage()
        repairs = max(0, len(self.claude_calls) - 1)
        extra = [dev._usage(100 + i, self.rs.repair_cost, self.spec.run_id) for i in range(repairs)]
        return base + (extra if self.rs.repair_cost else [])


class RepairSandbox(ql.LoopSandbox):
    async def create(self, spec: WorkspaceSpec) -> RepairWorkspace:
        script = self.scripts[min(len(self.workspaces), len(self.scripts) - 1)]
        assert isinstance(script, RepairScript)
        ws = RepairWorkspace(spec, script)
        self.workspaces.append(ws)
        return ws


def _rig(*scripts: RepairScript) -> ql.LoopRig:
    rig = ql._rig(*scripts)
    rig.sandbox = RepairSandbox(scripts)
    rig.deps = ql.DeveloperDeps(sandbox=rig.sandbox, installer=rig.installer, publisher=rig.publisher,
                                clone_source=rig.deps.clone_source)  # fmt: skip
    return rig


def live_findings() -> list[dict[str, Any]]:
    """Task 22's reviewer output: three blocking findings with ``"new_evidence": null``."""
    return [tr.rfinding(f"review-r{i}", new_evidence=None) for i in (1, 2, 3)]


def _stream(**result: Any) -> bytes:
    return dev._lines(dev.INIT | {"session_id": SESSION}, dev.SUCCESS | {"session_id": SESSION} | result)


# --- 1. tolerant parsing ----------------------------------------------------------------------------


def test_live_failure_report_with_null_new_evidence_parses() -> None:
    """The exact task-22 report: three findings with ``new_evidence: null`` (was ``string_type`` x3)."""
    data = tr.rreport(decision="changes_requested", findings=live_findings())
    report = parse_report(data, max_bytes=10**5, tested_sha=HEAD, model=ReviewReport)
    assert [f.new_evidence for f in report.findings] == ["", "", ""]
    assert [f.id for f in report.findings] == ["review-r1", "review-r2", "review-r3"]


def test_harmless_deviations_are_tolerated() -> None:
    f = ql.finding("f1", line="12", file=None, suggestion=None, requirement_ref=None, new_evidence=3)
    data = ql.report(decision="changes_requested", findings=[f], gaps=None, environment_problems=None,
                     checks=[{"name": "tests", "command": None, "exit_code": "0", "passed": "true"}])  # fmt: skip
    fenced = b"```json\n" + json.dumps(data).encode() + b"\n```\n"
    for raw in (json.dumps(data).encode(), fenced, b"\xef\xbb\xbf" + json.dumps(data).encode()):
        report = parse_report(raw, max_bytes=10**5, tested_sha=HEAD)
        (got,) = report.findings
        assert got.line == 12 and got.file is None and got.suggestion == "" and got.requirement_ref == ""
        assert got.new_evidence == "3"
        assert report.gaps == [] and report.environment_problems == []
        assert report.checks[0].passed is True and report.checks[0].exit_code == 0 and report.checks[0].command == ""
    # The missing optional fields use their defaults.
    minimal = {"commit_sha": HEAD, "decision": "approve"}
    assert parse_report(json.dumps(minimal).encode(), max_bytes=10**5, tested_sha=HEAD).findings == []
    # Developer answers get the same tolerance (null explanation stays an error: it is required).
    answers = {"responses": [{"finding_id": "f1", "status": "fixed", "explanation": "Done."}]}
    parsed = parse_responses(json.dumps(answers).encode(), max_bytes=10**5, open_ids=["f1"])
    assert isinstance(parsed, DeveloperResponses) and parsed.responses[0].status == "fixed"


@pytest.mark.parametrize(
    "data",
    [
        # R2: a misspelled key next to a permissive verdict must never parse as an approval.
        {"commit_sha": HEAD, "decision": "approve", "finding": [ql.finding()]},
        {"commit_sha": HEAD, "verdict": "changes_requested", "decision": "approve"},
        {"commit_sha": HEAD, "Decision": "changes_requested", "decision": "approve"},
        ql.report(confidence="high"),
        ql.report(findings=[ql.finding(severity="non_blocking", note="x")]),
    ],
)
def test_unknown_keys_are_refused(data: dict[str, Any]) -> None:
    with pytest.raises(InvalidAgentFile) as caught:
        parse_report(json.dumps(data).encode(), max_bytes=10**5, tested_sha=HEAD)
    assert "extra_forbidden" in caught.value.reason and "<other>" in caught.value.reason


def test_validation_summary_names_odins_own_consistency_message() -> None:
    """R3: a value error from Odin's own validators is named (so the repair call knows what to fix);
    any other value error text is not repeated."""
    with pytest.raises(InvalidAgentFile) as caught:
        parse_report(json.dumps(ql.report(findings=[ql.finding()])).encode(), max_bytes=10**5, tested_sha=HEAD)
    assert MSG_APPROVE_WITH_BLOCKING in caught.value.reason and MSG_APPROVE_WITH_BLOCKING in ODIN_MESSAGES


def test_report_floor() -> None:
    assert report_floor(b"{nope") is None and report_floor(b"[1]") is None
    assert report_floor(ql.raw(ql.report())) == Floor(requested=False, blocking=0)
    assert report_floor(ql.raw(ql.report(findings=[ql.finding(), ql.finding("f2")]))) == Floor(True, 2)
    assert report_floor(b"```\n" + ql.raw(ql.report(decision="changes_requested")) + b"\n```") == Floor(True, 0)


@pytest.mark.parametrize(
    "change",
    [
        {"decision": None},  # the verdict is required
        {"decision": "Approve"},  # enums are never coerced
        {"decision": "approved"},
        {"decision": True},
        {"commit_sha": None},
        {"findings": [ql.finding(evidence=None)], "decision": "changes_requested"},  # required text null
        {"findings": [ql.finding(evidence="")], "decision": "changes_requested"},  # required text empty
        {"findings": [ql.finding(severity="BLOCKING")], "decision": "changes_requested"},
        {"findings": [ql.finding(line="twelve")], "decision": "changes_requested"},
        {"findings": [ql.finding(summary=12)], "decision": "changes_requested"},  # required text: no coercion
    ],
)
def test_real_errors_stay_errors(change: dict[str, Any]) -> None:
    with pytest.raises(InvalidAgentFile):
        parse_report(json.dumps(ql.report() | change).encode(), max_bytes=10**5, tested_sha=HEAD)


def test_an_unknown_verdict_never_approves() -> None:
    with pytest.raises(ValidationError):
        QAReport.model_validate({"commit_sha": HEAD, "decision": "lgtm"})
    with pytest.raises(ValidationError):
        QAReport.model_validate({"commit_sha": HEAD})  # no decision at all


def test_tolerated_text_is_still_cleaned_and_capped() -> None:
    f = ql.finding(suggestion="see\x1b[2J‮ ghp_" + "A" * 36)
    report = parse_report(json.dumps(ql.report(decision="changes_requested", findings=[f])).encode(),
                          max_bytes=10**5, tested_sha=HEAD)  # fmt: skip
    got = report.findings[0].suggestion
    assert "\x1b" not in got and "‮" not in got and "ghp_" not in got
    with pytest.raises(InvalidAgentFile):  # the length limits still apply to coerced values
        parse_report(json.dumps(ql.report(decision="changes_requested",
                                          findings=[ql.finding(suggestion="x" * 4001)])).encode(),
                     max_bytes=10**5, tested_sha=HEAD)  # fmt: skip


def test_prompts_say_optional_fields_are_never_null() -> None:
    system = review_system_prompt(repository="acme/shop", branch="odin/issue-7", sha=HEAD, base_sha=dev.BASE,
                                  agent_docs=["CLAUDE.md"], workspace="/workspace", has_install=False,
                                  install_exit_code=None)  # fmt: skip
    assert "never null" in system and '"" (an empty string)' in system
    from odin.agents.claude_qa import qa_system_prompt

    qa = qa_system_prompt(repository="acme/shop", branch="odin/issue-7", sha=HEAD, base_sha=dev.BASE,
                          agent_docs=["CLAUDE.md"], workspace="/workspace")  # fmt: skip
    assert "never null" in qa and "no Markdown code fence" in qa


def test_session_id_is_read_and_validated() -> None:
    assert parse_stream(_stream().decode().splitlines()).session_id == SESSION
    bad = dev._lines(dev.SUCCESS | {"session_id": "x; rm -rf /"})
    assert parse_stream(bad.decode().splitlines()).session_id is None
    assert SESSION_ID_RE.fullmatch(SESSION)
    argv = claude_argv("/c", Settings(_env_file=None), resume=SESSION)  # type: ignore[call-arg]
    assert argv[argv.index("--resume") + 1] == SESSION and "--no-session-persistence" not in argv
    assert "--no-session-persistence" in claude_argv("/c", Settings(_env_file=None))  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        claude_argv("/c", Settings(_env_file=None), resume="--evil")  # type: ignore[call-arg]


def test_repair_prompt_carries_only_odins_errors_escaped() -> None:
    fresh = report_repair_prompt(report_file=REPORT_FILE, errors=["findings.0.evidence: string_type"],
                                 example={"commit_sha": "<sha>"}, resumed=False, task_prompt="THE TASK")  # fmt: skip
    assert "findings.0.evidence: string_type" in fresh and "THE TASK" in fresh and REPORT_FILE in fresh
    resumed = report_repair_prompt(report_file=REPORT_FILE, errors=["<x>"], example={}, resumed=True,
                                   task_prompt="THE TASK")  # fmt: skip
    assert "THE TASK" not in resumed and "<x>" not in resumed and "\\u003cx\\u003e" in resumed
    for text in (fresh, resumed):
        assert "An inconsistency always resolves to changes_requested" in text
        assert "Never remove a blocking finding" in text and "not the verdict" not in text
    assert "do the work" not in fresh


# --- 2. the live failure end to end: no repair needed -----------------------------------------------


async def test_live_failure_findings_flow_to_the_developer_without_repair(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(RepairScript(review=tr.rreport(decision="changes_requested", findings=live_findings())))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.FIXING and task.fix_iterations == 1
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 1  # no repair call
    assert await dev._events(sm, task_id, "review.report_repair") == []
    (event,) = await dev._events(sm, task_id, "review.changes_requested")
    assert event.payload["blocking"] == ["review-r1", "review-r2", "review-r3"]


async def test_live_failure_shape_without_blocking_findings_approves(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    nits = [tr.rfinding(f"review-n{i}", "non_blocking", new_evidence=None, suggestion=None) for i in (1, 2)]
    rig = _rig(RepairScript(review=tr.rreport(findings=nits)))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.APPROVED
    assert await dev._events(sm, task_id, "review.report_repair") == []


# --- 3. the repair round ----------------------------------------------------------------------------


def _null_evidence_review() -> bytes:
    return tr.rreport(decision="changes_requested", findings=[tr.rfinding(evidence=None)])


def _fixed_review() -> bytes:
    """The repaired form of ``_null_evidence_review``: the same blocking finding, evidence filled in."""
    return tr.rreport(decision="changes_requested", findings=[tr.rfinding()])


async def test_null_required_field_repaired_to_approve_is_refused(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """R1: the agent first asked for changes; a repair that approves is more permissive: refused on
    every attempt, then the old failure. An approval the agent never gave is never recorded (G2)."""
    rig = _rig(RepairScript(review=_null_evidence_review(), repaired=[tr.rreport()]))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)

    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    events = await dev._events(sm, task_id, "review.report_repair")
    assert [e.payload["outcome"] for e in events] == ["invalid", "invalid"]
    assert "may not be more permissive" in events[0].payload["report_error"]
    (failed,) = await dev._events(sm, task_id, "review.failed")
    assert failed.payload["failure"] == "reviewer_report_invalid"
    assert await dev._events(sm, task_id, "review.approved") == []
    assert [a for a in await tr.rows(sm, tr.Approval, task_id) if a.kind.value == "review"] == []


async def test_null_required_field_is_repaired_and_the_findings_go_to_the_developer(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(RepairScript(review=_null_evidence_review(), repaired=[_fixed_review()]))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)

    assert (await dev._state(sm, task_id)).state is TaskState.FIXING
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 2
    repair_cmd = ws.claude_calls[1]
    assert f"--max-turns {settings.report_repair_max_turns}" in repair_cmd and "--resume" not in repair_cmd
    assert (repair_cmd, settings.report_repair_timeout_seconds) in ws.commands
    assert f"--model {settings.reviewer_model}" in repair_cmd
    (prompt,) = ws.repair_prompts
    assert "Odin report repair" in prompt and "findings.0.evidence: string_type" in prompt
    assert REVIEW_REPORT_FILE in prompt and "<validated_requirements>" in prompt  # fresh: the task too
    (event,) = await dev._events(sm, task_id, "review.report_repair")
    assert event.payload["attempt"] == 1 and event.payload["outcome"] == "valid" and event.payload["mode"] == "fresh"
    assert "findings.0.evidence: string_type" in event.payload["errors"]
    (changes,) = await dev._events(sm, task_id, "review.changes_requested")
    assert changes.payload["report_repair_attempts"] == 1 and changes.payload["blocking"] == ["review-r1"]


@pytest.mark.parametrize(
    ("repaired", "state"),
    [
        (tr.rreport(), TaskState.BLOCKED),  # approve, finding dropped: refused
        (tr.rreport(findings=[tr.rfinding(severity="non_blocking")]), TaskState.BLOCKED),  # downgraded: refused
        (_fixed_review(), TaskState.FIXING),  # changes_requested with the finding: accepted
    ],
)
async def test_approve_with_a_blocking_finding_repairs_only_to_changes_requested(
    sm: async_sessionmaker[AsyncSession], settings: Settings, repaired: bytes, state: TaskState
) -> None:
    rig = _rig(RepairScript(review=tr.rreport(findings=[tr.rfinding()]), repaired=[repaired]))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is state
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace)
    assert MSG_APPROVE_WITH_BLOCKING in ws.repair_prompts[0]  # R3: the repair is told what is wrong


@pytest.mark.parametrize("original", [None, b"{not json"])
async def test_a_fresh_repair_with_no_original_may_not_approve(
    sm: async_sessionmaker[AsyncSession], settings: Settings, original: bytes | None
) -> None:
    rig = _rig(RepairScript(review=original, repaired=[tr.rreport()]))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    events = await dev._events(sm, task_id, "review.report_repair")
    assert events and all(e.payload["report_error"] == MSG_FRESH_ONLY_CHANGES for e in events)


async def test_a_fresh_repair_with_no_original_may_request_changes(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    rig = _rig(RepairScript(review=None, repaired=[_fixed_review()]))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING


async def test_a_resumed_repair_with_no_original_may_approve(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """The resumed session did the review itself; only a fresh call writing from scratch is limited."""
    rig = _rig(RepairScript(review=None, repaired=[tr.rreport()], stream=_stream()))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.APPROVED


async def test_repair_resumes_the_agents_session(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    rig = _rig(RepairScript(review=_null_evidence_review(), repaired=[_fixed_review()], stream=_stream()))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 2
    assert f"--resume {SESSION}" in ws.claude_calls[1]
    assert "--no-session-persistence" not in ws.claude_calls[0]  # kept so it can be resumed
    assert "<validated_requirements>" not in ws.repair_prompts[0]  # the session knows its task
    (event,) = await dev._events(sm, task_id, "review.report_repair")
    assert event.payload["mode"] == "resume"


async def test_a_valid_resumed_repair_is_never_overwritten_by_a_fresh_call(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """R5: the resumed call exits non-zero but its report is valid: Odin keeps it, no fresh call."""
    script = RepairScript(review=_null_evidence_review(), repaired=[_fixed_review(), tr.rreport()],
                          repair_exits=[1], stream=_stream())  # fmt: skip
    rig = _rig(script)
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 2
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING


async def test_a_resume_that_fails_is_redone_fresh_in_the_same_attempt(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    script = RepairScript(review=_null_evidence_review(), repaired=[None, _fixed_review()], repair_exits=[1, 0],
                          stream=_stream())  # fmt: skip
    rig = _rig(script)
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 3
    assert "--resume" in ws.claude_calls[1] and "--resume" not in ws.claude_calls[2]
    (event,) = await dev._events(sm, task_id, "review.report_repair")
    assert event.payload["attempt"] == 1 and event.payload["resume_failed"] is True
    assert event.payload["mode"] == "fresh" and event.payload["outcome"] == "valid"


async def test_a_resumed_call_that_times_out_makes_the_next_attempt_fresh(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """R6: no in-attempt redo for a time limit, but later attempts no longer resume."""
    script = RepairScript(review=_null_evidence_review(), repaired=[None, _fixed_review()],
                          repair_timeouts=[True], stream=_stream())  # fmt: skip
    rig = _rig(script)
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 3
    assert "--resume" in ws.claude_calls[1] and "--resume" not in ws.claude_calls[2]
    first, second = await dev._events(sm, task_id, "review.report_repair")
    assert (first.payload["mode"], first.payload["end"], first.payload["outcome"]) == ("resume", "timeout", "invalid")
    assert (second.payload["attempt"], second.payload["mode"], second.payload["outcome"]) == (2, "fresh", "valid")


async def test_a_broken_sandbox_during_repair_keeps_the_repair_audit(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """R7: the repairs list is the caller's; a sandbox error inside the second repair call still
    leaves both attempts in the events."""
    rig = _rig(RepairScript(review=_null_evidence_review(), repaired=[None], repair_error_at=1))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    (failed,) = await dev._events(sm, task_id, "review.failed")
    assert failed.payload["failure"] == "reviewer_error"
    events = await dev._events(sm, task_id, "review.report_repair")
    assert [e.payload["attempt"] for e in events] == [1, 2]
    assert events[0].payload["outcome"] == "invalid" and "outcome" not in events[1].payload


async def test_repair_disabled_keeps_the_old_failure(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    off = settings.model_copy(update={"report_repair_attempts": 0})
    rig = _rig(RepairScript(review=_null_evidence_review(), repaired=[_fixed_review()]))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, off)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 1
    assert await dev._events(sm, task_id, "review.report_repair") == []
    (failed,) = await dev._events(sm, task_id, "review.failed")
    assert failed.payload["failure"] == "reviewer_report_invalid"
    assert "findings.0.evidence: string_type" in failed.payload["report_error"]
    assert len(rig.github.posted) == 1


@pytest.mark.parametrize("initial", [_null_evidence_review(), None])  # invalid, or no report at all
async def test_repairs_exhausted_keep_the_old_failure_with_events(
    sm: async_sessionmaker[AsyncSession], settings: Settings, initial: bytes | None
) -> None:
    rig = _rig(RepairScript(review=initial, repaired=[None]))  # the repair calls change nothing
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)

    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 1 + settings.report_repair_attempts
    events = await dev._events(sm, task_id, "review.report_repair")
    assert [e.payload["attempt"] for e in events] == [1, 2]
    assert all(e.payload["outcome"] == "invalid" for e in events)
    expected = "no report file" if initial is None else "findings.0.evidence: string_type"
    assert expected in events[0].payload["errors"] and expected in events[1].payload["report_error"]
    (failed,) = await dev._events(sm, task_id, "review.failed")
    assert failed.payload["failure"] == "reviewer_report_invalid" and failed.payload["report_repair_attempts"] == 2
    assert len(rig.github.posted) == 1
    # Still resumable by a re-trigger (decision 33): the agent's failure, not a moved branch.
    (point,) = await dev._events(sm, task_id, RESUME_POINT_EVENT)
    assert point.payload["state"] == "REVIEW_IN_PROGRESS" and point.payload["sha"] == HEAD


@pytest.mark.parametrize("dirty", [True, False])
async def test_repair_never_changes_the_repository(
    sm: async_sessionmaker[AsyncSession], settings: Settings, dirty: bool
) -> None:
    """The repair runs in the same read-only sandbox: nothing is exported or pushed, and a repair that
    touched the tree is recorded (``review.repository_changed``), the git state being compared after
    the repair calls."""
    rig = _rig(RepairScript(review=_null_evidence_review(), repaired=[_fixed_review()], dirty_on_repair=dirty))
    task_id = await tr._seed_review(sm)
    await tr._review(sm, task_id, rig, settings)
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 2
    assert ws.exported == 0 and rig.publisher.calls == [] and ws.destroyed == 1
    commands = [c for c, _ in ws.commands]
    last_claude = max(i for i, c in enumerate(commands) if c.startswith("env "))
    assert GIT_STATE_COMMAND in commands[last_claude:]
    assert len(await dev._events(sm, task_id, "review.repository_changed")) == (1 if dirty else 0)
    # The verdict still stands (as for a changed tree after the main run, ADR-0018 S1).
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING


async def test_repair_spend_counts_toward_the_budget(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    rig = _rig(RepairScript(review=_null_evidence_review(), repaired=[_fixed_review()], repair_cost=0.3))
    task_id = await tr._seed_review(sm)
    usage = await tr._review(sm, task_id, rig, settings, spent=0.1)
    assert {u.role for u in usage} == {"reviewer"}
    assert any(u.seq == 100 and u.cost_usd == 0.3 for u in usage)
    (changes,) = await dev._events(sm, task_id, "review.changes_requested")
    assert changes.payload["spent_usd"] == pytest.approx(0.1 + 0.12 + 0.08 + 0.3)


async def test_repair_stops_on_the_gateways_budget_refusal(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    script = RepairScript(review=_null_evidence_review(), repaired=[_fixed_review()])
    rig = _rig(script)
    task_id = await tr._seed_review(sm)

    original = RepairWorkspace.exec

    async def refusing(self: RepairWorkspace, command: str, *, timeout: float | None = None) -> ExecResult:
        result = await original(self, command, timeout=timeout)
        if command.startswith("env ") and len(self.claude_calls) == 1:
            script.budget_stop = dev.BUDGET_STOP  # the main run spent the budget after writing its report
        return result

    RepairWorkspace.exec = refusing  # type: ignore[method-assign]
    try:
        await tr._review(sm, task_id, rig, settings)
    finally:
        RepairWorkspace.exec = original  # type: ignore[method-assign]
    ws = rig.sandbox.workspaces[-1]
    assert isinstance(ws, RepairWorkspace) and len(ws.claude_calls) == 1  # no repair once refused
    assert (await dev._events(sm, task_id, "review.stopped"))[0].payload["end"] == "budget"


async def test_qa_report_is_repaired_too(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    bad = ql.raw(ql.report(decision="changes_requested", findings=[ql.finding(reasoning=None)]))
    good = ql.raw(ql.report(decision="changes_requested", findings=[ql.finding()]))
    rig = _rig(RepairScript(report=bad, target=REPORT_FILE, repaired=[good]))
    task_id = await ql._seed_qa(sm)
    await ql._qa(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.FIXING
    (event,) = await dev._events(sm, task_id, "qa.report_repair")
    assert event.payload["outcome"] == "valid" and "findings.0.reasoning: string_type" in event.payload["errors"]


# --- 4. resume after a re-trigger: pure decision ----------------------------------------------------


def _facts(**kw: Any) -> ResumeFacts:
    base: dict[str, Any] = {
        "point": ResumePoint(TaskState.REVIEW_IN_PROGRESS, HEAD, 2, scope=5),
        "blocked_from": TaskState.REVIEW_IN_PROGRESS, "before_block": 5, "head_sha": HEAD,
        "requirements_version": 2, "live_head": HEAD,
        "requirements_unchanged": True, "latest_qa": QAVerdict(HEAD, True, 2),
    }  # fmt: skip
    return ResumeFacts(**(base | kw))


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({}, "resume"),
        ({"point": None}, "no_resume_point"),
        ({"blocked_from": TaskState.IMPLEMENTING}, "blocked_elsewhere"),
        ({"before_block": 9}, "blocked_elsewhere"),  # a later block of another step instance
        ({"live_head": TIP2}, "head_moved"),
        ({"live_head": None}, "head_moved"),  # branch deleted
        ({"head_sha": TIP2}, "head_moved"),
        ({"requirements_version": 3}, "requirements_changed"),
        ({"requirements_unchanged": False}, "requirements_changed"),
        ({"latest_qa": None}, "qa_approval_missing"),
        ({"latest_qa": QAVerdict(HEAD, False, 2)}, "qa_approval_missing"),
        ({"latest_qa": QAVerdict(TIP2, True, 2)}, "qa_approval_missing"),
        ({"latest_qa": QAVerdict(HEAD, True, 1)}, "qa_approval_missing"),
    ],
)
def test_resume_target(kw: dict[str, Any], reason: str) -> None:
    decision = resume_target(_facts(**kw))
    assert decision.reason == reason
    assert (decision.state is TaskState.REVIEW_IN_PROGRESS) == (reason == "resume")


def test_qa_resume_needs_no_qa_approval() -> None:
    point = ResumePoint(TaskState.QA_IN_PROGRESS, HEAD, 2, scope=5)
    decision = resume_target(_facts(point=point, blocked_from=TaskState.QA_IN_PROGRESS, latest_qa=None))
    assert decision.state is TaskState.QA_IN_PROGRESS


def test_fingerprint_ignores_bare_commands_only() -> None:
    base = context_fingerprint("t", "b", ["context"])
    assert context_fingerprint("t", "b", ["context", "/odin", " /odin\n"]) == base
    assert context_fingerprint("t", "b", ["context", "/odin also handle refunds"]) != base
    assert context_fingerprint("t", "b2", ["context"]) != base
    assert same_requirements(
        {"issue_type": "bug", "requirements": ["Fix  the Total"], "acceptance_criteria": []},
        {"issue_type": "bug", "requirements": ["fix the total"], "acceptance_criteria": []},
    )
    assert not same_requirements(None, {"issue_type": "bug"})
    assert TaskState.REVIEW_IN_PROGRESS in allowed_transitions(TaskState.READY_TO_START)
    assert TaskState.QA_IN_PROGRESS in allowed_transitions(TaskState.READY_TO_START)


# --- 5. resume after a re-trigger: end to end -------------------------------------------------------


VERDICT = ContextVerdict(sufficient=True, issue_type="bug", requirements=["Fix the total"],
                         acceptance_criteria=["Total is right"])  # fmt: skip
# The validator rewords on every sample: the fingerprint, not the wording, says "unchanged".
REWORDED = ContextVerdict(sufficient=True, issue_type="bug", requirements=["The cart total must be correct"],
                          acceptance_criteria=["The total adds up"])  # fmt: skip


class Validator:
    def __init__(self, verdict: ContextVerdict) -> None:
        self.verdict = verdict
        self.calls = 0

    async def evaluate(self, issue: Any) -> ContextVerdict:
        self.calls += 1
        return self.verdict


async def _context(
    sm: async_sessionmaker[AsyncSession], task_id: int, github: Any, settings: Settings, verdict: ContextVerdict
) -> None:
    async with sm() as s:
        task = await dev._load(s, task_id)
        await s.commit()
        await run_context_validation(s, task, github, Validator(verdict), settings)
        await s.commit()


async def _move(sm: async_sessionmaker[AsyncSession], task_id: int, *states: TaskState, **cols: Any) -> None:
    async with sm() as s:
        task = await dev._load(s, task_id)
        for state in states:
            await transition(s, task, state, "test")
        for k, v in cols.items():
            setattr(task, k, v)
        await s.commit()


async def _retrigger(sm: async_sessionmaker[AsyncSession], task_id: int) -> None:
    """What re-adding the label does to a BLOCKED task (``intake._unblock``)."""
    async with sm() as s:
        task = await dev._load(s, task_id)
        await transition(s, task, TaskState.VALIDATING_CONTEXT, "label added again: unblocked")
        task.context_revision += 1
        record_event(s, task, "intake.labeled", {"sender": "maintainer"})
        record_event(s, task, "intake.unblocked", {"sender": "maintainer"})
        await s.commit()


async def _blocked_by_review_failure(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> tuple[int, ql.LoopRig]:
    """A task validated (requirements version 1), implemented and QA-approved at HEAD, whose
    reviewer's report was invalid (repair off): BLOCKED with ``reviewer_report_invalid``."""
    task_id = await dev._seed(sm, state=TaskState.VALIDATING_CONTEXT, requirements_version=0)
    rig = _rig(RepairScript(review=_null_evidence_review()))
    rig.github.branches["odin/issue-7"] = HEAD
    await _context(sm, task_id, rig.github, settings, VERDICT)
    await _move(sm, task_id, TaskState.IMPLEMENTING, TaskState.QA_IN_PROGRESS, TaskState.REVIEW_IN_PROGRESS,
                branch_name="odin/issue-7", head_sha=HEAD)  # fmt: skip
    await tr._seed_approval(sm, task_id, version=1)
    await tr._review(sm, task_id, rig, settings.model_copy(update={"report_repair_attempts": 0}))
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.BLOCKED and task.requirements_version == 1
    return task_id, rig


async def _transitions(sm: async_sessionmaker[AsyncSession], task_id: int) -> list[tuple[str | None, str]]:
    async with sm() as s:
        rows = (await s.execute(select(TaskTransition).where(TaskTransition.task_id == task_id)
                                .order_by(TaskTransition.id))).scalars()  # fmt: skip
        return [(r.from_state.value if r.from_state else None, r.to_state.value) for r in rows]


async def test_retrigger_after_a_review_report_failure_goes_straight_to_review(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, rig = await _blocked_by_review_failure(sm, settings)
    await _retrigger(sm, task_id)
    await _context(sm, task_id, rig.github, settings, REWORDED)

    task = await dev._state(sm, task_id)
    assert task.state is TaskState.REVIEW_IN_PROGRESS
    assert task.requirements_version == 1 and task.validated_requirements == dev.REQS | {
        "requirements": VERDICT.requirements,
        "acceptance_criteria": VERDICT.acceptance_criteria,
    }  # the requirements QA approved stand
    assert (await _transitions(sm, task_id))[-2:] == [("VALIDATING_CONTEXT", "READY_TO_START"),
                                                      ("READY_TO_START", "REVIEW_IN_PROGRESS")]  # fmt: skip
    (resumed,) = await dev._events(sm, task_id, "loop.resumed")
    assert resumed.payload["sha"] == HEAD and resumed.payload["fingerprint_match"] is True
    # The resumed review runs on the same commit (QA's approval for version 1 still holds) and approves;
    # no developer or QA sandbox in between.
    rig2 = _rig(RepairScript(review=tr.rreport()))
    await tr._review(sm, task_id, rig2, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.APPROVED
    assert len(rig2.sandbox.workspaces) == 1 and rig2.publisher.calls == []


async def test_retrigger_after_a_qa_failure_goes_straight_to_qa(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id = await dev._seed(sm, state=TaskState.VALIDATING_CONTEXT, requirements_version=0)
    rig = _rig(RepairScript(report=b"{not json", target=REPORT_FILE))
    rig.github.branches["odin/issue-7"] = HEAD
    await _context(sm, task_id, rig.github, settings, VERDICT)
    await _move(sm, task_id, TaskState.IMPLEMENTING, TaskState.QA_IN_PROGRESS, branch_name="odin/issue-7",
                head_sha=HEAD)  # fmt: skip
    await ql._qa(sm, task_id, rig, settings.model_copy(update={"report_repair_attempts": 0}))
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    await _retrigger(sm, task_id)
    await _context(sm, task_id, rig.github, settings, VERDICT)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.QA_IN_PROGRESS and task.requirements_version == 1


async def test_retrigger_falls_back_to_the_full_flow_when_the_head_moved(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id, rig = await _blocked_by_review_failure(sm, settings)
    rig.github.branches["odin/issue-7"] = TIP2  # someone pushed to the branch while it was blocked
    await _retrigger(sm, task_id)
    await _context(sm, task_id, rig.github, settings, REWORDED)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.READY_TO_START and task.requirements_version == 2
    (refused,) = await dev._events(sm, task_id, "loop.resume_refused")
    assert refused.payload["reason"] == "head_moved" and refused.payload["live_head"] == TIP2


@pytest.mark.parametrize("change", ["edit", "comment"])
async def test_retrigger_falls_back_to_the_full_flow_when_the_requirements_changed(
    sm: async_sessionmaker[AsyncSession], settings: Settings, change: str
) -> None:
    task_id, rig = await _blocked_by_review_failure(sm, settings)
    if change == "edit":
        rig.github.body = "The cart total is wrong. Also round to cents."  # edited while BLOCKED
    else:
        from datetime import UTC, datetime

        from odin.github.client import IssueComment
        from tests.conftest import ISSUE_AUTHOR

        rig.github.comments.append(IssueComment(5, ISSUE_AUTHOR, False, "Also round to cents.", datetime.now(UTC)))
    await _retrigger(sm, task_id)
    await _context(sm, task_id, rig.github, settings, REWORDED)
    task = await dev._state(sm, task_id)
    assert task.state is TaskState.READY_TO_START and task.requirements_version == 2
    (refused,) = await dev._events(sm, task_id, "loop.resume_refused")
    assert refused.payload["reason"] == "requirements_changed"


async def test_retrigger_after_a_round_limit_keeps_the_full_flow(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Only an agent failure or stop is resumable: a verdict (round limit, environment) needs the
    developer or a human, so no resume point is recorded."""
    task_id = await dev._seed(sm, state=TaskState.VALIDATING_CONTEXT, requirements_version=0)
    rig = _rig(RepairScript(review=tr.rreport(decision="changes_requested", findings=[tr.rfinding()])))
    rig.github.branches["odin/issue-7"] = HEAD
    await _context(sm, task_id, rig.github, settings, VERDICT)
    await _move(sm, task_id, TaskState.IMPLEMENTING, TaskState.QA_IN_PROGRESS, TaskState.REVIEW_IN_PROGRESS,
                branch_name="odin/issue-7", head_sha=HEAD, fix_iterations=3)  # fmt: skip
    await tr._seed_approval(sm, task_id, version=1)
    await tr._review(sm, task_id, rig, settings)
    assert (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    assert await dev._events(sm, task_id, RESUME_POINT_EVENT) == []
    await _retrigger(sm, task_id)
    await _context(sm, task_id, rig.github, settings, VERDICT)
    assert (await dev._state(sm, task_id)).state is TaskState.READY_TO_START


async def test_a_resume_point_of_an_earlier_block_is_not_reused(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Blocked by the reviewer, resumed, then blocked again elsewhere (the developer): the old resume
    point no longer belongs to the latest block."""
    task_id, rig = await _blocked_by_review_failure(sm, settings)
    await _retrigger(sm, task_id)
    await _move(sm, task_id, TaskState.READY_TO_START, TaskState.IMPLEMENTING, TaskState.BLOCKED)
    await _retrigger(sm, task_id)
    await _context(sm, task_id, rig.github, settings, VERDICT)
    assert (await dev._state(sm, task_id)).state is TaskState.READY_TO_START
    (refused,) = await dev._events(sm, task_id, "loop.resume_refused")
    assert refused.payload["reason"] == "blocked_elsewhere"


async def test_requirements_accepted_records_the_fingerprint(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    task_id = await dev._seed(sm, state=TaskState.VALIDATING_CONTEXT, requirements_version=0)
    gh = dev._rig().github
    await _context(sm, task_id, gh, settings, VERDICT)
    (event,) = await dev._events(sm, task_id, "requirements.accepted")
    assert event.payload["requirements_version"] == 1
    assert event.payload["fingerprint"] == context_fingerprint("Fix the cart", gh.body, [])
    async with sm() as s:
        assert (await s.execute(select(Task.state).where(Task.id == task_id))).scalar_one() is TaskState.READY_TO_START
