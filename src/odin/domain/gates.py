"""Approval gate for PR creation (spec §8 "Commit SHA consistency", §9).

Pure function, no I/O, so it can be tested exhaustively. Every PR-creation code path
MUST call ``evaluate_pr_gate`` and refuse when ``allowed`` is False.

An approval is valid only for the exact commit SHA *and* the exact requirements version it
was given against. Editing the issue bumps the requirements version (ADR-0006), so approvals
made against old requirements cannot open a PR even if no new commit was needed.
"""

from dataclasses import dataclass, field
from enum import StrEnum


class ApprovalKind(StrEnum):
    QA = "QA"
    REVIEW = "REVIEW"


@dataclass(frozen=True)
class ApprovalRecord:
    kind: ApprovalKind
    commit_sha: str
    approved: bool
    requirements_version: int


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)


def evaluate_pr_gate(
    *,
    context_validated: bool,
    head_sha: str | None,
    requirements_version: int,
    latest_qa: ApprovalRecord | None,
    latest_review: ApprovalRecord | None,
    open_blocking_findings: int,
) -> GateDecision:
    reasons: list[str] = []

    if not context_validated:
        reasons.append("context validation has not passed")
    if not head_sha:
        reasons.append("no implementation commit on the task branch")

    for label, record, kind in (
        ("QA", latest_qa, ApprovalKind.QA),
        ("review", latest_review, ApprovalKind.REVIEW),
    ):
        if record is None:
            reasons.append(f"no {label} record")
            continue
        if record.kind is not kind:
            reasons.append(f"{label} record has wrong kind {record.kind}")
        if not record.approved:
            reasons.append(f"{label} did not approve")
        if head_sha and record.commit_sha != head_sha:
            reasons.append(f"{label} approval is stale (approved {record.commit_sha[:12]}, head is {head_sha[:12]})")
        if record.requirements_version != requirements_version:
            reasons.append(
                f"{label} approval predates the current requirements "
                f"(v{record.requirements_version}, current v{requirements_version})"
            )

    if open_blocking_findings > 0:
        reasons.append(f"{open_blocking_findings} blocking finding(s) unresolved")

    return GateDecision(allowed=not reasons, reasons=reasons)
