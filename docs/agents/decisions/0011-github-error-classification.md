# 0011. GitHub errors are classified; the installation id is a cache

- Status: Accepted
- Date: 2026-12-02

## Context
The worker must decide, for every failed GitHub call, whether to retry later or stop. GitHub signals rate limits in several ways (429, 403 with `x-ratelimit-remaining: 0`, 403 secondary limits identified only by the message). The installation id learned from webhooks can be missing (repo registered before any webhook) or stale (App reinstalled).

## Decision
- `github/errors.classify_response(response, now=...)` is the single pure classifier, returning `status_code`, `transient` and `retry_after`. `GitHubAppAuthError` carries the same three fields; the worker applies the classifier to `httpx.HTTPStatusError.response` from normal REST calls.
  - Transient: network errors, 5xx, 429, and a 403 that is a rate limit (`x-ratelimit-remaining: 0`, a `retry-after` header, or a JSON `message` containing "rate limit"). Everything else is permanent.
  - Only 403 and 429 count as rate limits.
  - `retry_after` is set only on transient errors: `Retry-After` first; else, for a rate limit, `x-ratelimit-reset - now`; else, for a rate limit, 60 s (GitHub: "wait at least one minute"). Floored at 0. The worker caps it.
- Concurrent callers waiting on a token exchange share its failure (a generation counter per installation). No negative caching; backoff belongs to the worker.
- `Repository.installation_id` is a cache. `services/github_access.client_for` looks it up via `GET /repos/{o}/{r}/installation` when missing, and re-resolves it once when the token exchange returns 404. A failed re-lookup leaves the stored id unchanged.

## Alternatives considered
- Treating every 403 as transient: would retry real permission errors forever.
- Using `x-ratelimit-reset` on every response: GitHub sends it everywhere, so a 404 would suggest waiting up to an hour.
- Learning the installation id only from webhooks: no recovery from a reinstall.

## Consequences
- App-wide failures (a 401 from the exchange or lookup, or config errors) must be handled by the worker as an alert, not as per-task BLOCKED (see memory.md).
- `GitHubClient` still raises `httpx.HTTPStatusError`; callers classify it.
- Chunk 9 (ADR-0020): `github.writes.sent_nothing` decides whether a failed write provably did not happen (connect errors, auth errors, 4xx). Anything else is ambiguous, and Odin looks before posting again: comments carry a marker and the issue's comments are listed; PR creation looks for the open PR. It moved from `worker.reminders`, which re-exports it.
