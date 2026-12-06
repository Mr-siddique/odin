# 0002. Explicit, audited state machine

- Status: Accepted
- Date: 2026-12-02

## Context
Spec §10 defines 13 states and requires every transition to be recorded with a timestamp and reason. Several spec guarantees are really constraints on transitions: a reply resumes evaluation but never execution, and a PR may only follow approval.

## Decision
- `domain/states.py` holds a forward-transition table. Every non-terminal state may also escape to `BLOCKED`, `FAILED` or `CANCELLED`. `BLOCKED` may move to `CANCELLED`, or back to `VALIDATING_CONTEXT` when an insider re-triggers it (`/odin` or re-applying the label; ADR-0010). Intake is the only intended caller of `BLOCKED → VALIDATING_CONTEXT`; workers must not use it to retry. `PR_CREATED`, `FAILED` and `CANCELLED` are terminal.
- `IMPLEMENTING → WAITING_FOR_CONTEXT` is allowed, for an unexpected blocker that needs a human answer (spec §5).
- `READY_TO_START → QA_IN_PROGRESS / REVIEW_IN_PROGRESS` (added 2026-12-06, [ADR-0023](0023-robust-agent-reports-and-resume.md)): a re-trigger after a QA or review agent failure resumes that step on the same commit and requirements, still passing through `VALIDATING_CONTEXT → READY_TO_START` (G3).
- All changes go through `services.tasks.transition()`, which writes a `TaskTransition` row.
- `Task.version` is an SQLAlchemy `version_id_col` (optimistic locking), so two workers cannot both advance the same task.
- Creating a task records a `None → RECEIVED` transition, then moves straight to `VALIDATING_CONTEXT` in the same transaction.

## Alternatives considered
- A state-machine library (for example `transitions`): extra dependency and less transparent than a dict for 13 states.
- An event-sourced task: more powerful, but more than the MVP needs. `TaskTransition` and `TaskEvent` give most of the audit value.

## Consequences
- Adding a state means updating the table, the tests and possibly the dashboard counts in `api/tasks.py`.
- "Active" means every state except `PR_CREATED`, `FAILED`, `CANCELLED` and `BLOCKED`. Re-triggering a blocked issue resumes the same task; re-triggering after `PR_CREATED` starts nothing; after `FAILED`/`CANCELLED` it creates a fresh task (ADR-0010).
