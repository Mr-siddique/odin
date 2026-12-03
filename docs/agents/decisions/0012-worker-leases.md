# 0012. Worker: DB-as-queue with leases, classified failures, cooperative interruption

- Status: Accepted. Core built in chunk 3b; process loop, CLI and reminder job built in chunk 3c (`src/odin/worker/loop.py`, `cli.py`, `reminders.py`)
- Date: 2026-12-02

## Context
Orchestrator steps (context validation now; implement, QA, review, fix later) make slow network calls: LLMs and GitHub. They must not hold a row lock while doing so. (Since chunk 5 review F1 the step's session also holds no open transaction during slow work: the runner commits its read before calling the step, and the step touches the DB only after its slow calls. Only the final writes run in a transaction.) Webhooks must still be able to change a task mid-step, and the step must then stop and drop its result (G8, ADR-0006). Several worker processes may run at once.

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
2. **Run the step** in a fresh session. Load the task. If `version != claim.version` or the state changed, the task is superseded: release the lease and stop. Otherwise **commit that read** (the session uses `expire_on_commit=False` regardless of the sessionmaker, so the task and its eagerly loaded repository stay usable without lazy loads) and call the step function registered for that state; its first statement autobegins the transaction the worker then commits. The step makes its own ORM changes and transitions and never commits. Ending the read is safe: the ORM flush is version-checked and the release is guarded by owner AND version. A step raises `services.tasks.TaskSuperseded` (public, so orchestrator steps need not import the worker) to drop its result; it maps to SUPERSEDED like `StaleDataError`.
3. **Heartbeat.** While the step runs, a heartbeat every `lease_seconds / 3`:
   - renews the lease (a Core UPDATE guarded by `lease_owner = worker_id`);
   - checks `is_superseded(task_id, claim.version)`. If the task is superseded, it **cancels** the step coroutine. This is cooperative interruption, and it saves LLM cost.
   - If the lease was lost (the renewal updated 0 rows), it also cancels the step.
4. **Outcomes.** The lease is always released (guarded by owner) in a final short transaction.

| Outcome | Action |
|---|---|
| Step succeeded and commit succeeded | `attempts=0`, `not_before=null`, `last_error=null`; lease released in the same transaction |
| `StaleDataError` at commit, or cancelled because superseded | Roll back the step's changes; event `worker.superseded`; attempts unchanged; release |
| Transient error (`AgentError` with `kind="transient"`, ADR-0013; `GitHubAppAuthError.transient`, `classify_response(...).transient` for `httpx.HTTPStatusError`, `httpx.TransportError`, or any unexpected exception) | `attempts += 1`; `not_before = now + min(cap, max(retry_after or 0, base * 2**(attempts-1)))`; `last_error`; event `step.retry`. If `attempts >= max_attempts`, transition to `FAILED` with event `step.failed` |
| Permanent per-task error (non-transient GitHub error other than 401; a `ValueError` from `find_repo_installation`; an `AgentError` with `kind="permanent"`, ADR-0013) | Transition to `BLOCKED` with the reason; event `step.blocked` |
| App-wide error (a `GitHubAppAuthError` with status 401, or a non-transient error with `status_code is None`; an `AgentError` with `kind="app"`: Anthropic 401/402/403/404/spend cap, ADR-0013) | Task state unchanged; `not_before = now + app_pause`; log `worker.app_auth_failed` at **critical** level; return a signal so the process loop pauses claiming for `app_pause` |

- `last_error` and event payloads hold the exception type plus a message truncated to 500 characters. Exceptions from our GitHub layer never contain secrets.
- A 401 `httpx.HTTPStatusError` from a normal REST call is **transient**: the client has already refreshed the token and retried once, so the problem is the installation, not the task. `max_attempts` bounds it.
- Additional outcomes: `LEASE_LOST` (a renewal or the commit-time release matched 0 rows) records `worker.lease_lost` only; `SKIPPED` means no registered step. `BLOCKED` resets `attempts` and `not_before`, so a human re-trigger (ADR-0010) starts clean. `FAILED` keeps the final count. A `WorkerConfigError` (missing resolver or validator) is app-wide.
- Every `services.tasks.transition()` resets `attempts`, `not_before` and `last_error`: a webhook-driven state change gets a fresh retry budget and is claimable at once.
- `last_error` and event payloads redact token-shaped strings (`gh*_…`, `github_pat_…`, `Bearer …`) before truncating.
- Failure bookkeeping (`attempts`, `not_before`, `last_error`, transitions) is written in a NEW session, after the step's session has rolled back.
- These columns are ORM fields, so writing them bumps `version`. That is fine: the failure-recording transaction loads the task fresh.

### Steps
A registry maps `TaskState` to an async callable `(session, task, ctx) -> None`. `ctx` carries the GitHub client (or None), settings, the clock and the injected agents. Chunk 3b registers `VALIDATING_CONTEXT → run_context_validation` with an injected `ContextValidator`. The concrete validator is `ClaudeContextValidator` (chunk 5, ADR-0013); while a step runs, the runner installs a usage sink that writes `agent.usage` events in their own transactions. Unregistered states are never claimed.

**Rule for step authors:** do slow work (LLM, git, GitHub reads) first and touch the database at the end. Any statement before slow work opens a transaction that idles across it (on managed Postgres, `idle_in_transaction_session_timeout` or PgBouncer transaction pooling can kill it, and the billed call is repeated on retry). Worse, a flushed change to the `tasks` row holds the row lock, which blocks webhooks and the lease heartbeat, so the lease can expire. Before an external write that must not happen for stale context (a GitHub comment), call `services.tasks.ensure_not_superseded(session, task.id, version_at_start)`: the heartbeat only notices supersession every `lease/3`. `run_context_validation` follows both rules.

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
| `shutdown_grace_seconds` (3c) | 30 |
| `reminder_interval_seconds` (3c) | 60 |

### Review hardening (chunk 3b)
- The commit-time lease release is also guarded by `version`, so a superseded step's writes never commit even if the step didn't touch its `tasks` row.
- The heartbeat cancels the step once a full lease period passes without a successful renewal, and it stops intervening once the commit has begun.
- `run_claimed` never raises for bookkeeping errors: it returns `BOOKKEEPING_FAILED` and leaves the lease to **expire** rather than releasing it. A deterministic failure then gets a natural backoff instead of a hot loop of re-claims and LLM calls.
- Only `InvalidRepoName` (a bad `full_name`) is a permanent `ValueError`; other parse errors are transient.
- A trusted reply or issue edit that bumps `context_revision` without a transition also resets `attempts` and `not_before`.
- Clock skew: resolved in chunk 3c (below).

### Process loop and CLI (chunk 3c)
- `odin-worker` (`worker/cli.py:main`) builds per process: settings, logging (same `configure_logging` as the API), engine and sessionmaker, **one** shared `httpx.AsyncClient` (passed to `GitHubAppAuth.from_settings(..., http=)` and to `app_github_resolver`), and `WorkerDeps`. Worker id: `hostname:pid:random`.
- **Fail fast** (exit code 2): the GitHub App is not configured (no issuer or unreadable/invalid key; the message names the setting, never key material), or the clock check fails (below).
- **Only steps whose dependencies exist are registered** (`worker_steps`). No `ContextValidator` (no `ODIN_ANTHROPIC_API_KEY`; chunk 5 builds `ClaudeContextValidator` when it is set, ADR-0013) → `VALIDATING_CONTEXT` is not registered (warning `worker.step_disabled` at startup). Otherwise every such task would raise `WorkerConfigError` → APP_PAUSED and stall the whole worker, reminders included. Those tasks simply wait until a worker with a validator runs.
- `Worker.run()` (`worker/loop.py`):
  - runs up to `worker_concurrency` steps; it claims only when a slot is free (a claimed task waiting for a slot would burn its lease);
  - nothing claimable → sleeps `worker_poll_seconds`, interruptible by shutdown;
  - any exception from `claim_next`, a crashed `run_claimed` task or the reminder job is logged with the traceback (`worker.loop_error`, `worker.run_crashed`, `worker.reminders_crashed`); a loop error backs off 5 s; only shutdown stops the loop;
  - `RunResult.pause_seconds` (APP_PAUSED) or a reminder tick's `pause_seconds` → no new claims and no reminder ticks until then (`worker.paused`); in-flight steps continue;
  - the reminder job runs every `worker_reminder_interval_seconds` as its own task, outside the step slots (while every slot is busy the loop still wakes each poll interval to start it).
- **Shutdown**: SIGTERM/SIGINT → `request_shutdown()`: stop claiming, wait up to `worker_shutdown_grace_seconds` for in-flight steps (and a running reminder tick), then cancel them; `run_claimed` releases its lease (shielded) on cancellation. Then the http client is closed and the engine disposed. A **second** signal cancels the main task: in-flight steps are cancelled at once (leases still released), including when it arrives during the grace-period drain (the usual case). Cancelled work gets the grace period clamped to 0.5–5 s to unwind (`CANCEL_WAIT_*_SECONDS`); a step still running after that (one that swallows `CancelledError`) is logged as `worker.cancel_timed_out` (error), counted in `Worker.abandoned`, and abandoned; its lease expires normally. `run()` then returns, but the *process* would still hang: `asyncio.run`'s exit cancels and waits for every remaining task without a bound. So `cli.main` drives the loop with `asyncio.Runner` and, if any step was abandoned, logs `worker.exit_abandoned`, flushes logs and calls `os._exit(code)` before the runner closes (code 1 if the stop was otherwise clean, so a supervisor can see a step got stuck). By then `serve` has already closed the http client and disposed the engine under the abandoned task; that task dies with the process.
- The reminder job checks `stopping` between reminders, so a shutdown does not start new POSTs; cancellation before a POST hands that reminder back (ADR-0008).
- **Settings are validated** (pydantic bounds): `lease`, `poll`, `reminder_interval`, `backoff_base`, `backoff_cap`, `app_pause` > 0; `concurrency`, `max_attempts` ≥ 1; `shutdown_grace` ≥ 0. A zero poll would spin against the DB; a negative grace breaks `asyncio.wait`.
- Clock and sleep are injectable; tests never wait in real time for polls or pauses.

### Clock skew (decided in chunk 3c)
Leases and `not_before` keep using the **worker's** clock; we did not switch claim/renew to the database `now()`. Reasons: every lease and backoff test injects the clock, SQLite's `CURRENT_TIMESTAMP` has a different text format and second precision from what SQLAlchemy stores (comparisons would be wrong), and the risk is bounded by a cheap check instead:
- At startup the worker compares its clock with `SELECT CURRENT_TIMESTAMP`, using the midpoint of readings taken just before and after the query (after connecting, so connection setup is not counted as skew). Above **`worker_lease_seconds / 6`** (50 s by default) it refuses to start (`worker.clock_skew`, critical, exit 2); above 5 s it warns. If the check itself fails (DB blip) it logs and starts anyway.
- Why lease/6: a lease is renewed every third of its length, so by its holder's clock it always has ≥ 2/3 left. Two workers each within lease/6 of the DB are within lease/3 of each other, leaving a lease/3 margin for slow heartbeats before one could see the other's live lease as expired.
- Not covered: drift *after* startup. Hosts must run NTP; restart picks it up.

### `retry_after` cap
Already capped: `domain/backoff.retry_delay_seconds` returns `min(cap, max(retry_after, exponential))`, so a huge `Retry-After` / `x-ratelimit-reset` never schedules more than `worker_backoff_cap_seconds` (1 h). The reminder job uses the same function.

### Reminder job (chunk 3c; ADR-0008 "Delivery")
`worker/reminders.run_reminders` sends due reminders at most once each, with version-neutral Core UPDATEs (like the lease columns). Details in ADR-0008.

## Alternatives considered
- **Hold `FOR UPDATE` for the whole step.** Rejected: it keeps a transaction open across LLM calls, and webhooks would block on the row.
- **A separate queue (Redis, SQS).** Rejected: an extra service, and task state already lives in Postgres (ADR-0003).
- **Lease writes through the ORM.** Rejected: they bump `version` and would make webhook commits fail.

## Consequences
- A worker that crashes holds its tasks only until its lease expires.
- A worker that is cancelled mid-step after the grace period leaves no partial commit; its task is claimable again at once (lease released).
- Every step must be idempotent enough to run again after a crash mid-step. The chunk 4+ steps must use the deterministic branch (G4) and check for existing comments and PRs.
- App-wide auth failures pause the whole worker instead of marking every task BLOCKED.
