# Odin — agent entry point

Odin turns labelled GitHub issues into reviewed pull requests:
**Issue → Context validation → Implement → QA → Independent review → Fix loop → PR**.
The product spec is [project.md](project.md). This file is the router; read only what your task needs.

## Before you start (every session)

1. Read [docs/agents/memory.md](docs/agents/memory.md) for the current state, known gaps and open questions.
2. Read [docs/agents/guardrails.md](docs/agents/guardrails.md). These invariants are non-negotiable.
3. Use the routing table below to find the files and decisions relevant to your task.

## What a target repository must have

Odin works on a repository only when its **default branch** has these files. It reads them from the default branch only, never from Odin's working branch, so the developer agent can't change its own environment or weaken its checks. If one is missing or invalid, Odin comments on the issue and blocks the task.

| File | Purpose | Rule |
|---|---|---|
| Agent guide: `CLAUDE.md` (or `AGENTS.md`, `AGENT.md`, `.claude/CLAUDE.md`) | Layout, conventions and checks, for Odin's agents | A regular file (a symlink does not count) of at least 200 bytes (`ODIN_AGENT_DOCS_FILES`, `ODIN_AGENT_DOCS_MIN_BYTES`). [ADR-0015](docs/agents/decisions/0015-agent-readiness-gate.md) |
| `.odin/Dockerfile` | The sandbox image. Built with only `.odin/` as context, and cached until those files change | Linux (glibc or musl); needs `sh`, coreutils and `git`; must run as an arbitrary non-root user (uid 1000, `HOME=/home/odin`, repo at `/workspace`); regular files only, at most 1000 files / 50 MiB. [ADR-0021](docs/agents/decisions/0021-repo-declared-sandbox.md) |
| `.odin/checks.toml` | The commands Odin runs on every commit: optional `install = "..."`, then a `[checks]` table of `name = "command"` (1 to 20) | Only checks that run without starting the app. Unknown keys refused. Per-repo checks set by an operator override this file. [ADR-0021](docs/agents/decisions/0021-repo-declared-sandbox.md) |

Users generate all three with `sh prompts/setup-target-repo.sh`, run inside the target repository. It starts Claude Code with [prompts/setup-target-repo.md](prompts/setup-target-repo.md), which loops until [prompts/verify-target-repo.sh](prompts/verify-target-repo.sh) passes. The verifier re-implements these rules in shell and Python, then builds the image and runs the checks as the sandbox does. **If you change these rules, or the sandbox's uid, HOME or workdir, update the prompt and the verifier in the same change.**

## Routing table

