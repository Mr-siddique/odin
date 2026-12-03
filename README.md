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
  orchestrator/  workflow steps (context validation; implement/QA/review next)
  agents/        agent role Protocols + structured I/O models
  github/        REST client, webhook signature
  api/           FastAPI routes (webhooks, dashboard API)
migrations/      Alembic
docs/agents/     guardrails, memory, decision records
```
