# Contributing to Odin

Thanks for helping. Odin is alpha software: open an issue to discuss anything larger than a small fix before you write it.

## Development setup

You need Python 3.12, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync                                  # install, including dev tools
uv run pytest -q                         # tests: SQLite in memory, no services needed
uv run pytest -q -m "docker or online"   # sandbox integration tests: need Docker (some need internet)
```

The default `pytest` run skips the `docker` and `online` tests (`addopts` in `pyproject.toml`). To run Odin itself, follow [Getting started](README.md#getting-started).

## Testing against real GitHub

- Use a **separate dev GitHub App** (private, its own webhook secret and key) and a **throwaway test repository** prepared with the [setup script](docs/operating.md#prepare-the-target-repository). Install the dev App only on that repository.
- Never point a dev instance at real repositories: its agents push branches and open PRs there.
- Keep the budget small, for example `ODIN_TASK_BUDGET_USD=1`.
- The one live model test is opt-in: `ODIN_TEST_ANTHROPIC_LIVE=1 uv run pytest -q tests/test_claude_context.py` (it reads `ODIN_ANTHROPIC_API_KEY`). There is no automated test against live GitHub.

## Definition of done

A change is ready when:

- `.env.example` documents every new setting (`tests/test_repo_docs.py` checks it).
- `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy src` (strict) and `uv run pytest -q` all pass. CI runs exactly these.
- If you changed the sandbox, the gateway or anything they run, `uv run pytest -q -m "docker or online"` passes too.
- New behaviour has a test.
- A schema change ships with a migration (below).
- [docs/agents/memory.md](docs/agents/memory.md) is updated if you changed what is built, found a gotcha, or resolved or raised an open question.
- A non-obvious design choice has a decision record (below).

## Migrations

1. Edit `src/odin/db/models.py`.
2. `uv run alembic revision --autogenerate -m "<what>"`, against Postgres where possible (`docker compose up -d postgres`).
3. Review the generated file by hand, especially partial indexes and enums.
4. `uv run alembic upgrade head && uv run alembic check`.

## Design record: `docs/agents/`

[docs/agents/](docs/agents/) is written primarily for AI coding agents working on Odin, and it is also the project's design record:

- [guardrails.md](docs/agents/guardrails.md): invariants every change must keep. **They are non-negotiable.** If a change seems to need breaking one, open an issue first.
- [memory.md](docs/agents/memory.md): current state, known gaps, gotchas and open questions. Its numbered **product decisions** ("decision 32") are the project's decisions in the order they were made; each names the decision record that implements it (decision 32 is [ADR-0022](docs/agents/decisions/0022-auto-register-repositories.md)). The two numberings are separate.
- [decisions/](docs/agents/decisions/): one record (ADR) per design choice, indexed in its [README](docs/agents/decisions/README.md), with a template. A new design choice that a future reader would question gets a new ADR.

## Agent guides

[CLAUDE.md](CLAUDE.md) is the entry point for coding agents. `AGENTS.md` is a symlink to `CLAUDE.md`; edit `CLAUDE.md` only (`tests/test_repo_docs.py` checks the link).

## Conventions

See [CLAUDE.md](CLAUDE.md#conventions). In short: async everywhere, pure domain logic, services that don't commit, external systems behind a `Protocol` with fakes in tests, and no operational value hardcoded (defaults live in `Settings`, documented in `.env.example`).

## Licence of contributions

Contributions are licensed under the Apache License 2.0, as section 5 of the [licence](LICENSE) describes.

## Code of conduct

This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
