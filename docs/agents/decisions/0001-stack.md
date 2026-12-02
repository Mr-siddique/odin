# 0001. Stack

- Status: Accepted
- Date: 2026-12-02

## Context
Odin is an I/O-heavy orchestrator: webhooks, GitHub API calls, long-running agent calls and DB writes. It needs durable state for auditing (spec §11) and must not be tied to one model provider (spec §15).

## Decision
- **Python 3.12** and **FastAPI**, as the user chose. The agent and LLM ecosystem is strongest in Python.
- **SQLAlchemy 2.0 async + asyncpg + Postgres.** Postgres provides partial unique indexes (dedup), JSON columns (structured agent output) and `SKIP LOCKED` (a future job queue).
- **Alembic** for migrations. **uv** for dependencies and the lockfile.
- **SQLite (aiosqlite)** in tests only, so the suite runs with no services.
- **structlog** JSON logs. **ruff** and **mypy --strict** as quality gates.

## Alternatives considered
- Django: heavier, and its ORM is weaker for async. FastAPI's typed models fit the structured agent I/O better.
- Celery or Redis queue: adds infrastructure. Postgres alone can serve as the queue at MVP scale (ADR-0003).
- Testing against Postgres in Docker: more faithful, but slower and needs Docker. Revisit with testcontainers if dialect bugs appear.

## Consequences
- Dialect differences between SQLite and Postgres (partial indexes, JSON behaviour) must be kept in sync by hand. See memory.md.
