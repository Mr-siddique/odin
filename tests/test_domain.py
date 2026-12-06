import pytest

from odin.domain.gates import ApprovalKind, ApprovalRecord, evaluate_pr_gate
from odin.domain.states import (
    EXECUTION_STATES,
    TERMINAL_STATES,
    InvalidTransition,
    TaskState,
    allowed_transitions,
    ensure_transition,
)
from odin.github.signature import verify_signature

S = TaskState
SHA = "a" * 40
OLD = "b" * 40


def test_reply_resumes_evaluation_not_execution() -> None:
    assert allowed_transitions(S.WAITING_FOR_CONTEXT) == {S.VALIDATING_CONTEXT, S.BLOCKED, S.FAILED, S.CANCELLED}
    with pytest.raises(InvalidTransition):
        ensure_transition(S.WAITING_FOR_CONTEXT, S.IMPLEMENTING)


def test_cannot_skip_validation() -> None:
    for target in (S.READY_TO_START, S.IMPLEMENTING, S.APPROVED, S.PR_CREATED):
        with pytest.raises(InvalidTransition):
            ensure_transition(S.RECEIVED, target)


def test_pr_only_from_approved() -> None:
    sources = [s for s in TaskState if S.PR_CREATED in allowed_transitions(s)]
    assert sources == [S.APPROVED]


def test_issue_edit_can_interrupt_every_execution_state() -> None:
    for s in EXECUTION_STATES:
        ensure_transition(s, S.VALIDATING_CONTEXT)
    with pytest.raises(InvalidTransition):
        ensure_transition(S.PR_CREATED, S.VALIDATING_CONTEXT)


def test_terminal_states_are_final() -> None:
    for s in TERMINAL_STATES:
        assert allowed_transitions(s) == frozenset()
    assert allowed_transitions(S.BLOCKED) == {S.VALIDATING_CONTEXT, S.CANCELLED}


def _qa(sha: str = SHA, ok: bool = True, req: int = 1) -> ApprovalRecord:
    return ApprovalRecord(ApprovalKind.QA, sha, ok, req)


def _rv(sha: str = SHA, ok: bool = True, req: int = 1) -> ApprovalRecord:
    return ApprovalRecord(ApprovalKind.REVIEW, sha, ok, req)


def _gate(**kw):  # type: ignore[no-untyped-def]
    args = dict(
        context_validated=True,
        head_sha=SHA,
        requirements_version=1,
        latest_qa=_qa(),
        latest_review=_rv(),
        open_blocking_findings=0,
    )
    args.update(kw)
    return evaluate_pr_gate(**args)


def test_gate_allows_same_sha_approvals() -> None:
    assert _gate().allowed


@pytest.mark.parametrize(
    "kw",
    [
        {"latest_qa": _qa(sha=OLD)},
        {"latest_review": _rv(sha=OLD)},
        {"latest_qa": None},
        {"latest_review": _rv(ok=False)},
        {"latest_qa": ApprovalRecord(ApprovalKind.REVIEW, SHA, True, 1)},
        {"latest_review": _rv(req=0)},  # approved before the issue was edited
        {"requirements_version": 2},
        {"open_blocking_findings": 1},
        {"context_validated": False},
        {"head_sha": None},
    ],
)
def test_gate_refuses(kw: dict) -> None:  # type: ignore[type-arg]
    decision = _gate(**kw)
    assert not decision.allowed
    assert decision.reasons


def test_signature() -> None:
    import hashlib
    import hmac

    sig = "sha256=" + hmac.new(b"s", b"body", hashlib.sha256).hexdigest()
    assert verify_signature("s", b"body", sig)
    assert not verify_signature("s", b"tampered", sig)
    assert not verify_signature("", b"body", sig)  # fail closed without secret
    assert not verify_signature("s", b"body", None)
