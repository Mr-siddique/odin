# Project memory

Living notes for anyone (human or agent) picking up work. Update this in the same change as the work. Keep it short and current: delete entries that are no longer true rather than appending contradictions.

_Last updated: 2026-12-03_

## Current state

**Built and tested**
- FastAPI app factory, `/healthz`, structured JSON logging (structlog).
- State machine with all 13 spec states (§10) and an audited transition service.
- PR approval gate (pure function, same-SHA rule).
- GitHub webhook endpoint: HMAC verification (fails closed), delivery-ID dedup, handlers for `issues.labeled`, `issues.edited` and `issue_comment.created`.
- Context-validation step: posts focused clarifications, suppresses identical repeats and re-evaluates the full history after a reply; an `unsupported` issue gets a one-line notice (reason + retry hint) before BLOCKED. Spec scenarios B, C and D are covered by tests.
- DB models for tasks, transitions, events, clarifications, approvals, findings and webhook deliveries, plus Alembic migration `0001`.
- Dashboard read API under `/api` (bearer token).
- Worker (ADR-0012): DB-as-queue with leases (`worker/leases.py`), `run_claimed` with heartbeat, cooperative cancellation and classified outcomes (`worker/runner.py`, `outcomes.py`), migration `0003`. Process loop `worker/loop.Worker` (concurrency, poll, pause on APP_PAUSED, graceful shutdown) and CLI `odin-worker` (`worker/cli.py`: one shared httpx client, fail fast without App config or with clock skew > lease/6, registers only steps whose dependencies exist).
- Reminder job (ADR-0008 "Delivery"): `worker/reminders.run_reminders`, at most once per reminder via a compare-and-set Core UPDATE committed before the POST; version-neutral; transient → handed back with capped backoff, permanent → series stopped, 401 → worker pause.
- Claude context validator (ADR-0013, chunk 5): `agents/claude_context.ClaudeContextValidator`, one structured Messages API call (`output_config.format` json_schema from `ContextVerdict`, effort via `output_config.effort`, no `thinking` param on Opus 5.5), issue as escaped JSON in an `<untrusted_issue>` block, static cached system prompt. Truncated (`max_tokens`, `model_context_window_exceeded`)/refused output → BLOCKED; schema-invalid/inconsistent → transient. SDK errors → `agents/errors.AgentError` (401/402/403/404/spend cap → worker pause; 413 and "prompt is too long" → BLOCKED; 429/5xx/529/network and every other 4xx → retry, the unclassified 4xx logged at error as `context_validator.invalid_request`). `ANTHROPIC_CUSTOM_HEADERS` set → `odin-worker` exits 2. Posted questions hardened in `questions_for` (≤5, ≤300 chars, one line, Cc/Cf and blank-rendering characters stripped, HTML/`\`/brackets escaped, @mentions and `#N`/`owner/repo#N`/`GH-N` references neutralised with a ZWJ). Still-waiting note via `ContextVerdict.previous_questions_still_open` (or an exact question-hash match). The step re-checks the task version right before posting (`ensure_not_superseded` → SUPERSEDED, nothing posted). `ODIN_CONTEXT_EFFORT` is low/medium/high only. `agent.usage` events written immediately in their own transaction via a per-step sink (`agents/usage`). `odin-worker` builds the validator when `ODIN_ANTHROPIC_API_KEY` is set. Not yet run against the real API (no credits).
- GitHub App auth (ADR-0010): `github/app_auth.py` signs RS256 App JWTs and caches installation tokens per installation (refresh with <5 min left, one request per installation under concurrency). `GitHubClient(auth, installation_id)` sends the installation token and retries once on 401. `Repository.installation_id` (migration `0002`) is learned from each webhook's `installation.id`; `intake.record_installation` writes it once per delivery; `services/github_access.client_for` treats it as a cache (looks it up via `GET /repos/{o}/{r}/installation` when missing, re-resolves once on a 404 token exchange). `GitHubAppAuthError` carries `status_code`, `transient` and `retry_after` (rate-limit reset only used on rate-limit responses); waiters on a failed token exchange share the failure (generation counter). `GitHubClient` refuses any URL outside `api_url` (scheme/host/port, path boundary, no userinfo, no redirects), so the token never leaves GitHub. A 401 invalidates the cached token only if it is still the token that failed. Odin's own comments are detected by `performed_via_github_app.id == ODIN_GITHUB_APP_ID` or the bot login (`orchestrator/comments.is_odin_identity`, used for trust: `trusted_view`, `odin_authored`); intake's "don't re-trigger" check also accepts `CLARIFICATION_MARKER` (`is_odin_authored`). `ODIN_GITHUB_TOKEN` is gone.

**Not built yet** (rough order)
1. ~~Worker process loop and reminder job~~: done in chunk 3c (see "Built"). Steps for `READY_TO_START`, `IMPLEMENTING`, `FIXING`, … arrive with chunks 4+.
2. ~~Concrete `ContextValidator`~~: done in chunk 5 (ADR-0013). Still to do: a first live run against the API once the account has credits (`ODIN_TEST_ANTHROPIC_LIVE=1 uv run pytest tests/test_claude_context.py -k live`), and checking `cache_read_input_tokens > 0` on a second evaluation.
3. **Isolated workspace**: clone the target repo into a sandbox (container) per task, with no host credentials (G6).
4. Developer, QA and Reviewer implementations, plus the fix loop with iteration counting.
5. GitHub client methods for branches, pushes and PR creation. PR creation must call the gate (G2).
6. Cost/usage tracking: `agent.usage` events with model and tokens exist (ADR-0013); no dollar cost stored (derive from tokens and model). Future agents call `agents.usage.report_usage` after each billed call.
7. ~~Dashboard UI~~: **deferred** until the backend works end to end (see product decision 6).
8. ~~`/odin` comment trigger~~: done (ADR-0010). Nothing constructs a `GitHubClient` yet; the worker will, from `Repository.installation_id`.

## Gotchas learned

- SQLite (tests) vs Postgres (prod): the active-task partial unique index is declared for both dialects in `models.py` and in migration `0001`. Keep both when editing.
- `Task` uses SQLAlchemy `version_id_col`. Concurrent updates raise `StaleDataError`, which is intended. Workers must catch it and retry or skip.
- Migration `0001` verified on real Postgres 17 (Docker) on 2026-12-02: upgrade, `alembic check` and the partial index all OK.
- `uv run alembic …` reads `ODIN_DATABASE_URL`. Point it at a scratch SQLite file to test migrations without Docker.
- Repeated questions are detected by the verdict flag `previous_questions_still_open` or a normalized hash of the question list (`Clarification.questions_hash`), never the comment body.
- Migration `0002` (`repositories.installation_id`) verified on SQLite and Postgres 17 on 2026-12-02: upgrade, `alembic check`, downgrade to `0001` and re-upgrade.
- `issue.performed_via_github_app` in an `issues.edited` payload describes who *created* the issue, not who edited it. Only `sender` identifies the editor (regression test in `test_intake_and_context.py`).
- Worker tests must not use the in-memory `StaticPool` fixture: it shares one connection between sessions, so the heartbeat's commit would also commit the step's pending writes. Use a file-backed SQLite database with `NullPool` (the worker test files do this).
- `ix_tasks_claim` differs by dialect: Postgres uses `not_before NULLS FIRST, id` (so the claim query can use the index), and SQLite rejects `NULLS FIRST` in an index. `models.py` declares both, with `ddl_if` and `info={"dialect": ...}`, and `migrations/env.py` has an `include_object` filter that compares only the current dialect's index. Without the filter, `alembic check` gives random results.
- Migration `0001` was regenerated on 2026-12-02, before any deploy. From now on, add new migrations instead of editing `0001`.
- Any background write to a `tasks` row that is not a business change (leases, reminder bookkeeping) must be a Core UPDATE that pins `updated_at`, never an ORM change: an ORM write bumps `Task.version`, which makes a concurrent webhook's commit raise `StaleDataError` (the route 500s) and makes `is_superseded` cancel a running step.
- Reminder bookkeeping after a claim must match the claim's series (`last_prompted_at`), not just `(state, reminders_sent)`: a new series reaches the same `n` again (ABA). And an ORM assignment equal to the loaded value is not flushed; `transition()` uses `flag_modified` so a background Core UPDATE made after the load is still overwritten.
- A GitHub write that failed is only "not sent" when it provably never reached GitHub (connect errors, token errors, 4xx). A timeout after sending, a 5xx or an unreadable response may mean it was created: never retry such a write blindly (`worker.reminders.sent_nothing`). Chunk 4+ PR/branch steps must check for the existing object instead.
- While `WAITING_FOR_CONTEXT`, `Task.attempts` / `last_error` belong to the reminder job (consecutive pre-send failures); no step runs in that state.
- Don't register a step whose dependency is missing: it raises `WorkerConfigError` → APP_PAUSED and stalls the whole worker, reminders included (`worker/cli.worker_steps`).
- `Worker` takes an injectable `clock` and `sleep`; tests advance a fake clock in the sleep instead of waiting. The full-slots wait and the shutdown grace still use real time, so tests keep those tiny.

- `anthropic` 2.x is built on **`httpx2`**, not `httpx`: it cannot share the worker's `httpx.AsyncClient`, and test transports must be `httpx2.MockTransport` passed via `anthropic.DefaultAsyncHttpxClient(transport=...)`.
- Opus 5.5 returns 400 for forced `tool_choice` (`any`/`tool`), `thinking: disabled`, thinking budgets and `temperature`/`top_p`/`top_k`. Use structured outputs and `output_config.effort`.
- Pass the Anthropic key **and** base URL explicitly: otherwise the SDK reads `ANTHROPIC_API_KEY` / a local profile / `ANTHROPIC_BASE_URL` from the environment. Don't set `ANTHROPIC_LOG=debug` in production.
- `Settings` reads `.env`: tests that depend on "no Anthropic key" set `anthropic_api_key=SecretStr("")` explicitly (the conftest fixture does), or a developer's `.env` would change their behaviour.
- `CLARIFICATION_MARKER` is **not proof of authorship**: it is an invisible HTML comment anyone can type. Use it only to avoid re-triggering on Odin's own comments (intake). Every trust decision (what reaches an agent, the `odin_authored` label) uses identity only: `is_odin_identity` (App ID or bot login). QA chunk 5 F2 was an outsider smuggling text to the validator this way.
- The Anthropic SDK reads `ANTHROPIC_CUSTOM_HEADERS` even with an explicit key, and its headers override the auth header. `ClaudeContextValidator.from_settings` refuses while it is set. Other SDK env reads checked (2.16): `ANTHROPIC_API_KEY`/`AUTH_TOKEN`/`PROFILE`/`BASE_URL` are ignored with explicit key+base URL; `ANTHROPIC_LOG`, `ANTHROPIC_OPEN_TELEMETRY*` and `ANTHROPIC_WEBHOOK_SIGNING_KEY` do not touch auth, headers or the URL.
- Markdown escaping must double `\` before escaping `[`/`]`, or a model-supplied `\[` becomes an escaped backslash plus a live `[`.
- `questions_for` escapes its output once; `render_questions` expects that output and must not re-escape it (escaping is not idempotent).
- A step's GitHub write is irreversible, and the heartbeat notices supersession only every `lease/3`: call `services.tasks.ensure_not_superseded` right before posting (chunk 5 review F2: a reply during the Claude call otherwise produced an orphan comment and a duplicate on rerun).
- The runner commits the step session's initial read before the step runs (no idle-in-transaction during LLM calls). It opens that session with `expire_on_commit=False` explicitly: an expired `Task` would lazy-load `task.repository` → `MissingGreenlet`. A step must do slow work before its first DB statement.
- Redact secrets with `odin.redaction.redact_secrets` (shared by `worker.outcomes.describe_error` and the Claude validator's logs); don't add per-module patterns.
- With an LLM validator, an exact hash of the questions never matches twice (it rewords). Repeat detection relies on the verdict's `previous_questions_still_open` flag.

## Product decisions (2026-12-02)

1. Only the issue author and repo insiders can supply context (ADR-0007).
2. Once started, a task runs to completion. Closing the issue or removing the label does not stop it (ADR-0009).
3. An issue edit mid-run interrupts, re-validates, then resumes on the same branch with only the delta (ADR-0006).
4. No timeout while waiting. Odin waits for a reply webhook (ADR-0008).
5. A reply that doesn't answer gets a "still waiting" note. With no reply, reminders go out at 1d, 2d and 4d, max 3 (ADR-0008).
6. **No dashboard UI for now.** Focus on the backend pipeline first. Keep the existing small `/api` endpoints (repository registration and task inspection, useful for debugging), but don't extend them for dashboard needs. Keep writing `TaskEvent`s, including `agent.usage` for cost, so the data exists when the dashboard is built.
7. Triggers: the `agent` label **and** a `/odin` comment, both insiders only (issue authors can answer questions but not start work). Re-trigger: BLOCKED resumes, PR_CREATED is ignored, FAILED/CANCELLED starts fresh. Odin acts as GitHub App `super-coder-odin`, not a personal token (ADR-0010).

## Product decisions (2026-12-03)

8. A PR Odin opened that is closed without merging leaves the task `PR_CREATED`; re-triggering stays ignored. No `pull_request.closed` handling.
9. A reminder that hits a permanent GitHub error stops the series and the task keeps waiting in `WAITING_FOR_CONTEXT` (no move to BLOCKED).
10. Context validator effort stays `medium` (the default, ADR-0013).
11. An issue Claude classifies as `unsupported` gets a one-line GitHub comment saying Odin can't work on it and why (e.g. it is a question, not a code change), plus how to retry (edit, then a maintainer removes and re-adds the label; a plain edit does not resume a BLOCKED task). The task still goes to BLOCKED. Built 2026-12-03 (ADR-0013, `ContextVerdict.unsupported_reason`).
12. The fix-loop round count (`fix_iterations`) is **not** reset by an issue edit or by unblocking a BLOCKED task: the 3-round budget is per task, so repeated edits can't buy unlimited rounds (applies when the fix loop is built, chunk 9).

## Open questions

1. Should a trusted **comment** (not an edit) posted mid-run also interrupt the run? Currently it is only recorded.
2. BLOCKED vs FAILED semantics (scenario F). Re-trigger recovery is decided (ADR-0010: BLOCKED resumes, FAILED/CANCELLED starts fresh); when to *choose* BLOCKED vs FAILED is still open.
3. What counts as a "substantial" fix iteration (§8)? For now, every fix commit counts.
4. Is ADR-0008's reading of "1d–2d–4d" (reminders only when there is no reply) right?
5. **Known gap (G4):** a context-validation comment (questions, still-waiting or unsupported notice) whose POST times out *after* GitHub created it is retried as transient and posted again (strict xfail `test_ambiguous_post_failure_does_not_duplicate`). The reminder job already handles this ("outcome unknown"). Fix candidates: look for an existing Odin comment created since the claim before posting, or treat ambiguous failures as posted. Decide before chunk 10 (PR/branch writes need the same).

## Session log

- 2026-12-03: Decision 11 committed after QA (4 low: F1/F2/F4 fixed, F3 duplicate-on-ambiguous-POST recorded as open question 5) and senior review (2 low + nits, all fixed): the retry hint says "a maintainer" (outside authors can't label), `previous_questions_still_open` wording excludes notices, label shown verbatim, no "….". ADR-0006/0010 point at decision 12.
- 2026-12-03: Product decision 11 built (dev agent): an `unsupported` verdict posts one marker-prefixed line with the sanitised `unsupported_reason` (≤200 chars, `_plain`+`_escape`, generic fallback when empty) and the retry hint (edit, then remove and re-add the trigger label), after `ensure_not_superseded`; `Clarification(kind="unsupported")` + `context.unsupported_posted` event; then BLOCKED. No schema change. ADR-0013 updated.
- 2026-12-03: Chunk 5 committed after QA (6 findings), senior review (6) and a focused re-review (5 low). Last fixes: a `previous_questions_still_open` flag never hides a new conflict; `run_context_validation` refuses a task with unflushed changes (an autoflush would make the pre-post check report a false SUPERSEDED); full GitHub issue URLs in questions are an accepted residual (they still create cross-references). Never run against the live API yet: first live run on odin-sandbox must confirm the schema is accepted, prompt caching hits (`cache_read_input_tokens > 0` on the second call) and the questions are good.
- 2026-12-03: Chunk 5 senior-review fixes (dev agent): F2 (high) re-check the version before posting a clarification (`services.tasks.TaskSuperseded`/`ensure_not_superseded`, the runner's supersession signal is now public); F1 the runner commits the step's read before slow work (`expire_on_commit=False`), no transaction open during `evaluate`; F3 owner decision: `ContextVerdict.previous_questions_still_open` + prompt → still-waiting note with an LLM; F4 `#N`/`GH-N` references neutralised; F5 `context_effort` limited to low/medium/high; nits: shared `odin.redaction`, ADR-0013 JSON-escape wording, dropped the moot post-deploy re-post note. Postgres tests run on a scratch DB (dropped). ADR-0004/0012/0013 updated.
- 2026-12-03: Chunk 5 QA fixes (dev agent): F2 trust decisions use identity only, never the body marker (`is_odin_identity`); F1 `\` escaped before brackets; F3 all Cc/Cf (+ blank-rendering) characters stripped from questions; F4 owner decision: unclassified 4xx (incl. config 400s) transient + logged at error, 413/"prompt is too long" stay permanent; F5 `model_context_window_exceeded` → permanent; F6 owner decision: `ANTHROPIC_CUSTOM_HEADERS` set → refuse to start (exit 2). ADR-0013 and ADR-0007 updated.
- 2026-12-03: Chunk 5 (Claude `ContextValidator`, ADR-0013) built by the dev agent: structured output, prompt-injection framing, question hardening on the rendering side, Anthropic error classification, `agent.usage` events, worker wiring. Tests use a mocked transport only; no live API call made.
- 2026-12-03: Chunk 3c committed after a focused re-review. Last fixes: `reset_retry_budget` force-writes `attempts`/`not_before`/`last_error` (`flag_modified`), so a reminder retry count written after a webhook loaded the task can't survive the transition (review N1); `odin-worker` exits 1 when it had to abandon a stuck step (N2).
- 2026-12-03: Chunk 3c senior-review fixes: ambiguous reminder POST failures (read timeout, 5xx, unreadable response) consume the reminder instead of handing it back (H1); `cli.main` hard-exits with `os._exit` when a step was abandoned (M1); pre-send reminder retries back off exponentially via `Task.attempts` and stop after `worker_max_attempts`, no event per retry (M2); reminder job honours shutdown, stop event only when matched, clock check midpoint, dead code removed (L1-L5). ADR-0008/0012 updated.
- 2026-12-03: Chunk 3c QA fixes: reminder claims carry `last_prompted_at` as series identity (stale claim could post a duplicate in a new series, ABA); `transition()` forces `next_reminder_at = NULL` (`flag_modified`); second signal during the drain cancels in-flight work; cancellation wait is bounded; worker settings validated. ADR-0008/0012 updated.
- 2026-12-03: Chunk 3c (worker process loop, `odin-worker` CLI, reminder job) built by the dev agent. Clock skew: startup check instead of DB `now()`; reminder delivery at most once. ADR-0012 and ADR-0008 updated. No schema change.
- 2026-12-02: Chunk 3b (worker core: leases, run_claimed, failure classification, migration 0003) built with dev, QA and a fresh senior reviewer. The review's high finding (a superseded step's writes could commit) is fixed with a version-guarded lease release. ADR-0012.
- 2026-12-02: Chunk 3a (GitHub access for the worker: error classification, single-flight on failure, installation-id lookup) built with dev, QA and a fresh senior reviewer. ADR-0011.
- 2026-12-02: Chunk 2 (`/odin` trigger) built with dev, QA and two senior-review rounds. Owner decisions: insiders only start work; re-trigger resumes BLOCKED, ignores PR_CREATED. Review fixes: savepoint race handling, a GitHub-accurate parser made linear-time (a crafted comment took 7.4 s), template-applied labels from outsiders ignored.
- 2026-12-02: Chunk 1 (GitHub App auth) built under the multi-agent protocol (dev, QA, senior review, fix round). Review findings 1, 2, 4, 7, 8 fixed; 3, 5, 6 deferred to the worker chunk (see Not built #1).
- 2026-12-02: GitHub App `super-coder-odin` created and installed; private sandbox repo `Mr-siddique/odin-sandbox` (with `agent` label) created; local Postgres running via Docker.
- 2026-12-02: Dashboard UI deferred until the backend works well.
- 2026-12-02: Product decisions recorded as ADR-0006 to ADR-0009, with tests. The owner asked to keep initialization lean: no further feature code without being asked.
- 2026-12-02: Repository initialized. Product renamed from "Angel" to "Odin" (spec updated). Scaffold, guardrails and decision records 0001–0005 added.
