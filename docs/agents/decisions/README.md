# Decision records

These files explain *why* Odin is built the way it is. Read the relevant record before changing the area it covers. Write a new one when you make a choice a future reader would question.

| # | Decision | Status |
|---|---|---|
| [0001](0001-stack.md) | Python 3.12 + FastAPI + async SQLAlchemy + Postgres, managed with uv | Accepted |
| [0002](0002-state-machine.md) | Explicit state machine with audited transitions and optimistic locking | Accepted |
| [0003](0003-idempotent-intake.md) | Insert-first webhook dedup; handlers record, a worker executes | Accepted (worker pending) |
| [0004](0004-agent-protocols.md) | Agent roles as typed Protocols, independent of harness and provider | Accepted |
| [0005](0005-same-sha-pr-gate.md) | PR gate is a pure function over approvals bound to commit SHAs | Accepted |
| [0006](0006-mid-run-issue-edits.md) | Issue edits interrupt the run; work resumes on the same branch | Accepted |
| [0007](0007-trusted-commenters.md) | Only the issue author and repository insiders can supply context | Accepted |
| [0008](0008-clarification-reminders.md) | Still-waiting notes, 1d/2d/4d reminders (max 3), no timeout | Accepted |
| [0009](0009-started-tasks-run-to-completion.md) | Closing the issue or removing the label does not stop a started task | Accepted |
| [0010](0010-github-app-and-triggers.md) | GitHub App identity (a private App owned by the operator); triggered by the label or `/odin` | Accepted |
| [0011](0011-github-error-classification.md) | GitHub errors classified (transient / retry_after); installation id is a cache | Accepted |
| [0012](0012-worker-leases.md) | Worker: DB-as-queue with leases, classified failures, cooperative interruption | Accepted |
| [0013](0013-claude-context-validator.md) | Claude context validator: one structured call, hardened questions, classified errors, usage events | Accepted |
| [0014](0014-docker-sandbox.md) | Docker sandbox: one hardened container per task run, cloned on the host, no secrets inside | Accepted (stack detection superseded by 0021) |
| [0015](0015-agent-readiness-gate.md) | Agent-readiness gate: no non-empty agent guide (`CLAUDE.md`/`AGENTS.md`), no task; zero tokens | Accepted |
| [0016](0016-llm-gateway-and-budget.md) | Per-run LLM gateway holds the Anthropic key outside the sandbox; task budget metered in dollars | Accepted |
| [0017](0017-developer-step.md) | Developer step: Claude Code in the sandbox, Odin pushes the branch | Accepted |
| [0018](0018-developer-qa-loop.md) | Developer -> QA loop with structured findings | Accepted |
| [0019](0019-senior-reviewer.md) | Senior reviewer and the full developer -> QA -> reviewer loop | Accepted |
| [0020](0020-pr-creation-and-look-before-posting.md) | PR step (final checks, gate on the live head, idempotent PR) and look-before-posting for every comment | Accepted |
| [0021](0021-repo-declared-sandbox.md) | The repository declares its sandbox: `.odin/Dockerfile` (built from the default branch, cached by content hash) and `.odin/checks.toml`; no stack detection | Accepted |
| [0022](0022-auto-register-repositories.md) | Repositories register themselves on their first trigger (label or insider `/odin`); the App installation is the allowlist; rows follow renames by GitHub repository id | Accepted |
| [0023](0023-robust-agent-reports-and-resume.md) | Agent reports parsed tolerantly, repaired in the same sandbox before failing; a re-trigger resumes the failed QA/review step on the same commit | Accepted |

## Template

Copy this to `NNNN-short-slug.md`:

```markdown
# NNNN. Title

- Status: Proposed | Accepted | Superseded by NNNN
- Date: YYYY-MM-DD

## Context
What problem or force made a decision necessary? Link the spec section.

## Decision
What we chose, stated plainly.

## Alternatives considered
Each option, and why it lost.

## Consequences
What becomes easier, what becomes harder, and what to watch for.
```
