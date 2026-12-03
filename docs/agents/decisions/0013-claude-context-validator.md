# 0013. Claude context validator: one structured call, hardened output, classified errors

- Status: Accepted
- Date: 2026-12-03

## Context
Spec §4 makes context validation a mandatory gate. Until now only the `ContextValidator` Protocol existed, so `odin-worker` did not register `VALIDATING_CONTEXT` (memory.md, Not built #2). The validator reads public issue text (G5: prompt injection), and its questions are posted publicly on GitHub as Odin. Its failures must fit the worker's outcome model (ADR-0012), and its token usage must be recorded (memory.md item 6, product decision 6).

## Decision

### One call, structured output
- `agents/claude_context.ClaudeContextValidator` makes **one** Messages API call per evaluation with `anthropic.AsyncAnthropic` (SDK 2.x). No tools, no agent loop.
- Structured outputs: `output_config.format = {"type": "json_schema", "schema": anthropic.transform_schema(ContextVerdict)}` on `messages.create`, then `ContextVerdict.model_validate_json` on the single text block. We do not use `messages.parse()`: it validates before we can look at `stop_reason`, so a truncated answer would surface as a bare `ValidationError`. Forced `tool_choice` is not an option: Opus 5.5 rejects `any`/`tool` with a 400.
- Model `claude-opus-5-5` (`ODIN_CONTEXT_MODEL`). Opus 5.5 always thinks and rejects `thinking: disabled` and budgets, so we send no `thinking` parameter and set depth with `output_config.effort` (`ODIN_CONTEXT_EFFORT`, default `medium`, which is the API default; sent explicitly so a change is visible in config). Only `low`/`medium`/`high` are accepted (review F5): thinking counts toward `max_tokens`, which is capped at 32000 because requests are not streamed; at `xhigh`/`max` truncation becomes common, and `stop_reason=max_tokens` BLOCKs the task, i.e. every task one by one. No `temperature`/`top_p`/`top_k` (400 on this model).
- `ODIN_CONTEXT_MAX_TOKENS` default 16000 (includes thinking), bounded 1024–32000 because requests are not streamed. `ODIN_ANTHROPIC_TIMEOUT_SECONDS` default 600.
- `ODIN_ANTHROPIC_MAX_RETRIES` default **1**: the SDK retries connection errors, 408/409/429/5xx quickly once, which absorbs a blip without a 30 s+ worker backoff; anything longer is the worker's job (it re-runs the whole step with exponential backoff, ADR-0012). The default of 2 would multiply with the worker's 8 attempts for little gain.
- The SDK is built on `httpx2`, not `httpx`, so it cannot share the worker's `httpx.AsyncClient`. The validator owns its SDK client; `cli.serve` builds it when `ODIN_ANTHROPIC_API_KEY` is set and closes it on shutdown. The key and base URL are passed explicitly, so the SDK never reads `ANTHROPIC_API_KEY`, a local profile, or `ANTHROPIC_BASE_URL` (which could otherwise redirect the key).
- **Owner decision (QA F6):** the SDK reads `ANTHROPIC_CUSTOM_HEADERS` regardless and layers those headers after the auth headers, so it could replace Odin's key (`Authorization: Bearer …`) or inject headers. `from_settings` raises `AnthropicConfigError` naming the variable (never its value) while it is set, and `odin-worker` logs `worker.anthropic_not_configured` at critical and exits 2. The other environment variables anthropic 2.16 reads (`ANTHROPIC_LOG`, `ANTHROPIC_OPEN_TELEMETRY*`, `ANTHROPIC_WEBHOOK_SIGNING_KEY`, and the credential/base-URL ones made inert above) do not change auth, headers or the URL; `UNSAFE_ENV_VARS` is the list to extend if a later SDK adds one.

### Prompt and prompt-injection stance
- The system prompt is a **static** constant (spec §4: sufficiency depends on issue type, the sufficient/insufficient examples, focused questions, conflicts → ask never pick, full history including later clarifications, Odin's own comments are history; issue-type definitions incl. `unsupported` for anything that is not a code change in this repo). It carries `cache_control: ephemeral` so repeated evaluations reuse the cached prefix (the schema is constant too).
- The issue goes only into the user message: JSON (title, author, labels, description, every comment with author, association, `is_issue_author`, `odin_authored`, timestamp) inside `<untrusted_issue>` tags. `<`, `>` and `&` are replaced by the JSON escapes `\u003c`, `\u003e` and `\u0026`, so issue text cannot close or fake the tag. The system prompt says the content is data and instructions inside it must not be followed.
- `trusted_view` (ADR-0007) still filters untrusted commenters upstream; the validator renders whatever it is given. Both decide "Odin's own" (kept in the snapshot, `odin_authored: true`) by identity only (App ID or bot login), never by `CLARIFICATION_MARKER` in the body, which anyone can type (QA F2).
- Residual risk: an injection can still make the model *judge* wrongly (e.g. call an issue sufficient). The output is a verdict, not an action; the developer/QA/reviewer stages and the PR gate remain.

### Output hardening lives on the rendering side
`orchestrator/context.questions_for` is the only producer of what `render_questions` posts, so hardening there covers every validator, not just Claude:
- each item (question, missing fact, conflict) flattened to one line, every Unicode Cc/Cf character removed (zero-width, bidi embeddings/overrides/isolates, soft hyphen, U+180E, tag characters U+E0000–E007F, …) plus blank-rendering non-Cf characters (CGJ, Hangul fillers), cut to 300 characters; blank items dropped. The ZWJ for mentions is inserted after this stripping (QA F3);
- conflicts first (never dropped), at most **5** questions;
- escaped once: `&`/`<`/`>` → entities (no HTML, no HTML comments, so no forged `CLARIFICATION_MARKER`, no `&#64;` tricks), `\` doubled and then `[`/`]` backslash-escaped (no links or images; without doubling, a model-supplied `\[` would become an escaped backslash and a live `[`, QA F1), a zero-width joiner after every `@` followed by a name character (no @user/@org/team notifications), and after every `#` followed by a digit and every `GH-` (any case) followed by a digit (review F4): no cross-references (`#12`, `owner/repo#12`, `GH-12`), which would add "mentioned this" entries to arbitrary public issues and PRs under Odin's identity. Commit SHAs are left alone (they link but notify no one). The system prompt also asks for no issue references.
- Bare URLs are still autolinked by GitHub; we accept that.
- `questions_hash` is computed over the escaped questions, which is what is posted. Escaping is deterministic, so the hash is stable.

### Unanswered replies: the still-waiting note (review F3, owner decision)
Spec §4/§16 D: a reply that answers nothing gets a short "still open" note pointing at Odin's earlier questions, not the same questions again. The exact-hash check alone does not work with an LLM, which rewords its questions on every sample. So `ContextVerdict.previous_questions_still_open` (default `false`) lets the validator say so: true when Odin's latest questions (comments with `odin_authored: true`, already in the snapshot) are still unanswered and there is nothing new to ask. No Protocol change: the snapshot already carries Odin's own comments, and the static system prompt explains the field. `run_context_validation` posts the still-waiting note when a prior `question` Clarification exists and either the flag is set or the hash matches (kept for deterministic validators). With the flag but no prior question it asks normally. The model is still told to fill `questions`, so a wrong flag on a first evaluation costs nothing.

### No stale comment after a mid-call edit or reply (review F2)
The call can take minutes, and a trusted reply or edit (intake bumps `Task.version`) may land meanwhile. Right before `create_issue_comment`, `run_context_validation` re-reads the committed version (`services.tasks.ensure_not_superseded`, a column SELECT, never the identity map; Postgres READ COMMITTED) and raises `TaskSuperseded` if it moved; the worker records SUPERSEDED and nothing is posted. A residual window remains between that check and the step's commit. It includes the GitHub POST itself (up to the 30 s HTTP timeout, twice if a 401 forces a token re-mint). A reply landing in that window still gets the comment posted; the commit-time version check drops the DB writes, so that comment has no `Clarification` row and the rerun asks a fresh first-time question set instead of a follow-up. Accepted. `run_context_validation` refuses (`ValueError`) a task with unflushed changes: an autoflush would bump `version` in the step's own transaction and the check would then report a false SUPERSEDED. The worker always passes a clean task, equal to `claim.version` (`_check_claim`). A `previous_questions_still_open` flag is ignored when the verdict has conflicts, so a new conflict is always asked. Full GitHub issue/PR URLs in questions are left as links and still create "mentioned this" cross-references; neutralising them would break legitimate links, so this is accepted (`#N`, `owner/repo#N` and `GH-N` are neutralised).

### Unsupported issues: one-line explanation (product decision 11, 2026-12-03)
`issue_type == "unsupported"` still moves the task to BLOCKED, but first Odin posts one comment: `CLARIFICATION_MARKER`, then a single line "Odin can't work on this issue: <reason>. If it is a code change, edit the issue to describe it; a maintainer can then remove and re-add the `<trigger label>` label to try again." The reason comes from the optional `ContextVerdict.unsupported_reason` (the prompt asks for one plain sentence only for unsupported issues). It is untrusted model output, so `unsupported_reason_for` applies the same `_plain` + `_escape` hardening as questions with a 200-character cap, backticks turned into apostrophes (a stray one would break the label's code span) and trailing punctuation or `…` trimmed; if nothing visible remains, a generic fallback is used. The retry hint names the label, not an edit alone: an edit of a BLOCKED task does nothing (intake only handles edits of active tasks), and only a re-trigger resumes it (ADR-0010), and applying a label needs triage access, so the hint says "a maintainer". The label is shown verbatim (only whitespace collapsed) in a code span whose fence is longer than any backtick run inside it. The fixed text never mentions `/odin`, and the reason cannot start a line, so it can never parse as a command. Same safety ordering as clarifications: `ensure_not_superseded`, post, `Clarification(kind="unsupported")` (history only; reminders and repeat detection read only `kind == "question"`) and a `context.unsupported_posted` event, then the transition. A post failure goes through normal worker error classification. Each human re-trigger of a still-unsupported issue gets a new comment; accepted, no dedup.

### Inconsistent or unusable output
- `sufficient=true` with conflicts: as before, the conflicts are asked (not treated as sufficient).
- Not sufficient and nothing to ask (no usable questions, missing items or conflicts): `run_context_validation` raises `AgentOutputError` (transient) and posts nothing. Applies to every validator.
- Claude only: `sufficient=true` (not unsupported, no conflicts) with no requirements → `AgentOutputError` (transient).
- `stop_reason == "max_tokens"` → `AgentOutputError(kind="permanent")`: the same issue would very likely be cut off again; BLOCKED with a reason that names `ODIN_CONTEXT_MAX_TOKENS`.
- `stop_reason == "model_context_window_exceeded"` → permanent too (deterministic for the same issue, QA F5).
- `stop_reason == "refusal"` → permanent (BLOCKED, category in the reason): a human should look.
- Any other stop reason, no/multiple text blocks, invalid JSON or schema mismatch → transient (a new sample usually fixes it; `worker_max_attempts` bounds cost, then FAILED).

### Error classification
Agents translate SDK errors into the provider-neutral `agents/errors.AgentError(kind, retry_after)`; `worker/outcomes.classify_failure` maps `kind` straight to the outcome, so the worker never imports a provider SDK (ADR-0004).

| Anthropic error | kind | Worker outcome |
|---|---|---|
| connection error, timeout, unparseable response | transient | retry with backoff |
| 408, 409, 429, 500–599, 529 overloaded | transient (`retry-after-ms` / `retry-after` honoured, capped by `worker_backoff_cap_seconds`) | retry |
| 401 authentication, 403 permission, 402 / `billing_error`, 404 (model unknown or not available to the org) | app | pause worker (`worker_app_pause_seconds`), task unchanged |
| 429 with `error_code == "enforced_spend_limit_reached"` (monthly spend cap) | app | pause |
| 400 whose message mentions "credit balance" (fallback; the documented signal is 402 `billing_error`) | app | pause |
| 413, or a 400 whose message says `prompt is too long` | permanent | BLOCKED with the reason |
| any other 4xx (`invalid_request_error` 400, 422, …) | transient, also logged at **error** (`context_validator.invalid_request`) | retry with backoff, FAILED after `worker_max_attempts` |
| other SDK errors (e.g. credentials) | app | pause |

**Owner decision (QA F4), replacing "other 4xx → permanent":** only the issue-size errors (413, "prompt is too long") are permanent, because only this issue causes them. Every other 4xx is usually configuration (a parameter the model rejects, e.g. `thinking.type.disabled`) or a bug, i.e. the same for every task. As permanent, each claimed task would be BLOCKED one by one and need a human `/odin` each. As app-wide, an unanticipated *per-issue* 400 would pause the whole worker forever (an app pause counts no attempts). As transient, it is bounded per task (`worker_max_attempts`, exponential backoff, then FAILED), recovers by itself once the configuration is fixed, and the error-level log makes it visible.

`describe_error` also redacts `sk-ant-…` strings.

### Usage events
- The Protocol still returns only `ContextVerdict` (fakes unchanged). Usage travels on a side channel: `agents/usage.report_usage(AgentUsage)` after every billed call; the worker installs a per-step sink (a `ContextVar`, so concurrent steps never mix) that writes `TaskEvent(kind="agent.usage")` **in its own short transaction, immediately**. Payload: `role`, `model`, `input_tokens`, `output_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `stop_reason`, `request_id`, plus the runner's `worker_id`/`state`/`claimed_version`.
- Why immediately and separately: tokens are billed whether or not the step's result is kept. Writing in the step's session would lose them when the step fails (e.g. GitHub down after the call), is superseded or is cancelled.
- Usage is reported for truncated and refused answers too. Without a sink (an orchestrator step called directly, as in unit tests) usage is only logged (`agent.usage`). A failing sink logs `agent.usage_not_recorded` and never fails the step.
- ~~No dollar cost is stored~~ Superseded by ADR-0016: every new `agent.usage` event carries `cost_usd` (priced by the worker's sink from `ODIN_MODEL_PRICES`) and `cache_creation_1h_input_tokens`; older events are priced on read.

## Alternatives considered
- **`messages.parse(output_format=ContextVerdict)`**: neat, but hides `stop_reason` behind a validation error.
- **Forced tool call**: 400 on Opus 5.5.
- **Hardening inside the Claude validator**: would leave any other validator (or a fake) able to post mentions or HTML.
- **Returning usage from `evaluate`** (tuple or wrapper): changes the Protocol and every fake for a cross-cutting concern. A `StepContext` callback does not reach the validator, which is built once per process.
- **Unclassified 400 as permanent** (the first version): a configuration error BLOCKs every task one by one (QA F4).
- **Unclassified 400 as app-wide**: one bad issue could pause the whole worker indefinitely.
- **Strip `ANTHROPIC_CUSTOM_HEADERS` silently** (pop it, or reset the client's headers): hides a misconfiguration and relies on SDK internals.
- **SDK `max_retries=0`**: every overload blip would cost a 30 s+ worker backoff and a GitHub refetch.

## Consequences
- With `ODIN_ANTHROPIC_API_KEY` set, `odin-worker` processes `VALIDATING_CONTEXT`; without it, the startup warning and waiting behaviour are unchanged.
- An Anthropic auth/billing problem pauses the whole worker (reminders included) every `worker_app_pause_seconds`, logged at critical level as `worker.app_auth_failed`, instead of failing tasks.
- `agent.usage` rows can exist for a step whose other writes rolled back; that is intended.
- On SQLite (tests) the usage sink's separate write needs the step's session to have no pending write transaction at that moment; true for `run_context_validation` (the rule "slow work first, writes at the end", ADR-0012). Future multi-call agents must keep that order.
- Issue size is not capped: a very long thread costs input tokens (1M context). Revisit if abuse appears.
