# Using Odin

How to start, follow and unblock Odin's work on an issue. Setup is in the [README](../README.md#getting-started); enabling repositories, the `.odin/` rules and workers are in [operating.md](operating.md); the threat model is in [SECURITY.md](../SECURITY.md).

## How it works

1. **Trigger.** An insider adds the trigger label or comments `/odin` (below).
2. **Context check.** Odin checks that the default branch has an agent guide, `.odin/Dockerfile` and `.odin/checks.toml`, then asks Claude whether the issue is clear enough to implement. If it isn't, Odin posts focused questions and waits. Unanswered questions get reminders 1, 3 and 7 days after the questions (`ODIN_CLARIFICATION_REMINDER_DELAYS_HOURS` sets the gaps), then Odin waits silently, with no timeout.
3. **Developer → QA → senior reviewer.** If QA or the reviewer requests changes, the developer gets a fix round. After the fix-round limit (default 3, `ODIN_DEFAULT_MAX_FIX_ITERATIONS`; stored per repository when it registers), Odin blocks with a comment listing the open findings.
4. **Final checks.** Odin runs the repository's checks itself, in a fresh sandbox, on the approved commit.
5. **Pull request.** Opened only if QA and the reviewer approved that same commit and it is still the branch head ([ADR-0005](agents/decisions/0005-same-sha-pr-gate.md)). Odin never merges.

The developer, QA and reviewer are Claude Code runs in a sandbox; only the developer's commits are pushed (to `odin/issue-<n>`).

Odin comments on the issue when it asks questions or sends a reminder, when it blocks for a reason you can fix (with the reason and how to continue), and when it opens the PR. A retried step never posts the same comment twice.

## Triggering and controlling a task

**Who can start work.** Only repository insiders: people whose GitHub association with the repository is in `ODIN_TRUSTED_AUTHOR_ASSOCIATIONS` (default `OWNER`, `MEMBER`, `COLLABORATOR`). Two triggers:

