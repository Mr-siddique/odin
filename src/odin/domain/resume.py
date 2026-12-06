"""Resume a re-triggered task at the QA or review step that failed (decision 33, ADR-0023). Pure.

Before this, re-adding the label (or ``/odin``) on a task BLOCKED by a QA or review *agent* failure
(an invalid report, a crash, an interruption, a time/turn/budget stop) re-validated the issue, gave
it a new ``requirements_version`` and ran the developer again (Claude Code), then QA, then the
reviewer. When nothing the failed step depended on changed, the re-trigger now goes straight back
to that step, on the same commit:

- the task was blocked by that step's own failure or stop, recorded as a resume point
  (``RESUME_POINT_EVENT``) by the step that blocked, for the very instance of the step that ended in
  the latest BLOCKED transition;
- the branch's live head on GitHub is the commit that step was checking (``task.head_sha``);
- the requirements are unchanged: no accepted re-validation since (same ``requirements_version``)
  and the issue as Odin's validator reads it (title, body, trusted comments other than Odin's own and
  bare ``/odin`` commands) has the same fingerprint as when the current requirements were accepted,
  or the new validation produced exactly the same requirements;
- for the review: QA's latest verdict still approves that commit for that requirements version.

Anything else keeps the earlier behaviour (full flow from the developer). The re-trigger is the new
trigger decision 22 asks for; the resumed step's own checks (G2: the branch head, the reviewer's QA
approval) run again when it starts.
"""

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from odin.domain.commands import ODIN_COMMAND
from odin.domain.states import TaskState

RESUME_POINT_EVENT = "loop.resume_point"
RESUMED_EVENT = "loop.resumed"
REQUIREMENTS_ACCEPTED_EVENT = "requirements.accepted"
RESUMABLE_STATES = frozenset({TaskState.QA_IN_PROGRESS, TaskState.REVIEW_IN_PROGRESS})
# Failures of a QA/review step that are not the agent's (nothing to resume: the head moved, or the
# review's precondition failed).
NOT_RESUMABLE_FAILURES = frozenset({"branch_moved", "qa_approval_missing"})


def context_fingerprint(title: str, body: str, comments: Iterable[str]) -> str:
    """SHA-256 of what the context validator reads: the title, the body and the trusted comments'
    bodies in order (the caller leaves out Odin's own). A comment that is only the ``/odin``
    command (the re-trigger itself) is left out; any other text counts, so a comment with new
    context makes the requirements "changed"."""
    kept = [c for c in comments if c.strip() != ODIN_COMMAND]
    data = json.dumps({"title": title, "body": body, "comments": kept}, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _norm_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [" ".join(str(v).lower().split()) for v in value]


def same_requirements(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> bool:
    """Both validated-requirement sets say the same thing (case and spacing aside)."""
    if not a or not b:
        return False
    keys = ("requirements", "acceptance_criteria")
    return a.get("issue_type") == b.get("issue_type") and all(
        _norm_list(a.get(k)) == _norm_list(b.get(k)) for k in keys
    )


@dataclass(frozen=True)
class ResumePoint:
    """Recorded by a QA or review step right before it blocks on its own failure or stop. ``scope``
    is the id of the transition that started that step instance (``services.checkpoints``)."""

    state: TaskState
    sha: str
    requirements_version: int
    scope: int

    def as_payload(self) -> dict[str, Any]:
        return {"state": self.state.value, "sha": self.sha, "requirements_version": self.requirements_version,
                "scope": self.scope}  # fmt: skip

    @classmethod
    def from_payload(cls, data: object) -> "ResumePoint | None":
        if not isinstance(data, Mapping):
            return None
        state, sha, version, scope = (
            data.get("state"),
            data.get("sha"),
            data.get("requirements_version"),
            data.get("scope"),
        )
        if state not in {s.value for s in RESUMABLE_STATES} or not isinstance(sha, str) or not sha:
            return None
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (version, scope)):
            return None
        return cls(TaskState(state), sha, int(version), int(scope))  # type: ignore[arg-type]


@dataclass(frozen=True)
class QAVerdict:
    commit_sha: str
    approved: bool
    requirements_version: int


@dataclass(frozen=True)
class ResumeFacts:
    point: ResumePoint | None
    # The latest transition into BLOCKED (its from-state) and the id of the transition before it.
    blocked_from: TaskState | None
    before_block: int | None
    head_sha: str | None
    requirements_version: int
    live_head: str | None
    requirements_unchanged: bool
    latest_qa: QAVerdict | None


@dataclass(frozen=True)
class ResumeDecision:
    state: TaskState | None
    reason: str


def resume_target(facts: ResumeFacts) -> ResumeDecision:
    """Where a re-triggered task continues: the failed QA/review step (``state``), or None (the full
    flow) with the first reason that refused it."""
    p = facts.point
    if p is None or facts.blocked_from is None:
        return ResumeDecision(None, "no_resume_point")
    if p.state is not facts.blocked_from or p.scope != facts.before_block:
        return ResumeDecision(None, "blocked_elsewhere")
    if not facts.head_sha or p.sha != facts.head_sha or facts.live_head != p.sha:
        return ResumeDecision(None, "head_moved")
    if p.requirements_version != facts.requirements_version or not facts.requirements_unchanged:
        return ResumeDecision(None, "requirements_changed")
    if p.state is TaskState.REVIEW_IN_PROGRESS:
        qa = facts.latest_qa
        if qa is None or not qa.approved or qa.commit_sha != p.sha or qa.requirements_version != p.requirements_version:
            return ResumeDecision(None, "qa_approval_missing")
    return ResumeDecision(p.state, "resume")
