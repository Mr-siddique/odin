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
- GitHub App auth (ADR-0010): `github/app_auth.py` signs RS256 App JWTs and caches installation tokens per installation (refresh with <5 min left, one request per installation under concurrency). `GitHubClient(auth, installation_id)` sends the installation token and retries once on 401. `Repository.installation_id` (migration `0002`) is learned from each webhook's `installation.id`; `intake.record_installation` writes it once per delivery; `services/github_access.client_for` treats it as a cache (looks it up via `GET /repos/{o}/{r}/installation` when missing, re-resolves once on a 404 token exchange). `GitHubAppAuthError` carries `status_code`, `transient` and `retry_after` (rate-limit reset only used on rate-limit responses); waiters on a failed token exchange share the failure (generation counter). `GitHubClient` refuses any URL outside `api_url` (scheme/host/port, path boundary, no userinfo, no redirects), so the token never leaves GitHub. A 401 invalidates the cached token only if it is still the token that failed. Odin's own comments are detected by `performed_via_github_app.id == ODIN_GITHUB_APP_ID`, the bot login, or `CLARIFICATION_MARKER` (`orchestrator/comments.is_odin_authored`). `ODIN_GITHUB_TOKEN` is gone.

**Not built yet** (rough order)
1. **Worker process loop** (chunk 3c; the core is built in `src/odin/worker/`, ADR-0012). The worker core picks up tasks in actionable states (`VALIDATING_CONTEXT`, `READY_TO_START`, `FIXING`, …) and runs the orchestrator steps. Intended design: DB-as-queue with `SELECT … FOR UPDATE SKIP LOCKED` (see ADR-0003).
   Built for it in chunk 3a: `services/github_access.client_for` and classified auth errors. The worker must map `transient` errors to backoff (honouring `retry_after`) and non-transient ones (e.g. 404 = App not installed) to `BLOCKED`.
   Worker design rules from the chunk 3a review:
   - A 401 from the token exchange or lookup (App JWT rejected: wrong issuer, revoked key, clock skew) and config errors (`status_code is None and not transient`) are **App-wide**: alert loudly and pause, don't BLOCK each task one by one.
   - Classify errors from normal REST calls with `github/errors.classify_response(exc.response, now=...)`; `GitHubClient` still raises `httpx.HTTPStatusError`.
   - Cap `retry_after` (e.g. 1 hour) before scheduling a retry.
   - Call `client_for` in a short transaction and commit before long agent work: its flush updates the `repositories` row and holds that lock until commit. Share one `httpx.AsyncClient` per worker process.
   - Concurrent `client_for` calls on a stale id each do their own lookup (a few extra GETs). This is acceptable.
   - `find_repo_installation` raises `ValueError` (not `GitHubAppAuthError`) for a malformed `full_name`; treat it as permanent.
1a. **Reminder job**: periodically run `due_reminder_tasks` and `send_reminder_if_due` (ADR-0008).
2. **Concrete `ContextValidator`** (LLM-backed). Only the Protocol exists.
3. **Isolated workspace**: clone the target repo into a sandbox (container) per task, with no host credentials (G6).
4. Developer, QA and Reviewer implementations, plus the fix loop with iteration counting.
5. GitHub client methods for branches, pushes and PR creation. PR creation must call the gate (G2).
6. Cost/usage tracking: agents should emit `TaskEvent(kind="agent.usage")` with model, tokens and cost.
7. ~~Dashboard UI~~: **deferred** until the backend works end to end (see product decision 6).
8. ~~`/odin` comment trigger~~: done (ADR-0010). Nothing constructs a `GitHubClient` yet; the worker will, from `Repository.installation_id`.

## Gotchas learned

- SQLite (tests) vs Postgres (prod): the active-task partial unique index is declared for both dialects in `models.py` and in migration `0001`. Keep both when editing.
- `Task` uses SQLAlchemy `version_id_col`. Concurrent updates raise `StaleDataError`, which is intended. Workers must catch it and retry or skip.
- Migration `0001` verified on real Postgres 17 (Docker) on 2026-12-02: upgrade, `alembic check` and the partial index all OK.
- `uv run alembic …` reads `ODIN_DATABASE_URL`. Point it at a scratch SQLite file to test migrations without Docker.
- Repeated questions are detected by a normalized hash of the question list (`Clarification.questions_hash`), not the comment body.
- Migration `0002` (`repositories.installation_id`) verified on SQLite and Postgres 17 on 2026-12-02: upgrade, `alembic check`, downgrade to `0001` and re-upgrade.
- `issue.performed_via_github_app` in an `issues.edited` payload describes who *created* the issue, not who edited it. Only `sender` identifies the editor (regression test in `test_intake_and_context.py`).
- Worker tests must not use the in-memory `StaticPool` fixture: it shares one connection between sessions, so the heartbeat's commit would also commit the step's pending writes. Use a file-backed SQLite database with `NullPool` (the worker test files do this).
- `ix_tasks_claim` differs by dialect: Postgres uses `not_before NULLS FIRST, id` (so the claim query can use the index), and SQLite rejects `NULLS FIRST` in an index. `models.py` declares both, with `ddl_if` and `info={"dialect": ...}`, and `migrations/env.py` has an `include_object` filter that compares only the current dialect's index. Without the filter, `alembic check` gives random results.
- Migration `0001` was regenerated on 2026-12-02, before any deploy. From now on, add new migrations instead of editing `0001`.

