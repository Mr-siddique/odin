"""QA and review findings across rounds (chunks 7/8, ADR-0018, ADR-0019): what the next agent of the
loop sees, the writes after each round, and the PR gate's inputs. Callers own the transaction
(nothing here commits).

A ``Finding`` row is one finding of one QA or review round (its ``Approval``; the approval's
``kind`` is the finding's source). Blocking rows move through ``status``: ``open`` (raised by the
latest round of its source), then ``resolved`` (a later round of the same source on commit
``resolved_in_sha`` no longer raised it: fixed, or the developer's dispute stood) or ``reraised``
(a later round of the same source raised the same id again: that round's row carries it on). A
QA round never resolves a reviewer finding and vice versa: each source judges its own findings.
Reviewer ids start with ``review-`` and QA ids never do, so a ``key`` names one source's finding.
Non-blocking rows are ``info``. The developer's answer to an open row is stored on it (``response_status``,
``response``). So the open blocking findings are always the latest round's ``open`` rows, and a
finding id's history is every row with that ``key``: it counts as disputed while the developer's
latest answer to it is ``disputed``, whatever QA did with that id since (QA-7 F1).
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.db.models import Approval, Finding, Task, TaskEvent
from odin.domain.gates import ApprovalKind, ApprovalRecord, GateDecision, evaluate_pr_gate
from odin.domain.qa import Finding as FindingMessage
from odin.domain.qa import FindingResponse, KeyHistory, PriorFinding, Verdict

OPEN = "open"
RESOLVED = "resolved"
RERAISED = "reraised"
INFO = "info"


SOURCES = {ApprovalKind.QA: "qa", ApprovalKind.REVIEW: "review"}


@dataclass(frozen=True)
class LoopContext:
    """What the developer, QA and review steps need from earlier rounds, read by the worker's
    runner in its short read transaction (no query before the step's slow work)."""

    # The open blocking findings of both sources (QA and review), with the developer's answers.
    open_findings: tuple[PriorFinding, ...] = ()
    # Per finding id: disputed by the developer's latest answer? and the evidence given so far.
    history: dict[str, KeyHistory] = field(default_factory=dict)
    # Disputed findings no longer open (the dispute stood), as last answered: QA and the reviewer see
    # them with the developer's reasoning (QA-7 F3, decision 24); the developer does not.
    standing_disputes: tuple[PriorFinding, ...] = ()
    # The latest developer run's closing message (agent text, for QA's and the reviewer's prompts).
    developer_summary: str = ""
    # The latest QA verdict (the review step's precondition, G2) and its stored round report (Odin's
    # check runs and QA's report: the reviewer's prompt gets a summary of it).
    latest_qa: ApprovalRecord | None = None
    qa_report: dict[str, Any] | None = None


def _prior(row: Finding, source: str, state: str = OPEN) -> PriorFinding:
    return PriorFinding(
        key=row.key, severity=row.severity, category=row.category, summary=row.description, file=row.file,
        line=row.line, evidence=row.evidence, requirement_ref=row.requirement_ref, reasoning=row.rationale,
        suggestion=row.suggestion, response_status=row.response_status, response=row.response, state=state,
        source=source,
    )  # fmt: skip


async def load_loop_context(session: AsyncSession, task_id: int) -> LoopContext:
    result = await session.execute(
        select(Finding, Approval.kind)
        .join(Approval, Approval.id == Finding.approval_id)
        .where(Finding.task_id == task_id)
        .order_by(Finding.id)
    )
    pairs = [(row, SOURCES[kind]) for row, kind in result.all()]
    rows = [r for r, _ in pairs]
    source_of = {r.id: source for r, source in pairs}
    open_rows = [r for r in rows if r.blocking and r.status == OPEN]
    by_key: dict[str, list[Finding]] = defaultdict(list)
    for r in rows:
        if r.key:
            by_key[r.key].append(r)
    history: dict[str, KeyHistory] = {}
    standing: list[PriorFinding] = []
    open_keys = {r.key for r in open_rows}
    for key, group in by_key.items():
        answered = [r for r in group if r.response_status]
        disputed = bool(answered) and answered[-1].response_status == "disputed"
        history[key] = KeyHistory(
            disputed=disputed, evidence=tuple(e for r in group for e in (r.evidence, r.new_evidence) if e)
        )
        if disputed and key not in open_keys:
            standing.append(_prior(answered[-1], source_of[answered[-1].id], "dispute_stood"))
    summary = await session.execute(
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task_id, TaskEvent.kind == "developer.completed")
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    payload = summary.scalar_one_or_none()
    text = payload.get("summary") if isinstance(payload, dict) else None
    qa = await _latest_approval(session, task_id, ApprovalKind.QA)
    return LoopContext(
        open_findings=tuple(_prior(r, source_of[r.id]) for r in open_rows),
        history=history,
        standing_disputes=tuple(standing),
        developer_summary=text if isinstance(text, str) else "",
        latest_qa=_record(qa) if qa is not None else None,
        qa_report=dict(qa.report) if qa is not None and isinstance(qa.report, dict) else None,
    )


async def _latest_approval(session: AsyncSession, task_id: int, kind: ApprovalKind) -> Approval | None:
    rows = await session.execute(
        select(Approval).where(Approval.task_id == task_id, Approval.kind == kind).order_by(Approval.id.desc()).limit(1)
    )
    return rows.scalar_one_or_none()


def _record(approval: Approval) -> ApprovalRecord:
    return ApprovalRecord(
        kind=ApprovalKind(approval.kind), commit_sha=approval.commit_sha, approved=approval.approved,
        requirements_version=approval.requirements_version,
    )  # fmt: skip


async def pr_gate(session: AsyncSession, task: Task, *, head_sha: str | None) -> GateDecision:
    """G2 with what is stored now: the latest QA and REVIEW approvals, the open blocking findings
    (both sources) and the task's requirements version, against ``head_sha``: the branch head read
    **live from GitHub** right before (ADR-0005; never ``task.head_sha``, so a push nobody expected
    also refuses) (``domain.gates.evaluate_pr_gate``). The PR step calls it right before it adopts
    or opens the pull request (ADR-0020)."""
    qa = await _latest_approval(session, task.id, ApprovalKind.QA)
    review = await _latest_approval(session, task.id, ApprovalKind.REVIEW)
    return evaluate_pr_gate(
        context_validated=task.validated_requirements is not None,
        head_sha=head_sha,
        requirements_version=task.requirements_version,
        latest_qa=_record(qa) if qa is not None else None,
        latest_review=_record(review) if review is not None else None,
        open_blocking_findings=await open_blocking_count(session, task.id),
    )


@dataclass(frozen=True)
class PrInputs:
    """What the PR body reports (spec §9, ADR-0020), read after the gate: the latest QA and review
    round reports, their non-blocking findings, the disputes that stood, the developer's summary."""

    qa_report: dict[str, Any]
    review_report: dict[str, Any]
    non_blocking: tuple[PriorFinding, ...]
    standing_disputes: tuple[PriorFinding, ...]
    developer_summary: str


async def pr_inputs(session: AsyncSession, task: Task) -> PrInputs:
    loop = await load_loop_context(session, task.id)
    qa = await _latest_approval(session, task.id, ApprovalKind.QA)
    review = await _latest_approval(session, task.id, ApprovalKind.REVIEW)
    approvals = {a.id: SOURCES[a.kind] for a in (qa, review) if a is not None}
    info = await session.execute(
        select(Finding)
        .where(Finding.task_id == task.id, Finding.approval_id.in_(approvals), Finding.status == INFO)
        .order_by(Finding.id)
    )
    return PrInputs(
        qa_report=dict(qa.report) if qa is not None and isinstance(qa.report, dict) else {},
        review_report=dict(review.report) if review is not None and isinstance(review.report, dict) else {},
        non_blocking=tuple(_prior(r, approvals[r.approval_id], INFO) for r in info.scalars()),
        standing_disputes=loop.standing_disputes,
        developer_summary=loop.developer_summary,
    )


async def record_responses(session: AsyncSession, task_id: int, responses: Sequence[FindingResponse]) -> int:
    """Store the developer's answers on the open rows they answer. Returns how many were stored."""
    by_id = {r.finding_id: r for r in responses}
    if not by_id:
        return 0
    rows = (
        await session.execute(
            select(Finding).where(Finding.task_id == task_id, Finding.blocking.is_(True), Finding.status == OPEN)
        )
    ).scalars()
    stored = 0
    for row in rows:
        answer = by_id.get(row.key)
        if answer is not None:
            row.response_status = answer.status
            row.response = answer.explanation
            stored += 1
    return stored


def _row(task_id: int, approval_id: int, f: FindingMessage, status: str) -> Finding:
    return Finding(
        task_id=task_id, approval_id=approval_id, key=f.id, severity=f.severity, category=f.category,
        description=f.summary, file=f.file, line=f.line, evidence=f.evidence, requirement_ref=f.requirement_ref,
        rationale=f.reasoning, suggestion=f.suggestion, new_evidence=f.new_evidence,
        blocking=f.severity == "blocking", status=status,
    )  # fmt: skip


async def record_round(
    session: AsyncSession, task: Task, *, kind: ApprovalKind, sha: str, verdict: Verdict, report: dict[str, Any],
    resolve_earlier: bool = True,
) -> Approval:  # fmt: skip
    """One QA or review verdict (``kind``; G2: bound to the commit checked and the requirements
    version) with its findings; earlier open findings **of the same source** are resolved on ``sha``
    or carried on (``reraised``); the other source's stay as they are. With
    ``resolve_earlier=False`` (a QA environment verdict: nothing was judged on the code) earlier
    open findings stay open (review M1)."""
    approval = Approval(
        task_id=task.id, kind=kind, commit_sha=sha, approved=verdict.approved,
        iteration=task.fix_iterations, requirements_version=task.requirements_version, report=report,
    )  # fmt: skip
    session.add(approval)
    await session.flush()
    raised = {f.id for f in verdict.blocking}
    if not resolve_earlier:
        for f in verdict.non_blocking:
            session.add(_row(task.id, approval.id, f, INFO))
        return approval
    earlier = (
        await session.execute(
            select(Finding)
            .join(Approval, Approval.id == Finding.approval_id)
            .where(Finding.task_id == task.id, Finding.blocking.is_(True), Finding.status == OPEN)
            .where(Approval.kind == kind)
        )
    ).scalars()
    for row in earlier:
        if row.key in raised:
            row.status = RERAISED
        else:
            row.status = RESOLVED
            row.resolved_in_sha = sha
    for f in verdict.blocking:
        session.add(_row(task.id, approval.id, f, OPEN))
    for f in verdict.non_blocking:
        session.add(_row(task.id, approval.id, f, INFO))
    return approval


async def open_blocking_count(session: AsyncSession, task_id: int) -> int:
    rows = await session.execute(
        select(Finding.id).where(Finding.task_id == task_id, Finding.blocking.is_(True), Finding.status == OPEN)
    )
    return len(rows.all())
