# 0018. QA agent and the developer <-> QA loop

- Status: Accepted. Built in chunk 7.
- Date: 2026-12-05
- Amended 2026-12-06 ([ADR-0023](0023-robust-agent-reports-and-resume.md), decision 33): the report is parsed tolerantly (null optional fields use their defaults, `"line": "12"` and a code fence are accepted; unknown keys are still refused, since a misspelled verdict key would otherwise approve); a missing or invalid report after a normal finish gets up to `ODIN_REPORT_REPAIR_ATTEMPTS` repair calls in the same sandbox (resuming the agent's session; `qa.report_repair` events; a repaired report may never be more permissive than the original, and a fresh repair with no readable original may only request changes) before `qa_report_invalid` applies; a QA agent failure or stop records a resume point, and a re-trigger resumes QA on the same commit when nothing changed (instead of re-running the developer).
- Amended 2026-12-06 ([ADR-0021](0021-repo-declared-sandbox.md)): checks and the install command come from the repository's `.odin/checks.toml` (operator `Repository.checks` still override the checks); no stack fallback, no `ODIN_QA_CHECKS`. A sandbox whose environment is refused (files invalid, image build failed) is a comment + BLOCKED before any agent, not a fix round.

## Context
Product decisions 24-27 (2026-12-05) replace separate QA/review/PR steps with an agent loop: after the developer (ADR-0017), a separate **QA agent** (Claude Code) checks the work; developer and QA loop until QA agrees; then the reviewer (chunk 8). Agents exchange structured findings (severity, evidence, requirement, reasoning); the developer answers each one (fixed, or disputed with reasoning); a disputed finding may only be re-raised with new evidence. The repository's check commands are operator config injected into the QA prompt, and Odin re-runs them itself so an approval never rests on an agent's claim alone. The branch is pushed after every round and on every stop. Every step has its own model, defaulting to `claude-haiku-5-5`; the default budget is $5.

Constraints carried over: one worker step per state with leases (ADR-0012), decision 22 (Odin never re-runs Claude Code by itself), decision 23 (an edit never starts Claude Code and stops a run in progress), G2 (approvals bound to a commit and a requirements version), G5 (issue and agent text are data), G6 (the key stays in the LLM gateway, ADR-0016).

## Decision

### Step structure: one step per state, a fresh sandbox per step
| State | Step | What runs |
|---|---|---|
| IMPLEMENTING | `implement_step` -> `develop.run_development` | first run, or a resumed run after BLOCKED (gets the still-open findings) |
| QA_IN_PROGRESS | `qa_step` -> `qa.run_qa` | Odin's checks, then QA's Claude Code on the pushed head |
| FIXING | `implement_step` -> `develop.run_development` | fix round: only the open findings, must answer each |

Each step creates its own sandbox cloned from the pushed branch `odin/issue-<n>`, with its own gateway and the budget left. The brief suggested one sandbox for the whole loop; we chose a sandbox per step because:
- it keeps ADR-0012's model (one state per claimed step, leases, heartbeats, crash recovery per step) and decision 22's checkpoints per state (`step.checkpoint` scoped by state + the latest transition id) unchanged;
- QA tests exactly the commit Odin published, on a clean checkout, never a workspace the developer agent could have left in a special state (build artefacts, untracked files, a modified git config);
- it needs no long-lived container across worker restarts. The cost is one clone + install per round (zero tokens).

The runner preloads a `services.findings.LoopContext` (open findings, per-key history, disputes that stood, the last developer summary) in its short read transaction for QA_IN_PROGRESS/FIXING/IMPLEMENTING, so no step opens a transaction during sandbox work.

### QA run (`orchestrator/qa.run_qa`)
1. Budget left <= 0 -> stopped comment + BLOCKED, no sandbox.
2. GitHub reads, then the sandbox. If the branch does not exist on GitHub (`ws.resumed` false), a transient `SandboxInfraError` (the worker retries; nothing spent, review L3). If the branch head is not `task.head_sha` (someone else pushed after Odin's developer), `branch_moved`: failed comment + BLOCKED before any check or agent runs. Odin never adopts another head (G2).
3. Checks: `domain.qa.resolve_checks(repository.checks, environment.checks)` (amended by ADR-0021: the operator's per-repository checks if non-empty, else the repository's `.odin/checks.toml` from its default branch; `ODIN_QA_CHECKS` and the stack test command are gone). An invalid operator value -> `ODIN_QA_NO_CHECKS_COMMENT` + BLOCKED before any agent runs (QA never approves on zero checks; the file always has at least one).
4. **Odin runs the install command and every check itself first**, on the clean checkout (`ODIN_QA_CHECK_TIMEOUT_SECONDS` each, output tail kept). A failed install is recorded as a check named `install` (a reserved name: `validate_checks` refuses it for configured checks). Running them before the agent means nothing QA's agent does (it runs arbitrary commands) can influence Odin's results.
5. Git state recorded (`GIT_STATE_COMMAND`: HEAD + `status --porcelain`, hooks/fsmonitor off), required checkpoint `qa.agent_started`, then Claude Code with the developer's hardened command line (`--bare`, strict empty MCP config, disallowed web tools, no session persistence) and `ODIN_QA_MODEL`, `ODIN_QA_MAX_TURNS`, `ODIN_QA_TIMEOUT_SECONDS`. The prompt carries the requirements, the trusted issue view, the checks to run, the developer's summary and, from round 2, the open findings and the findings whose dispute stood (`state`: `open`/`dispute_stood`), each with the developer's answer (QA-7 F3), all as escaped JSON in tags (G5). The system prompt also tells QA to raise a blocking finding when the change deletes, skips or weakens tests or check configuration without the requirements justifying it (prompt only, no diff heuristics).
6. **QA cannot change the branch: nothing from the QA sandbox is ever exported or pushed** (no bundle, no publisher call; the sandbox is destroyed). That is the guarantee. Odin also compares the git state before and after the run and records `qa.repository_changed` as an audit event when it differs (simplification S1: no reset/clean, it protected nothing). The verdict still stands: Odin's checks ran before the agent, and QA's findings are about the pushed commit.
7. The report `.git/odin/qa-report.json` (removed before the run) is parsed strictly (`domain.qa.parse_report`): size cap `ODIN_QA_REPORT_MAX_BYTES`, Pydantic strict, unknown keys refused (since ADR-0023 harmless deviations such as null optional fields are normalised first; unknown keys stay refused), `commit_sha` must equal the tested sha, ids unique and never `odin-*`, decision consistent with the findings, every string cleaned (control/format characters removed) and secret-redacted, per-field length caps. Invalid or missing -> `qa_report_invalid` failure (since ADR-0023 only after the repair calls fail). The recorded reason is Odin's own words only: schema field names, list indexes and pydantic error types, never an agent-chosen key or value (QA-7 F4). There is no `disputes_accepted` field (S2: it changed nothing).
8. Usage reported per gateway record with role `qa`; the sandbox is always destroyed; the outcome is checkpointed (`qa.outcome`) so a failed comment or commit finishes without another run.

### Verdict (`domain.qa.judge`, pure)
- Each failed Odin check becomes a blocking finding `odin-check-<name>` (`check_finding_id`: the name when the id fits in 63 characters, else a prefix plus a hash of the whole name in exactly 64, so distinct names never share an id, QA-7 F5) with the command and output tail as evidence, capped like a QA finding's.
- A finding id counts as **disputed** while the developer's latest answer to it is `disputed`; a later non-blocking mention or an unanswered round does not undo that (QA-7 F1).
- A QA finding whose id was disputed by the developer in an earlier round is accepted only with a non-empty `new_evidence` that differs (case/space-insensitive) from every earlier evidence for that id; otherwise it is dropped and listed under `rejected` (`disputed_without_new_evidence`) in the event and the approval report.
- **Approved** iff no accepted blocking finding and every Odin check passed.
- **Environment**: checks failed, QA reported `environment_problems` and no blocking finding of its own -> `ODIN_QA_ENVIRONMENT_COMMENT` + BLOCKED (sending an environment problem to the developer would burn rounds on something code cannot fix).

### Recording a round (`services/findings.record_qa_round`)
- `Approval(kind=QA, commit_sha=<tested sha>, requirements_version=<task's>, iteration=fix_iterations, approved=…, report=…)`. The tested sha is `task.head_sha` (a moved branch never gets here); `task.head_sha` is only filled when it was empty. The PR gate (G2, `domain.gates`) then only accepts it for that exact commit and requirements version.
- Earlier open findings: re-raised in this round -> `reraised`; otherwise -> `resolved` with `resolved_in_sha`. **Except for an environment verdict**: nothing was judged on the code, so earlier open findings stay open (`resolve_earlier=False`, review M1) and a resumed developer still gets them. New blocking findings -> `open`; non-blocking -> `info`. `Finding.key` is the protocol id, so history is per key across rounds.
- Migration `0006` adds `key`, `category`, `evidence`, `requirement_ref`, `new_evidence`, `status`, `response_status`, `response` to `findings`.

### Transitions after QA
- Approved -> REVIEW_IN_PROGRESS (the senior reviewer, ADR-0019).
- Changes requested and `fix_iterations >= repository.max_fix_iterations` -> `ODIN_QA_ROUND_LIMIT_COMMENT` listing the open findings (ids/locations as code spans, summaries hardened like the context validator's questions plus backticks made apostrophes and emphasis escaped, at most 10) + BLOCKED. The branch is already pushed (decision 26).
- Changes requested otherwise -> `fix_iterations += 1`, FIXING. `fix_iterations` is never reset (decision 12).
- Limit/time/turns/budget -> stopped comment; failure/invalid report/interrupted -> failed comment; both BLOCKED, never re-run (decision 22).

### Fix round (`orchestrator/develop.run_development` in FIXING)
- The prompt gets only the **open** findings (`<open_findings>` escaped JSON) and the fix rules: answer every finding in `.git/odin/responses.json` (`fixed` or `disputed` + explanation). `domain.qa.parse_responses` requires exactly the open ids. Valid answers are stored on the finding rows (`response_status`, `response`); an invalid file is recorded (`responses_error`) and the round still goes to QA, which then sees the findings as unanswered (simplest safe option: QA re-checks the code anyway).
- Completed with new commits -> push, QA_IN_PROGRESS. **Completed without a new commit on a branch that already holds this task's work** (resumed, ahead of the default branch, and at `task.head_sha`: a fix round or a resumed run that only disputes) -> QA_IN_PROGRESS on the existing head, not the developer's "no changes" BLOCKED. A first run without commits still BLOCKs as before, and so does a new task (after FAILED/CANCELLED) that found an earlier task's `odin/issue-<n>` (review L1).
- Every developer round pushes (decision 26); stops push too (decisions 20/22).

### Decision 22 and 23 in the loop
- QA: `qa.agent_started` is a required checkpoint before Claude Code; any later claim of QA_IN_PROGRESS that finds it without `qa.outcome` posts the interrupted comment + BLOCKED. Fix rounds reuse `developer.agent_started`/`developer.outcome`; checkpoints are scoped by state and the task's latest transition id, so round 2's marker never matches round 1's. All checkpoint writes are claim-checked by the runner's sink (unchanged).
- An issue edit supersedes the step as everywhere else (heartbeat cancellation, `ensure_not_superseded` before every comment and transition); QA changes nothing on the branch, so a superseded QA run loses nothing but tokens. The edit then goes through the context check and decision 23 (comment + BLOCKED until re-labelled).

### Resume after BLOCKED
(Since ADR-0023: when the block was QA's or the reviewer's own agent failure or stop and the head, requirements and, for the review, QA's approval are unchanged, the re-trigger goes from the context check straight back to that step. Otherwise as below.)
Re-adding the label runs the context check, then READY_TO_START -> IMPLEMENTING on the existing branch. The developer gets the still-open findings (if any) and the resumed-branch note; with no new commit it goes to QA on the existing head. A resumed IMPLEMENTING run does not increment `fix_iterations`, so a task blocked at the round limit gets exactly one more developer -> QA pass before the limit stops it again, unless an operator raised `max_fix_iterations`.

### Models and budget (decision 27)
`ODIN_DEFAULT_MODEL` (`claude-haiku-5-5`) fills any of `ODIN_CONTEXT_MODEL`, `ODIN_DEVELOPER_MODEL`, `ODIN_QA_MODEL`, `ODIN_REVIEWER_MODEL` left unset or empty. Every configured model must be priced; the gateway's allowed list defaults to the developer and QA models (an explicit list must contain the QA model). Haiku 5.5 is tier-priced (ADR-0016). The context validator's request (structured `output_config.format`, `output_config.effort`, no `thinking`) is valid on Haiku 5.5. Default task budget $5.

## Consequences
- The PR (chunk 10) can rely on: an approved QA `Approval` for the head sha and current requirements version, backed by Odin's own check run on that commit.
- A round costs a clone + install + Odin's checks, plus the agents' tokens.
- QA's agent runs arbitrary commands in the sandbox (G6 unchanged: no key, egress via proxy); it can lie in its report, but cannot make a failing Odin check pass or change the branch.
- Residual: QA could approve a change that misses a requirement when the checks pass; the reviewer (chunk 8) is the second line.

## Residual risks (accepted)
- **Disputes match by exact id only (QA-7 F2, not fixed by decision).** QA can re-raise a disputed finding under another id (`F1` for `f1`, or a new id) with the old evidence and it is accepted. Fuzzy matching would invent rules (what counts as "the same finding"?). The developer can dispute it again; the round limit bounds the cost; the reviewer (chunk 8) is the second line.
- **Any rewording counts as new evidence.** `new_evidence` only has to differ (case/space-insensitive) from earlier evidence; Odin cannot judge whether it is substantively new. Same mitigations as above.
- **Developer code reaches the LLM gateway during Odin's own checks (review L2).** The checks run the repository's code in a sandbox whose gateway is already up, before `qa.agent_started`. Code the developer wrote could call the gateway (the model allow-list applies). Spend is metered and bounded by the task budget like any other call; no key leaves the gateway.
- **Tier mismatch near 100K prompt tokens.** Admission prices the worst case at the tier of the request's input bound, billing uses the actual prompt; near the threshold the estimate and the bill can sit in different tiers. The admission side is never below the billed tier, so the budget still holds; the reported cost can differ from Anthropic's invoice by the tier difference of one call.
- **Comment posted, commit lost.** As in earlier chunks (open question 5): if a QA comment is posted and the step's commit then fails, the retry from the `qa.outcome` checkpoint can post it again (no re-run of the agent).
- **Developer weakens tests.** QA is told to look for deleted/skipped/loosened tests and check configuration (prompt only); a QA that misses it is caught only by the reviewer (chunk 8).
- Not built: PR creation, per-repo QA time/turn overrides, cost in the PR. The reviewer is ADR-0019 (chunk 8); it generalises parts of this step (shared agent run, finding sources), see there.
