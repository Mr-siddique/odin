# Odin

Odin is an autonomous GitHub issue-to-PR engineering system. Label an issue `agent`. Odin checks the issue has enough context, and asks focused questions on the issue if it doesn't. Once the context is sufficient, it implements the change, runs QA and an independent review, and opens a PR. The PR is opened only when QA and the reviewer have approved the same commit.

- Product spec: [project.md](project.md)
- Contributor and agent guide: [CLAUDE.md](CLAUDE.md)
- Guardrails: [docs/agents/guardrails.md](docs/agents/guardrails.md)
- Status and open questions: [docs/agents/memory.md](docs/agents/memory.md)
- Design decisions: [docs/agents/decisions/](docs/agents/decisions/)

## Quickstart

```bash
uv sync
cp .env.example .env            # fill in tokens and secrets
docker compose up -d postgres
uv run alembic upgrade head
uv run odin                     # http://127.0.0.1:8000/docs (ODIN_API_HOST / ODIN_API_PORT)
```

Register a repository:

```bash
curl -X POST localhost:8000/api/repositories \
  -H "Authorization: Bearer $ODIN_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"full_name": "owner/repo", "trigger_label": "agent"}'
```

Then point a GitHub webhook at `POST /webhooks/github`. Use content type `application/json`, the same secret as `ODIN_GITHUB_WEBHOOK_SECRET`, and subscribe to the **Issues** and **Issue comments** events.

The GitHub App needs these repository permissions: **Issues: write** (comments), **Contents: write** (pushing `odin/issue-<n>`), **Pull requests: write** (opening the PR) and **Metadata: read**. Odin opens the PR ready for review once QA and the reviewer approve the same commit and its own final run of the checks passes. It never merges.

### Before you enable Odin on a repository: keep CI secrets away from `odin/**`

Odin's developer agent pushes its work to the branch `odin/issue-<n>` **in the same repository** (decision 21). The agent writes code that your CI may run (test scripts, build files, package manifests), and an issue could be written to steer it (prompt injection). Odin limits this: only repository insiders can trigger it, hidden HTML comments in issues are never shown to the agent, and pushes that change `.github/workflows/` are refused and stop the task. The remaining risk is yours to manage:

- **Do not expose secrets to workflows running on `odin/**` branches.** Put secrets behind [environment protection rules](https://docs.github.com/actions/deployment/targeting-different-environments/using-environments-for-deployment) that exclude `odin/**`, or add `branches-ignore: ['odin/**']` to the `push` trigger of every workflow that uses secrets.
- Do not grant Odin's GitHub App the **Workflows** permission unless you want it to be able to change workflow files.

Pushing to a fork instead is future scope (ADR-0017).

### Running workers

- **Claude Code runs only when someone adds the trigger label** (decisions 22 and 23). Odin never re-runs it by itself: a failed or interrupted run, and an issue edit, end in a comment and `BLOCKED`; re-adding the label resumes from the branch `odin/issue-<n>`.
- **Pushes are retried in place.** A finished run's branch is pushed right away by the worker that ran it, retried there for network or GitHub trouble (`ODIN_DEVELOPER_PUSH_ATTEMPTS`, `ODIN_DEVELOPER_PUSH_RETRY_SECONDS`); no shared volume is needed between workers. If the push still fails, the task is blocked with a comment.
- **Drain workers between runs.** Stopping a worker mid-run ends that run for good (the task is blocked with an "interrupted" comment). A push in progress is finished before the worker stops.

## Development

```bash
uv run pytest -q
uv run pytest -q -m "docker or online"   # sandbox integration tests: need Docker (and internet)
uv run ruff check . && uv run ruff format . && uv run mypy src
```

## Layout

```
src/odin/
  domain/        pure logic: state machine, PR gate
  db/            SQLAlchemy models, session
  services/      task transitions + audit, webhook intake
  orchestrator/  workflow steps (context validation, developer, QA, review, PR)
  agents/        agent role Protocols + structured I/O models
  github/        REST client, webhook signature
  api/           FastAPI routes (webhooks, dashboard API)
migrations/      Alembic
docs/agents/     guardrails, memory, decision records
```
