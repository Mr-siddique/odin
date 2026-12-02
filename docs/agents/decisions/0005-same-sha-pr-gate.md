# 0005. Same-SHA PR gate as a pure function

- Status: Accepted
- Date: 2026-12-02

## Context
Spec §8 and §9: QA and review approvals must refer to the exact same commit. Any new commit invalidates both, and no PR may use stale approvals.

## Decision
- Approvals are rows (`Approval`) bound to a `commit_sha`. They are never updated, only appended.
- `domain.gates.evaluate_pr_gate()` is a pure function. It takes the latest QA and review approvals, the current head SHA, the count of open blocking findings and the context-validated flag, and returns `allowed` plus human-readable `reasons`.
- The head SHA passed in must be read from the branch at PR time, not from a cached field, so a push nobody expected also invalidates approvals.

## Alternatives considered
- An `approved_sha` column on `Task`: simpler, but it loses history and makes stale-approval bugs easy.

## Consequences
- The gate's `reasons` should be logged as a `TaskEvent` and shown on the dashboard when a PR is refused.