| If you are working on… | Read first | Code lives in | Tests |
|---|---|---|---|
| Task states / lifecycle | guardrails G1, [ADR-0002](docs/agents/decisions/0002-state-machine.md) | `src/odin/domain/states.py`, `src/odin/services/tasks.py` | `tests/test_domain.py` |
| PR creation, approvals, SHAs | guardrails G2, [ADR-0005](docs/agents/decisions/0005-same-sha-pr-gate.md) | `src/odin/domain/gates.py` | `tests/test_domain.py` |
| Webhooks, intake, dedup | guardrails G3/G4, [ADR-0003](docs/agents/decisions/0003-idempotent-intake.md) | `src/odin/api/webhooks.py`, `src/odin/services/intake.py` | `tests/test_intake_and_context.py` |
| Repository auto-registration (first label or `/odin`), repo lookup (GitHub id, renames, case), repo/branch/label/owner checks | [ADR-0022](docs/agents/decisions/0022-auto-register-repositories.md), [ADR-0010](docs/agents/decisions/0010-github-app-and-triggers.md) | `services/intake.lookup_repo` / `_register_repository` / both trigger handlers, migration `0008`, `src/odin/domain/repos.py`, `api/tasks.py` (repository API) | `tests/test_auto_register.py` |
| Context validation / clarifications | spec §4, guardrails G5, [ADR-0007](docs/agents/decisions/0007-trusted-commenters.md) | `src/odin/orchestrator/context.py`, `src/odin/domain/trust.py` | `tests/test_intake_and_context.py` |
| Agent-readiness gate (agent guide required) | [ADR-0015](docs/agents/decisions/0015-agent-readiness-gate.md) | `src/odin/domain/agent_docs.py`, `src/odin/orchestrator/context.py`, `github/client.find_agent_docs` | `tests/test_agent_readiness.py`, `tests/test_qa_readiness.py` |
| Repository-declared sandbox (`.odin/Dockerfile`, `.odin/checks.toml`), env image build/cache, checks precedence, target-repo setup | [ADR-0021](docs/agents/decisions/0021-repo-declared-sandbox.md), guardrails G5/G6 | `src/odin/domain/repo_env.py`, `src/odin/sandbox/environment.py`, `src/odin/orchestrator/environment.py`, `domain/qa.resolve_checks`, `github/client.read_file`, `prompts/setup-target-repo.md`, `prompts/setup-target-repo.sh`, `prompts/verify-target-repo.sh` | `tests/test_repo_env.py`, `tests/test_sandbox.py`, `tests/test_sandbox_docker.py` (`-m "docker or online"`) |
| Reminders / waiting for context | [ADR-0008](docs/agents/decisions/0008-clarification-reminders.md) | `src/odin/orchestrator/reminders.py` | `tests/test_reminders.py` |
| Issue edited mid-run, worker interruption | guardrails G8, [ADR-0006](docs/agents/decisions/0006-mid-run-issue-edits.md) | `src/odin/services/intake.py`, `services/tasks.is_superseded` | `tests/test_intake_and_context.py` |
| Agent roles (dev / QA / reviewer) | [ADR-0004](docs/agents/decisions/0004-agent-protocols.md) | `src/odin/agents/protocols.py` | — |
| Claude context validator, agent usage, Anthropic errors | [ADR-0013](docs/agents/decisions/0013-claude-context-validator.md) | `src/odin/agents/claude_context.py`, `src/odin/agents/usage.py` | `tests/test_claude_context.py`, `tests/test_qa_5.py` |
| LLM gateway, task budget, model prices | guardrails G6, [ADR-0016](docs/agents/decisions/0016-llm-gateway-and-budget.md) | `src/odin/gateway/`, `src/odin/sandbox/gateway.py`, `src/odin/domain/pricing.py`, `src/odin/domain/budget.py`, `src/odin/services/budget.py` | `tests/test_gateway.py`, `tests/test_gateway_hardening.py`, `tests/test_qa_6a.py`, `tests/test_budget.py`, `tests/test_gateway_docker.py` |
| Developer step (Claude Code in the sandbox, branch push) | guardrails G4/G6/G8, [ADR-0017](docs/agents/decisions/0017-developer-step.md) | `src/odin/orchestrator/develop.py`, `src/odin/agents/claude_code.py`, `src/odin/domain/developer.py`, `src/odin/sandbox/claude_code.py`, `src/odin/sandbox/push.py`, `worker/steps.implement_step` | `tests/test_developer.py`, `tests/test_developer_infra.py`, `tests/test_developer_docker.py` (`-m "docker or online"`) |
| QA agent, developer <-> QA loop, findings, checks config | [ADR-0018](docs/agents/decisions/0018-developer-qa-loop.md), guardrails G2/G5/G6 | `src/odin/orchestrator/qa.py`, `src/odin/domain/qa.py`, `src/odin/agents/claude_qa.py`, `src/odin/services/findings.py`, fix rounds in `src/odin/orchestrator/develop.py`, `worker/steps.qa_step` | `tests/test_qa_loop.py` |
| Senior reviewer, full loop, approval before the PR | guardrails G2, [ADR-0019](docs/agents/decisions/0019-senior-reviewer.md) | `src/odin/orchestrator/review.py`, `src/odin/orchestrator/agent_run.py` (shell shared with QA), `src/odin/agents/claude_review.py`, `domain/qa.ReviewReport`, `services/findings.pr_gate`/`record_round`, `worker/steps.review_step` | `tests/test_review.py`, `tests/test_qa_8.py`, `tests/test_qa_loop_docker.py` (`-m "docker or online"`) |
| Robust agent reports (tolerant parsing, report repair), resume at the failed QA/review step | [ADR-0023](docs/agents/decisions/0023-robust-agent-reports-and-resume.md), guardrails G2/G3 | `domain/qa.tolerate`, `orchestrator/agent_run.repair_report`, `src/odin/domain/resume.py`, `src/odin/services/resume.py`, `orchestrator/context._resume_target` | `tests/test_robust_reports.py` |
| PR step (final checks, live-head gate, idempotent PR), look-before-posting for comments | guardrails G2/G4, [ADR-0020](docs/agents/decisions/0020-pr-creation-and-look-before-posting.md), [ADR-0005](docs/agents/decisions/0005-same-sha-pr-gate.md) | `src/odin/orchestrator/pr.py`, `src/odin/orchestrator/pr_body.py`, `src/odin/domain/pr.py`, `src/odin/github/writes.py`, `orchestrator/comments.post_task_comment` | `tests/test_pr.py`, `tests/test_comment_dedup.py` |
| Worker process, leases, reminders job | [ADR-0012](docs/agents/decisions/0012-worker-leases.md), [ADR-0008](docs/agents/decisions/0008-clarification-reminders.md) | `src/odin/worker/` | `tests/test_worker_*.py`, `tests/test_qa_3c.py` |
| Sandbox (isolated workspace, clone, env image) | guardrails G5/G6, [ADR-0014](docs/agents/decisions/0014-docker-sandbox.md) | `src/odin/sandbox/` | `tests/test_sandbox.py`, `tests/test_sandbox_docker.py`, `tests/test_qa_4.py` (Docker tests: `-m "docker or online"`) |
| GitHub API calls | guardrails G4 | `src/odin/github/` | fakes in `tests/conftest.py` |
| DB schema | "Schema changes" below | `src/odin/db/models.py`, `migrations/` | — |
| Dashboard API (UI deferred, see memory.md) | spec §14 | `src/odin/api/tasks.py` | `tests/test_intake_and_context.py` |
| Config / secrets | guardrails G6 | `src/odin/config.py`, `.env.example` | — |

