# Project memory

Living notes for anyone (human or agent) picking up work. Update this in the same change as the work. Keep it short and current: delete entries that are no longer true rather than appending contradictions.

_Last updated: 2026-12-02_

## Current state

**Built and tested**
- FastAPI app factory, `/healthz`, structured JSON logging (structlog).
- State machine with all 13 spec states (§10) and an audited transition service.
- PR approval gate (pure function, same-SHA rule).
- GitHub webhook endpoint: HMAC verification (fails closed), delivery-ID dedup, handlers for `issues.labeled`, `issues.edited` and `issue_comment.created`.
- Context-validation step: posts focused clarifications, suppresses identical repeats and re-evaluates the full history after a reply. Spec scenarios B, C and D are covered by tests.
- DB models for tasks, transitions, events, clarifications, approvals, findings and webhook deliveries, plus Alembic migration `0001`.
- Dashboard read API under `/api` (bearer token).

**Not built yet** (rough order)
1. **Worker / job runner** that picks up tasks in actionable states (`VALIDATING_CONTEXT`, `READY_TO_START`, `FIXING`, …) and runs the orchestrator steps. Intended design: DB-as-queue with `SELECT … FOR UPDATE SKIP LOCKED` (see ADR-0003).
1a. **Reminder job**: periodically run `due_reminder_tasks` and `send_reminder_if_due` (ADR-0008).
2. **Concrete `ContextValidator`** (LLM-backed). Only the Protocol exists.
3. **Isolated workspace**: clone the target repo into a sandbox (container) per task, with no host credentials (G6).
4. Developer, QA and Reviewer implementations, plus the fix loop with iteration counting.
5. GitHub client methods for branches, pushes and PR creation. PR creation must call the gate (G2).
6. Cost/usage tracking: agents should emit `TaskEvent(kind="agent.usage")` with model, tokens and cost.
7. ~~Dashboard UI~~: **deferred** until the backend works end to end (see product decision 6).
8. **GitHub App auth + `/odin` trigger** (ADR-0010). The App `super-coder-odin` exists and is configured; the code still uses a token.

## Gotchas learned

- SQLite (tests) vs Postgres (prod): the active-task partial unique index is declared for both dialects in `models.py` and in migration `0001`. Keep both when editing.
- `Task` uses SQLAlchemy `version_id_col`. Concurrent updates raise `StaleDataError`, which is intended. Workers must catch it and retry or skip.
- Migration `0001` verified on real Postgres 17 (Docker) on 2026-12-02: upgrade, `alembic check` and the partial index all OK.
- `uv run alembic …` reads `ODIN_DATABASE_URL`. Point it at a scratch SQLite file to test migrations without Docker.
- Repeated questions are detected by a normalized hash of the question list (`Clarification.questions_hash`), not the comment body.
- Migration `0001` was regenerated on 2026-12-02, before any deploy. From now on, add new migrations instead of editing `0001`.

## Product decisions (2026-12-02)

1. Only the issue author and repo insiders can supply context (ADR-0007).
2. Once started, a task runs to completion. Closing the issue or removing the label does not stop it (ADR-0009).
3. An issue edit mid-run interrupts, re-validates, then resumes on the same branch with only the delta (ADR-0006).
4. No timeout while waiting. Odin waits for a reply webhook (ADR-0008).
5. A reply that doesn't answer gets a "still waiting" note. With no reply, reminders go out at 1d, 2d and 4d, max 3 (ADR-0008).
6. **No dashboard UI for now.** Focus on the backend pipeline first. Keep the existing small `/api` endpoints (repository registration and task inspection, useful for debugging), but don't extend them for dashboard needs. Keep writing `TaskEvent`s, including `agent.usage` for cost, so the data exists when the dashboard is built.
7. Triggers: the `agent` label **and** a `/odin` comment. Odin acts as GitHub App `super-coder-odin`, not a personal token (ADR-0010).

## Open questions

1. Should a trusted **comment** (not an edit) posted mid-run also interrupt the run? Currently it is only recorded.
2. Should an issue edit reset the `fix_iterations` budget?
3. BLOCKED vs FAILED semantics (scenario F) and recovery. Re-labelling after BLOCKED or FAILED currently creates a fresh task.
4. What counts as a "substantial" fix iteration (§8)? For now, every fix commit counts.
5. Is ADR-0008's reading of "1d–2d–4d" (reminders only when there is no reply) right?

## Session log

- 2026-12-02: GitHub App `super-coder-odin` created and installed; private sandbox repo `Mr-siddique/odin-sandbox` (with `agent` label) created; local Postgres running via Docker.
- 2026-12-02: Dashboard UI deferred until the backend works well.
- 2026-12-02: Product decisions recorded as ADR-0006 to ADR-0009, with tests. The owner asked to keep initialization lean: no further feature code without being asked.
- 2026-12-02: Repository initialized. Product renamed from "Angel" to "Odin" (spec updated). Scaffold, guardrails and decision records 0001–0005 added.
