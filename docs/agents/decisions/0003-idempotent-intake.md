# 0003. Idempotent intake: record in webhooks, execute in a worker

- Status: Accepted (worker not yet built)
- Date: 2026-12-02

## Context
GitHub delivers webhooks at least once and expects a quick response. Agent runs take minutes. Spec §12 forbids duplicate tasks, comments, branches and PRs.

## Decision
1. **Insert-first dedup:** the handler inserts `WebhookDelivery(delivery_id)` before doing anything. A primary-key collision means a redelivery, so it returns `duplicate`.
2. **Backstop:** a partial unique index allows only one *active* task per `(repository_id, issue_number)`. That catches two different deliveries racing, such as the label being applied twice.
3. **Handlers only record facts and move state** (for example into `VALIDATING_CONTEXT`). They never call agents or GitHub write APIs.
4. **A worker** (to be built) polls tasks in actionable states, claiming rows with `SELECT … FOR UPDATE SKIP LOCKED`, and runs the matching orchestrator step. Steps are written to be safe to re-run.
5. GitHub writes are deduped by DB records (for example `Clarification`) or deterministic names.

## Alternatives considered
- Running agents in a FastAPI `BackgroundTask`: work is lost on restart and there is no retry or visibility.
- Celery or RQ: another moving part. Postgres already holds the state we would be queueing on.

## Consequences
- State is the queue: no separate job table, and the dashboard shows exactly what the worker sees.
- Edge case: a crash after a GitHub comment is posted but before the commit, so the `Clarification` row is not saved, can cause one duplicate comment on retry. Acceptable for the MVP. Fixing it would mean writing a pending record first, or looking up existing comments by marker.
