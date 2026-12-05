"""QA findings across rounds (chunk 7, ADR-0018): what the next agent of the loop sees, and the
writes after each round. Callers own the transaction (nothing here commits).

A ``Finding`` row is one finding of one QA round (its ``Approval``). Blocking rows move through
``status``: ``open`` (the latest round raised it), then ``resolved`` (a later round on commit
``resolved_in_sha`` no longer raised it: fixed, or the developer's dispute stood) or ``reraised``
(a later round raised the same id again: that round's row carries it on). Non-blocking rows are
``info``. The developer's answer to an open row is stored on it (``response_status``,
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
from odin.domain.gates import ApprovalKind
from odin.domain.qa import Finding as FindingMessage
from odin.domain.qa import FindingResponse, KeyHistory, PriorFinding, Verdict

OPEN = "open"
RESOLVED = "resolved"
RERAISED = "reraised"
INFO = "info"


@dataclass(frozen=True)
class LoopContext:
    """What the developer and QA steps need from earlier rounds, read by the worker's runner in
    its short read transaction (no query before the step's slow work)."""

    # The latest QA round's open blocking findings, with the developer's answers if any.
    open_findings: tuple[PriorFinding, ...] = ()
    # Per finding id: disputed by the developer's latest answer? and the evidence given so far.
    history: dict[str, KeyHistory] = field(default_factory=dict)
    # Disputed findings no longer open (the dispute stood), as last answered: QA sees them with the
    # developer's reasoning (QA-7 F3, decision 24); the developer does not.
    standing_disputes: tuple[PriorFinding, ...] = ()
    # The latest developer run's closing message (agent text, for QA's prompt only).
    developer_summary: str = ""


def _prior(row: Finding, state: str = OPEN) -> PriorFinding:
    return PriorFinding(
        key=row.key, severity=row.severity, category=row.category, summary=row.description, file=row.file,
        line=row.line, evidence=row.evidence, requirement_ref=row.requirement_ref, reasoning=row.rationale,
        suggestion=row.suggestion, response_status=row.response_status, response=row.response, state=state,
    )  # fmt: skip


async def load_loop_context(session: AsyncSession, task_id: int) -> LoopContext:
    rows = list(
        (await session.execute(select(Finding).where(Finding.task_id == task_id).order_by(Finding.id))).scalars()
    )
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
            standing.append(_prior(answered[-1], "dispute_stood"))
    summary = await session.execute(
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task_id, TaskEvent.kind == "developer.completed")
        .order_by(TaskEvent.id.desc())
        .limit(1)
    )
    payload = summary.scalar_one_or_none()
    text = payload.get("summary") if isinstance(payload, dict) else None
    return LoopContext(
        open_findings=tuple(_prior(r) for r in open_rows),
        history=history,
        standing_disputes=tuple(standing),
        developer_summary=text if isinstance(text, str) else "",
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


async def record_qa_round(
    session: AsyncSession, task: Task, *, sha: str, verdict: Verdict, report: dict[str, Any],
    resolve_earlier: bool = True,
) -> Approval:  # fmt: skip
    """One QA verdict (G2: bound to the commit tested and the requirements version) with its
    findings; earlier open findings are resolved on ``sha`` or carried on (``reraised``). With
    ``resolve_earlier=False`` (an environment verdict: nothing was judged on the code) earlier open
    findings stay open (review M1)."""
    approval = Approval(
        task_id=task.id, kind=ApprovalKind.QA, commit_sha=sha, approved=verdict.approved,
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
            select(Finding).where(Finding.task_id == task.id, Finding.blocking.is_(True), Finding.status == OPEN)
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
