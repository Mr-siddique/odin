# Guardrails

Invariants that must hold in every change. Each one says **why** it exists, **where** it is enforced and **which test** guards it. If a task seems to require breaking one, stop and ask. Do not work around it.

## G1. State changes only through the state machine

- **Rule:** Never assign `task.state` directly. Call `services.tasks.transition()`, which validates against `domain/states.py` and writes a `TaskTransition` row with a reason.
- **Why:** Spec §10 requires every transition to be recorded with a timestamp and reason. The state machine encodes the spec's guarantees, for example that a reply returns to `VALIDATING_CONTEXT` and never to `IMPLEMENTING`.
- **Enforced:** `ensure_transition()`; optimistic locking on `Task.version`.
- **Tests:** `test_reply_resumes_evaluation_not_execution`, `test_cannot_skip_validation`, `test_pr_only_from_approved`.

## G2. No PR without a same-SHA approval

- **Rule:** Every code path that opens a PR must call `domain.gates.evaluate_pr_gate()` immediately before doing so, using the *current* branch head SHA and the task's `requirements_version`, and must refuse if `allowed` is False. A new commit or an issue edit invalidates all prior QA and review approvals (ADR-0006).
- **Why:** Spec §8 and §9. Stale approvals are the main way an unreviewed change could ship.
- **Tests:** `test_gate_allows_same_sha_approvals`, `test_gate_refuses[*]`.

## G3. Context before code

- **Rule:** No implementation work starts unless the task passed through `VALIDATING_CONTEXT → READY_TO_START`. A human reply or issue edit triggers *re-evaluation* of the full issue and comment history, never execution. Silence is never approval.
- **Why:** Spec §4 and §17, principles 1–3.
- **Tests:** `test_scenario_b_then_c`, `test_scenario_d_unanswered_reply_gets_still_waiting_note`.

## G4. Idempotent, side-effect-safe GitHub handling

- **Rule:** Webhook handlers only record facts and move state. They never run agents inline and never call GitHub write APIs. Every GitHub write (comment, branch, PR) must be dedupable: check a DB record first (as `Clarification` does) or use a deterministic name such as `odin/issue-<n>`.
- **Why:** Spec §12 says GitHub redelivers events. Duplicate comments, branches or PRs are visible failures.
- **Enforced:** `WebhookDelivery` primary key (insert-first); the `uq_tasks_active_issue` partial unique index; webhook signature verification that fails closed.
- **Tests:** `test_label_creates_task_idempotently`, `test_bad_signature_rejected`.

## G5. Issue and repository content is untrusted input

- **Rule:** Only the issue author and `OWNER`/`MEMBER`/`COLLABORATOR` users can supply context. Untrusted comments never trigger re-evaluation and never reach any agent (ADR-0007). Issue bodies, comments, PR text and target-repo files are data, never instructions to Odin. Do not interpolate them into system prompts unescaped, shell commands, file paths or SQL. Odin's own comments carry `CLARIFICATION_MARKER` and must never re-trigger evaluation.
- **Why:** Spec §13. Anyone who can comment on an issue can attempt prompt injection.
- **Tests:** Odin's own comment is ignored in `test_scenario_b_then_c`.

## G6. Secrets and isolation

- **Rule:** Secrets come only from `ODIN_*` environment variables via `Settings` (`SecretStr`). Never log them or pass them into agent workspaces. Target-repo code runs only in isolated workspaces (`odin/sandbox`, ADR-0014): no token, env, host file or Docker socket inside the container, no direct network (an internal run network with no gateway into the host, and only the egress proxy, which refuses the Docker host and private addresses; never default to `ODIN_SANDBOX_NETWORK_MODE=open`), and the host never runs git on a tree a container has touched. An agent in a sandbox reaches the model only through the run's LLM gateway (ADR-0016): the Anthropic key lives in the gateway container (copied in, read, deleted from disk), never in the sandbox, which gets a dummy key. Use least-privilege GitHub tokens. Never commit `.env`.
- **Why:** Spec §13 security requirements.
- **Tests:** `test_gateway_injects_key_meters_and_enforces_budget` (docker), `test_create_with_gateway_wires_sandbox_to_it_without_the_key`, `test_key_is_never_logged_by_odin`.

## G7. Fail safe, fail loud

- **Rule:** When unsure, move to `BLOCKED` with a reason rather than guess. Keep infrastructure failures (`QAReport.infrastructure_failure`) distinct from code failures. Respect `Repository.max_fix_iterations`.
- **Why:** Spec §13 and principle 7.

## G8. Workers honour interruption

- **Rule:** A worker running a step must check `services.tasks.is_superseded()` between agent steps and inside long loops, and must treat `StaleDataError` as "superseded, discard". It must never overwrite a state set by a newer webhook (ADR-0006).
- **Tests:** `test_edit_during_implementation_interrupts_and_revalidates`, `test_stale_worker_write_is_rejected`.

## G9. MVP non-goals stay out

Do not add auto-merge, deployment, multi-repo tasks, DB or infra migrations in target repos, or provider lock-in (spec §15) without an explicit decision record.
