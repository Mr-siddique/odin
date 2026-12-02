# 0002. Explicit, audited state machine

- Status: Accepted
- Date: 2026-12-02

## Context
Spec §10 defines 13 states and requires every transition to be recorded with a timestamp and reason. Several spec guarantees are really constraints on transitions: a reply resumes evaluation but never execution, and a PR may only follow approval.

## Decision
- `domain/states.py` holds a forward-transition table. Every non-terminal state may also escape to `BLOCKED`, `FAILED` or `CANCELLED`. `BLOCKED` may only move to `CANCELLED`. `PR_CREATED`, `FAILED` and `CANCELLED` are terminal.
- `IMPLEMENTING → WAITING_FOR_CONTEXT` is allowed, for an unexpected blocker that needs a human answer (spec §5).
- All changes go through `services.tasks.transition()`, which writes a `TaskTransition` row.
- `Task.version` is an SQLAlchemy `version_id_col` (optimistic locking), so two workers cannot both advance the same task.
- Creating a task records a `None → RECEIVED` transition, then moves straight to `VALIDATING_CONTEXT` in the same transaction.

## Alternatives considered
- A state-machine library (for example `transitions`): extra dependency and less transparent than a dict for 13 states.
- An event-sourced task: more powerful, but more than the MVP needs. `TaskTransition` and `TaskEvent` give most of the audit value.

## Consequences
- Adding a state means updating the table, the tests and possibly the dashboard counts in `api/tasks.py`.
- "Active" means every state except `PR_CREATED`, `FAILED`, `CANCELLED` and `BLOCKED`. Re-labelling a blocked issue therefore creates a new task. See memory.md, open question 6.