## Product decisions (2026-12-02)

1. Only the issue author and repo insiders can supply context (ADR-0007).
2. Once started, a task runs to completion. Closing the issue or removing the label does not stop it (ADR-0009).
3. An issue edit mid-run interrupts, re-validates, then resumes on the same branch with only the delta (ADR-0006).
4. No timeout while waiting. Odin waits for a reply webhook (ADR-0008).
5. A reply that doesn't answer gets a "still waiting" note. With no reply, reminders go out at 1d, 2d and 4d, max 3 (ADR-0008).
6. **No dashboard UI for now.** Focus on the backend pipeline first. Keep the existing small `/api` endpoints (repository registration and task inspection, useful for debugging), but don't extend them for dashboard needs. Keep writing `TaskEvent`s, including `agent.usage` for cost, so the data exists when the dashboard is built.
7. Triggers: the `agent` label **and** a `/odin` comment, both insiders only (issue authors can answer questions but not start work). Re-trigger: BLOCKED resumes, PR_CREATED is ignored, FAILED/CANCELLED starts fresh. Odin acts as GitHub App `super-coder-odin`, not a personal token (ADR-0010).

## Open questions

1. Should a trusted **comment** (not an edit) posted mid-run also interrupt the run? Currently it is only recorded.
2. Should an issue edit, or unblocking a BLOCKED task (ADR-0010), reset the `fix_iterations` budget? Decide with the fix loop.
3. BLOCKED vs FAILED semantics (scenario F). Re-trigger recovery is decided (ADR-0010: BLOCKED resumes, FAILED/CANCELLED starts fresh); when to *choose* BLOCKED vs FAILED is still open.
4. What counts as a "substantial" fix iteration (§8)? For now, every fix commit counts.
5. Is ADR-0008's reading of "1d–2d–4d" (reminders only when there is no reply) right?
6. If a PR Odin opened is closed without merging, the task stays `PR_CREATED` and re-triggering is ignored. Should Odin listen for `pull_request.closed` and allow a fresh run? (Needs the `pull_request` webhook event.)

## Session log

- 2026-12-02: Chunk 3b (worker core: leases, run_claimed, failure classification, migration 0003) built with dev, QA and a fresh senior reviewer. The review's high finding (a superseded step's writes could commit) is fixed with a version-guarded lease release. ADR-0012.
- 2026-12-02: Chunk 3a (GitHub access for the worker: error classification, single-flight on failure, installation-id lookup) built with dev, QA and a fresh senior reviewer. ADR-0011.
- 2026-12-02: Chunk 2 (`/odin` trigger) built with dev, QA and two senior-review rounds. Owner decisions: insiders only start work; re-trigger resumes BLOCKED, ignores PR_CREATED. Review fixes: savepoint race handling, a GitHub-accurate parser made linear-time (a crafted comment took 7.4 s), template-applied labels from outsiders ignored.
- 2026-12-02: Chunk 1 (GitHub App auth) built under the multi-agent protocol (dev, QA, senior review, fix round). Review findings 1, 2, 4, 7, 8 fixed; 3, 5, 6 deferred to the worker chunk (see Not built #1).
- 2026-12-02: GitHub App `super-coder-odin` created and installed; private sandbox repo `Mr-siddique/odin-sandbox` (with `agent` label) created; local Postgres running via Docker.
- 2026-12-02: Dashboard UI deferred until the backend works well.
- 2026-12-02: Product decisions recorded as ADR-0006 to ADR-0009, with tests. The owner asked to keep initialization lean: no further feature code without being asked.
- 2026-12-02: Repository initialized. Product renamed from "Angel" to "Odin" (spec updated). Scaffold, guardrails and decision records 0001–0005 added.
