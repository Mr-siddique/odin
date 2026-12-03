# 0004. Agent roles as typed Protocols

- Status: Accepted
- Date: 2026-12-02

## Context
The spec treats model provider and coding-agent harness as replaceable (§15, §17.8). It also requires Developer, QA and Reviewer to stay independent (§7, §17.4), and agents to share state through structured records rather than private conversation (§11).

## Decision
- `agents/protocols.py` defines `ContextValidator`, `Developer`, `QAAgent` and `Reviewer` as `typing.Protocol`, with Pydantic models for every input and output (`ContextVerdict`, `ImplementationResult`, `QAReport`, `ReviewReport`, `FindingOut`).
- Orchestrator steps depend only on these Protocols. Concrete implementations live in `agents/<impl>.py` and are wired in at startup.
- `Developer.fix()` receives only the relevant findings (spec §8), not the full history.
- The Reviewer and QA take a `commit_sha` and must report the SHA they actually inspected.

## Alternatives considered
- Hard-wiring a single SDK: fastest to start, but it violates the non-goal and makes testing hard.
- Free-text agent output: easy to produce, but impossible to gate on reliably.

## Consequences
- Every implementation must return valid Pydantic models. Use structured output or tool calls, and validate before persisting.
- Tests use scripted fakes (see `ScriptedValidator` in the tests).
- Provider errors are translated by each implementation into `agents/errors.AgentError(kind=transient|permanent|app, retry_after)`, so the worker classifies failures without importing an SDK (ADR-0013).
- Token usage is not part of any Protocol's return type. Implementations call `agents/usage.report_usage(...)` after each billed call; the worker records it as `agent.usage` events (ADR-0013). Fakes need not report anything.
- First implementation: `agents/claude_context.ClaudeContextValidator` (ADR-0013).
- `ContextVerdict.previous_questions_still_open` (default `false`) lets a validator say Odin's earlier questions are still unanswered and nothing new must be asked, so Odin posts a short still-waiting note instead of reworded questions (ADR-0013). Fakes that omit it keep the exact-hash behaviour.
