# 0012. Worker: DB-as-queue with leases, classified failures, cooperative interruption

- Status: Accepted for the core (chunk 3b, implemented in `src/odin/worker/`); chunk 3c (process loop, CLI, reminders) pending
- Date: 2026-12-02

## Context
Orchestrator steps (context validation now; implement, QA, review, fix later) make slow network calls: LLMs and GitHub. They must not hold a row lock while doing so. (The step's session does stay idle in a transaction during the step; that holds no conflicting locks, but managed Postgres must not set an `idle_in_transaction_session_timeout` shorter than the longest step.) Webhooks must still be able to change a task mid-step, and the step must then stop and drop its result (G8, ADR-0006). Several worker processes may run at once.

## Decision

### Schema (migration `0003`)
New `Task` columns:
- `lease_owner` (string, nullable): the worker id holding the task.
- `lease_expires_at` (timestamptz, nullable).
- `attempts` (int, default 0): consecutive failed attempts of the current step.
- `not_before` (timestamptz, nullable): earliest time the task may be claimed again (backoff).
- `last_error` (string(500), nullable).

There is an index for the claim query.

**Lease columns never bump `Task.version`.** All writes to `lease_owner` and `lease_expires_at` use Core `UPDATE` statements, not ORM attribute changes. Otherwise a lease renewal would make a concurrent webhook's commit fail with `StaleDataError`. `Task.version` stays the signal for "business state changed", which is what supersession means.

### Claim
`claim_next(session, *, worker_id, states, now, lease_seconds) -> Claim | None` runs in its own short transaction:
- It selects one task that is in a state with a registered step, has no live lease (`lease_expires_at` is null or past), and is eligible to run (`not_before` is null or past).
- Order: `not_before` nulls first, then `id`.
- `FOR UPDATE SKIP LOCKED` on Postgres; SQLite ignores the lock clause.
- It sets the lease with a Core UPDATE (guarded with `WHERE lease is free`), commits, and returns `Claim(task_id, version, state, worker_id)`. The version comes from the same row read.
- Two workers must never get the same task.

### Run one step
`run_claimed(sessionmaker, claim, steps, deps, now)`:
1. **GitHub client.** Resolve it in a short separate transaction (`client_for`, then commit; ADR-0011 / memory: don't hold the `repositories` row lock during long work). Skip this if the step doesn't need GitHub.
2. **Run the step** in a fresh session. Load the task. If `version != claim.version` or the state changed, the task is superseded: release the lease and stop. Otherwise call the step function registered for that state, then commit. The step makes its own ORM changes and transitions and never commits.
3. **Heartbeat.** While the step runs, a heartbeat every `lease_seconds / 3`:
   - renews the lease (a Core UPDATE guarded by `lease_owner = worker_id`);
   - checks `is_superseded(task_id, claim.version)`. If the task is superseded, it **cancels** the step coroutine. This is cooperative interruption, and it saves LLM cost.
   - If the lease was lost (the renewal updated 0 rows), it also cancels the step.
4. **Outcomes.** The lease is always released (guarded by owner) in a final short transaction.

| Outcome | Action |
|---|---|
| Step succeeded and commit succeeded | `attempts=0`, `not_before=null`, `last_error=null`; lease released in the same transaction |
| `StaleDataError` at commit, or cancelled because superseded | Roll back the step's changes; event `worker.superseded`; attempts unchanged; release |
| Transient error (`GitHubAppAuthError.transient`, `classify_response(...).transient` for `httpx.HTTPStatusError`, `httpx.TransportError`, or any unexpected exception) | `attempts += 1`; `not_before = now + min(cap, max(retry_after or 0, base * 2**(attempts-1)))`; `last_error`; event `step.retry`. If `attempts >= max_attempts`, transition to `FAILED` with event `step.failed` |
| Permanent per-task error (non-transient GitHub error other than 401; a `ValueError` from `find_repo_installation`) | Transition to `BLOCKED` with the reason; event `step.blocked` |
| App-wide error (a `GitHubAppAuthError` with status 401, or a non-transient error with `status_code is None`) | Task state unchanged; `not_before = now + app_pause`; log `worker.app_auth_failed` at **critical** level; return a signal so the process loop pauses claiming for `app_pause` |

- `last_error` and event payloads hold the exception type plus a message truncated to 500 characters. Exceptions from our GitHub layer never contain secrets.
- A 401 `httpx.HTTPStatusError` from a normal REST call is **transient**: the client has already refreshed the token and retried once, so the problem is the installation, not the task. `max_attempts` bounds it.
- Additional outcomes: `LEASE_LOST` (a renewal or the commit-time release matched 0 rows) records `worker.lease_lost` only; `SKIPPED` means no registered step. `BLOCKED` resets `attempts` and `not_before`, so a human re-trigger (ADR-0010) starts clean. `FAILED` keeps the final count. A `WorkerConfigError` (missing resolver or validator) is app-wide.
- Every `services.tasks.transition()` resets `attempts`, `not_before` and `last_error`: a webhook-driven state change gets a fresh retry budget and is claimable at once.
- `last_error` and event payloads redact token-shaped strings (`gh*_…`, `github_pat_…`, `Bearer …`) before truncating.
- Failure bookkeeping (`attempts`, `not_before`, `last_error`, transitions) is written in a NEW session, after the step's session has rolled back.
- These columns are ORM fields, so writing them bumps `version`. That is fine: the failure-recording transaction loads the task fresh.

### Steps
A registry maps `TaskState` to an async callable `(session, task, ctx) -> None`. `ctx` carries the GitHub client (or None), settings, the clock and the injected agents. Chunk 3b registers `VALIDATING_CONTEXT → run_context_validation` with an injected `ContextValidator`. The concrete validator arrives in chunk 5. Unregistered states are never claimed.

**Rule for step authors:** a step must not flush a change to its `tasks` row and then await slow work (LLM, git, GitHub). On Postgres that holds the row lock, which blocks webhooks and the lease heartbeat, so the lease can expire. Do slow work first and change the task at the end. `run_context_validation` follows this rule.

### Settings (`ODIN_WORKER_*`)
| Setting | Default |
|---|---|
| `lease_seconds` | 300 |
| `max_attempts` | 8 |
| `backoff_base_seconds` | 30 |
| `backoff_cap_seconds` | 3600 |
| `app_pause_seconds` | 300 |
| `poll_seconds` (3c) | 2 |
| `concurrency` (3c) | 4 |

### Review hardening (chunk 3b)
- The commit-time lease release is also guarded by `version`, so a superseded step's writes never commit even if the step didn't touch its `tasks` row.
- The heartbeat cancels the step once a full lease period passes without a successful renewal, and it stops intervening once the commit has begun.
- `run_claimed` never raises for bookkeeping errors: it returns `BOOKKEEPING_FAILED` and leaves the lease to **expire** rather than releasing it. A deterministic failure then gets a natural backoff instead of a hot loop of re-claims and LLM calls.
- Only `InvalidRepoName` (a bad `full_name`) is a permanent `ValueError`; other parse errors are transient.
- A trusted reply or issue edit that bumps `context_revision` without a transition also resets `attempts` and `not_before`.
- Open for chunk 3c: lease times use the worker's clock, so hosts with skewed clocks shorten each other's leases. Consider the database `now()`.

## Alternatives considered
- **Hold `FOR UPDATE` for the whole step.** Rejected: it keeps a transaction open across LLM calls, and webhooks would block on the row.
- **A separate queue (Redis, SQS).** Rejected: an extra service, and task state already lives in Postgres (ADR-0003).
- **Lease writes through the ORM.** Rejected: they bump `version` and would make webhook commits fail.

## Consequences
- A worker that crashes holds its tasks only until its lease expires.
- Every step must be idempotent enough to run again after a crash mid-step. The chunk 4+ steps must use the deterministic branch (G4) and check for existing comments and PRs.
- App-wide auth failures pause the whole worker instead of marking every task BLOCKED.