- **The label:** `agent` by default (`ODIN_DEFAULT_TRIGGER_LABEL`, or the repository's `trigger_label`). A label that an issue template applies for an outsider is ignored.
- **`/odin`:** a comment line that starts with `/odin`. It is case-sensitive (`/Odin` doesn't count) and ignored inside code blocks, quotes and HTML comments. While a task is active, `/odin` is just a reply.

The issue author can answer questions even when they aren't an insider, but can't start work. Everyone else's comments are ignored and never reach an agent ([ADR-0007](agents/decisions/0007-trusted-commenters.md)).

**Answering questions.** Reply in a comment. Odin re-reads the whole issue and continues, or asks again. If you answer by editing the issue instead, Odin re-checks it but then waits for a re-trigger (below).

**BLOCKED** means Odin stopped and needs a human. The reason is in the bot's last comment, or, if there is none, in the last transition of `GET /api/tasks/{id}`. Fix the cause, then re-trigger: remove and re-add the label, or comment `/odin`. The same task resumes from the context check, and the developer continues on the existing `odin/issue-<n>` branch. After a QA or review agent failure, a re-trigger goes straight back to that step if the branch, the issue and (for review) QA's approval are unchanged ([ADR-0023](agents/decisions/0023-robust-agent-reports-and-resume.md)). The fix-round count is never reset. After the round limit, raise the repository's `max_fix_iterations` (`PATCH /api/repositories/{id}`), then re-trigger.

**FAILED** means a step kept failing for transient reasons (`ODIN_WORKER_MAX_ATTEMPTS`, default 8), or a safety check failed (for example a tampered download). No comment is posted; the reason is in the task's last transition. A new trigger starts a fresh task.

**Editing the issue mid-run** stops the run in progress and re-runs the context check ([ADR-0006](agents/decisions/0006-mid-run-issue-edits.md)). Work a finished run already made is still pushed. An edit never starts the developer by itself: if the check passes, Odin comments and blocks; re-trigger to continue. If it has questions, answer them as usual; Odin still waits for a re-trigger before the developer starts.

**Closing the issue or removing the label** does not stop a running task.

**After the PR is created**, re-triggers on that issue are ignored, even if the PR is closed without merging. To have Odin try again, open a new issue.

**Budget.** Every model call of the task counts toward its budget. When it is used up, Odin comments and blocks; a developer run that hits it still pushes its work. Raise the budget (the repository's `budget_usd`, or `ODIN_TASK_BUDGET_USD` plus a worker restart if the repository has no override), then re-trigger. Money already spent on the task still counts.

## Models and budget

| Setting | Default | Used by |
|---|---|---|
| `ODIN_DEFAULT_MODEL` | `claude-haiku-5-5` | Any step whose own model is empty |
| `ODIN_CONTEXT_MODEL` | empty (= default) | Context validator (`ODIN_CONTEXT_EFFORT`, default `medium`) |
| `ODIN_DEVELOPER_MODEL` | empty (= default) | Developer |
| `ODIN_QA_MODEL` | empty (= default) | QA |
| `ODIN_REVIEWER_MODEL` | empty (= default) | Senior reviewer |
| `ODIN_TASK_BUDGET_USD` | `5` | Per task, across all agents; per repository `budget_usd` overrides it; `0` = no model calls |
| `ODIN_MODEL_PRICES` | Opus, Sonnet and Haiku 5.5 | US dollars per million tokens (JSON, see `.env.example`). Setting it replaces the whole table; every model in use needs a price or startup fails |

Haiku is the cheapest and weakest coder; raise the developer, QA or reviewer model as needed. Models apply to the whole instance. Per repository you can override only the budget (`budget_usd`), the trigger label, checks and fix-round limit ([operating.md](operating.md#enabling-a-repository)).

## Watching tasks

The API needs `ODIN_API_TOKEN` (empty = every `/api` request is refused). Endpoints:

| Endpoint | What it returns |
|---|---|
| `GET /api/tasks?state=&repository_id=&limit=` | Recent tasks (default 100, at most 500), newest first |
| `GET /api/tasks/{id}` | One task: transitions, events, clarifications, approvals, findings, validated requirements |
| `GET /api/repositories` | Registered repositories and their settings |
| `GET /api/repositories/{id}/overview` | Task counts by state |
| `POST /api/repositories`, `PATCH /api/repositories/{id}` | Register or change a repository ([operating.md](operating.md#enabling-a-repository)) |
| `GET /healthz` | Liveness, no token |

```bash
curl -s -H "Authorization: Bearer $ODIN_API_TOKEN" localhost:8000/api/tasks/42
```

A task's **events** are its audit log: every trigger, ignored comment, agent run, finding, cost, resume and PR action is recorded with its data. Read them when a comment doesn't explain enough (for example the build log's end, or why a re-trigger was ignored).

## Troubleshooting

**Odin ignored my label or comment**

- **The webhook didn't arrive** (the tunnel died, or a cloudflared quick-tunnel URL changed). Check the App's settings → Advanced → Recent Deliveries; fix the URL and press Redeliver.
- **`/odin` wasn't at the start of a line**, or was in a quote or code block.
- **You aren't an insider** (see `ODIN_TRUSTED_AUTHOR_ASSOCIATIONS`).
- **The label name differs** from the repository's trigger label. An unregistered repository registers itself only on the default label or `/odin`, and only if `ODIN_AUTO_REGISTER_REPOS` is on and its owner is in `ODIN_AUTO_REGISTER_OWNERS` (when set).
- **The issue is closed.**
- **The App isn't installed on the repository**, or the repository is switched off (`enabled: false`).
- **A PR already exists** for the issue (see above).

**A webhook delivery shows 500:** Postgres is down, or the schema is behind the code (`uv run alembic upgrade head`, then restart the API). The API's log says which.

**A webhook delivery shows 401:** the signature check failed: `ODIN_GITHUB_WEBHOOK_SECRET` is empty or doesn't match the App's webhook secret.

**The task is BLOCKED:** read the bot's last comment, or the last transition in `GET /api/tasks/{id}` if there is none (for example a GitHub permission error). Common causes: missing or invalid target-repo files (run the [setup script](operating.md#prepare-the-target-repository)); the sandbox image failed to build (fix `.odin/Dockerfile`); the budget is used up; the fix-round limit was reached; an agent failed or ran out of time or turns. Fix the cause, then re-trigger.

**Tasks don't move.** Check the worker's log:

- It exits at startup with `worker.github_app_not_configured`: the App ID or key path in `.env` is missing or wrong (start it from the checkout's root).
- `worker.app_auth_failed`: GitHub rejected the App, or the Anthropic key is invalid or out of credit. The worker pauses all work for 5 minutes (`ODIN_WORKER_APP_PAUSE_SECONDS`) and tries again until it's fixed. Nothing is posted on the issue.
- Docker isn't running: sandbox steps retry for about an hour, then the task is FAILED. Trigger again once Docker is up.
- `worker.step_disabled`: without `ODIN_ANTHROPIC_API_KEY` the worker skips the context and agent steps, so those tasks wait.
