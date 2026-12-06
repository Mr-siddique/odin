"""Task lifecycle state machine (spec §10).

This module is the single source of truth for which transitions are legal.
Never assign ``Task.state`` directly — go through ``odin.services.tasks.transition``.
"""

from enum import StrEnum


class TaskState(StrEnum):
    RECEIVED = "RECEIVED"
    VALIDATING_CONTEXT = "VALIDATING_CONTEXT"
    WAITING_FOR_CONTEXT = "WAITING_FOR_CONTEXT"
    READY_TO_START = "READY_TO_START"
    IMPLEMENTING = "IMPLEMENTING"
    QA_IN_PROGRESS = "QA_IN_PROGRESS"
    REVIEW_IN_PROGRESS = "REVIEW_IN_PROGRESS"
    FIXING = "FIXING"
    APPROVED = "APPROVED"
    PR_CREATED = "PR_CREATED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


S = TaskState

# States after context was accepted and before the PR exists. An issue edit in any of these
# interrupts the work and sends the task back to re-validation (ADR-0006).
EXECUTION_STATES: frozenset[TaskState] = frozenset(
    {S.READY_TO_START, S.IMPLEMENTING, S.QA_IN_PROGRESS, S.REVIEW_IN_PROGRESS, S.FIXING, S.APPROVED}
)

# Any non-terminal state may also move to BLOCKED, FAILED or CANCELLED (see _ESCAPES).
_FORWARD: dict[TaskState, frozenset[TaskState]] = {
    S.RECEIVED: frozenset({S.VALIDATING_CONTEXT}),
    S.VALIDATING_CONTEXT: frozenset({S.WAITING_FOR_CONTEXT, S.READY_TO_START}),
    # A human reply resumes *evaluation*, never execution (spec §17.3).
    S.WAITING_FOR_CONTEXT: frozenset({S.VALIDATING_CONTEXT}),
    # Or, after a re-trigger, straight back to the QA or review step whose agent failed, on the same
    # commit and requirements (decision 33, ADR-0023; ``domain.resume``).
    S.READY_TO_START: frozenset({S.IMPLEMENTING, S.QA_IN_PROGRESS, S.REVIEW_IN_PROGRESS}),
    # Unexpected blocker during implementation -> ask for clarification (spec §5).
    S.IMPLEMENTING: frozenset({S.QA_IN_PROGRESS, S.WAITING_FOR_CONTEXT}),
    S.QA_IN_PROGRESS: frozenset({S.REVIEW_IN_PROGRESS, S.FIXING}),
    S.REVIEW_IN_PROGRESS: frozenset({S.APPROVED, S.FIXING}),
    S.FIXING: frozenset({S.QA_IN_PROGRESS}),
    S.APPROVED: frozenset({S.PR_CREATED}),
}
for _s in EXECUTION_STATES:
    _FORWARD[_s] = _FORWARD[_s] | {S.VALIDATING_CONTEXT}  # issue edited mid-run

TERMINAL_STATES: frozenset[TaskState] = frozenset({S.PR_CREATED, S.FAILED, S.CANCELLED})
# BLOCKED needs a human; it is not "active" but can still be cancelled.
INACTIVE_STATES: frozenset[TaskState] = TERMINAL_STATES | {S.BLOCKED}
ACTIVE_STATES: frozenset[TaskState] = frozenset(TaskState) - INACTIVE_STATES

_ESCAPES = frozenset({S.BLOCKED, S.FAILED, S.CANCELLED})


def allowed_transitions(state: TaskState) -> frozenset[TaskState]:
    if state in TERMINAL_STATES:
        return frozenset()
    if state is S.BLOCKED:
        # A human re-trigger (label or /odin) resumes the same task from re-validation.
        return frozenset({S.VALIDATING_CONTEXT, S.CANCELLED})
    return _FORWARD.get(state, frozenset()) | _ESCAPES


class InvalidTransition(ValueError):
    def __init__(self, from_state: TaskState, to_state: TaskState) -> None:
        super().__init__(f"Illegal task transition {from_state} -> {to_state}")
        self.from_state = from_state
        self.to_state = to_state


def ensure_transition(from_state: TaskState, to_state: TaskState) -> None:
    if to_state not in allowed_transitions(from_state):
        raise InvalidTransition(from_state, to_state)