## Commands

```bash
uv sync                                    # install
uv run pytest -q                           # tests (SQLite in-memory, no services needed)
uv run pytest -q -m "docker or online"     # sandbox integration tests (Docker; some need internet)
uv run ruff check . && uv run ruff format . && uv run mypy src   # lint, format, types (strict)
docker compose up -d postgres              # local Postgres
uv run alembic upgrade head                # apply migrations
uv run odin                                # API on :8000 (docs at /docs)
```

## Definition of done

- `ruff check`, `ruff format --check`, `mypy src` and `pytest` are all green.
- New behaviour has a test. Spec acceptance scenarios (§16) get a named test.
- Schema changes ship with a migration that passes `alembic check`.
- [memory.md](docs/agents/memory.md) is updated if you changed what is built, found a gotcha, or resolved or raised an open question.
- A non-obvious design choice gets a decision record in [docs/agents/decisions/](docs/agents/decisions/).

## Conventions

- Python 3.12, async everywhere, SQLAlchemy 2.0 typed models, Pydantic v2 for agent I/O.
- Domain logic (`odin/domain`) is pure: no I/O, no DB, no imports from `api`/`services`.
- Services and orchestrator steps take an `AsyncSession` and **do not commit**; the caller (route handler or worker) owns the transaction.
- External systems sit behind a `Protocol` (`GitHubGateway`, agent roles). Tests use fakes, never the network.
- Every task state change goes through `services.tasks.transition`. Every agent action leaves a `TaskEvent`.
- Odin will be open-sourced: no operational value is hardcoded in logic. Defaults live in `Settings` (`ODIN_*` env vars, documented in `.env.example`), with per-repo overrides where sensible; pure functions take config as input.

## Schema changes

1. Edit `src/odin/db/models.py`.
2. `uv run alembic revision --autogenerate -m "<what>"` (against Postgres where possible).
3. Review the generated file by hand, especially partial indexes and enums.
4. `uv run alembic upgrade head && uv run alembic check`.
