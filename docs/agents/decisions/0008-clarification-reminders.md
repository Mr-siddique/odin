# 0008. Clarification replies, reminders and no timeout

- Status: Accepted
- Date: 2026-12-02 (product decision by project owner)

## Context
The spec forbids posting identical clarification comments. The first version stayed silent when a reply didn't answer the questions, so the person got no response. The spec also says nothing about tasks that wait forever.

## Decision
1. **No timeout.** A task in `WAITING_FOR_CONTEXT` waits indefinitely. Only a trusted reply or an issue edit (webhook) resumes it.
2. **A reply that doesn't answer the questions** (the validator returns the same questions) gets a short "still waiting" note linking to the open questions, instead of repeating them. Different questions get a normal follow-up. Question sets are compared by `Clarification.questions_hash` (normalized).
3. **Reminders while nobody replies**, with exponential gaps: **1 day, then 2 days, then 4 days** after the previous Odin comment. That is at most **3 reminders**, configured by `ODIN_CLARIFICATION_REMINDER_DELAYS_HOURS` (default `[24, 48, 96]`). After the third, Odin waits silently.
4. Every Odin comment that asks for input (question or still-waiting note) **restarts** the series: `reminders_sent = 0` and `next_reminder_at = now + 1d`. Leaving `WAITING_FOR_CONTEXT` clears `next_reminder_at`.
5. A periodic job in the worker (`worker/reminders.run_reminders`, every `ODIN_WORKER_REMINDER_INTERVAL_SECONDS`, default 60) sends due reminders. Due tasks are found through the indexed `Task.next_reminder_at`. See "Delivery" below.

## Delivery (chunk 3c)
Several worker processes run the job. Per due task, in separate short transactions, with **no transaction open during the GitHub POST**:
1. **Claim** (`orchestrator/reminders.claim_reminder`): a compare-and-set Core UPDATE advances the series (`reminders_sent = n`, `next_reminder_at` = the next gap or NULL) `WHERE id = ? AND state = WAITING_FOR_CONTEXT AND reminders_sent = n-1 AND next_reminder_at <= now AND last_prompted_at = <value read>`, and commits. The claim carries that `last_prompted_at` as its **series identity**. Of two workers that saw the same due row, only one UPDATE matches (on Postgres the second re-evaluates the WHERE after the first commits and matches 0 rows).
2. Resolve the GitHub client (`client_for`, committed).
3. Re-check that the task is still `WAITING_FOR_CONTEXT` at reminder `n` **of the same series** (`last_prompted_at` unchanged; a reply may have arrived since the claim), render the body.
4. POST the comment. A shutdown that cancels the job before this point hands the reminder back (shielded, due at once); between reminders the job checks `stopping` and returns.
5. Record the `Clarification(kind="reminder")`, a `context.reminder_posted` event and `last_prompted_at` (the last only if the row still matches the claim).

**Series identity (ABA).** `(state, reminders_sent = n)` alone is not unique: a claim that stalls before step 3, while a reply and a new clarification start a new series and another worker posts its reminder `n`, would match again and post a duplicate. So every post-claim statement (re-check, release, stop, the `last_prompted_at` write) also requires `last_prompted_at` to equal the value the claim read. `schedule_reminders` sets it when a series starts and step 5 sets it after each reminder, so it changes whenever the series restarts or advances by a posted reminder. A collision would need two writers to store the same microsecond timestamp. No schema change.

**At most once, not at least once.** The series is advanced *before* posting, so a crash between the claim and the record step loses that one reminder instead of posting it twice. A duplicate public comment is a visible failure (G4); a missed friendly nudge is not, and the next one in the series still goes out. The remaining race: a reply that lands *during* the POST itself can still be followed by that reminder; the reply's webhook still resumes evaluation.

**Ambiguous POST failures count as sent.** A reminder is handed back only when the failure provably happened before GitHub could create the comment (`worker.reminders.sent_nothing`): an error resolving the client or re-checking, `httpx.ConnectError` / `ConnectTimeout` / `PoolTimeout` (no connection), `GitHubAppAuthError` (the token is obtained before the request is sent), or an HTTP **4xx** (GitHub rejected it, including 429/403 rate limits and a REST 401). Anything else after the request may have been sent (`ReadTimeout`, `WriteTimeout`, `RemoteProtocolError`, 5xx, a response without a usable `id`, any other exception, cancellation during the POST) may mean the comment exists: the reminder is **consumed** (`reminders_sent = n`, the next one stays scheduled as if posted, `last_prompted_at` advanced), with a `reminder.outcome_unknown` warning and a `context.reminder_outcome_unknown` event.

**Version-neutral.** Every write to the `tasks` row (claim, release, stop, `last_prompted_at`) is a Core UPDATE that pins `updated_at` and does not bump `Task.version`. An ORM write would make a concurrent webhook's commit fail with `StaleDataError` (the webhook route would 500 and lose the delivery), and a reminder is not a business change: `is_superseded` must not fire for it. A webhook that moves the task on still wins: `transition()` writes `next_reminder_at = NULL` through the ORM, and the reminder's later UPDATEs are guarded by `state = WAITING_FOR_CONTEXT` and the claim's series. `transition()` forces that write (`flag_modified`): a webhook that loaded the row while a claim had set `next_reminder_at = NULL` (the last reminder) would otherwise see "no change" and skip it, leaving a retry time written by a later `release_reminder` on a task that is no longer waiting.

**Pre-send GitHub errors** (the cases above that sent nothing), classified by `worker.outcomes.classify_failure`. Consecutive failures of the current reminder are counted in `Task.attempts` (and the error in `last_error`), version-neutral; no step runs in `WAITING_FOR_CONTEXT`, so those columns are free there, `transition()` resets them (`reset_retry_budget` force-writes them with `flag_modified`, because a webhook may have loaded the task before the reminder job's Core UPDATE) and a posted (or consumed) reminder resets them. No schema change.
| Failure | Effect |
|---|---|
| Transient (connect errors, rate limit, REST 401, transient token-exchange errors) | Reminder handed back (`reminders_sent = n-1`), due again after `retry_delay_seconds(attempts, base, cap, retry_after)`: exponential, at least `retry_after`, at most `worker_backoff_cap_seconds`. A structlog `worker.reminder_retry` line, **no** event per retry |
| Unexpected exception (before the POST) | As transient but due again only after the cap (1 h), logged with the traceback |
| `worker_max_attempts` consecutive transient failures | Series stopped (`next_reminder_at = NULL`). Event `context.reminder_stopped` with `reason: "retries_exhausted"` |
| Permanent (404, 403 non-rate-limit, 422, bad repo name) | Series stopped; the task keeps waiting for a reply. Event `context.reminder_stopped` with `reason: "permanent"` |
| App-wide (`GitHubAppAuthError` 401 or config) | Handed back without counting an attempt, due after `worker_app_pause_seconds`; the tick stops and returns `pause_seconds`, so the worker pauses claiming |
The stop event is written only if the guarded UPDATE matched (the task was still waiting at this claim). If even that bookkeeping fails, the claim stays advanced: the reminder is skipped, never doubled.

## Interpretation note
"Exponential retry 1d–2d–4d, max 3" has been read as reminders when there is **no reply**. Replies are always answered at once (point 2). If the intent was to also rate-limit responses to replies, point 2 needs revisiting.

## Consequences
- Each reminder and note carries `CLARIFICATION_MARKER`, so Odin never re-triggers itself.
- If the worker is down, overdue reminders are sent once when it comes back. They don't pile up, because only the next one is ever due.
- A worker crash or a cancelled tick at shutdown can skip one reminder (at most once).
