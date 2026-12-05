# 0020. PR creation and look-before-posting for every GitHub write

- Status: Accepted. Built in chunk 9 (the last MVP chunk); revised in the chunk 9 fix round (QA-9 + senior review: the open-PR invariant, the adoption rule, URL hardening, reused comments).
- Date: 2026-12-05

## Context
Spec §9: when QA and the reviewer agree on the same commit, Odin opens a pull request whose description says what changed, how it was checked, what QA and the reviewer found, how many fix rounds there were, the known limitations and the cost. Spec §8 / G2: the PR uses only approvals bound to the branch's current head. Decision 25: Odin re-runs the checks itself before the PR. Decision 28: GitHub writes must never be duplicated, even when a write's outcome is unknown. Decision 29: the PR is ready for review (not a draft); Odin never merges. Open question 5 in memory.md (a comment posted, then the step's commit failed, gets posted again on the retry) is a case of decision 28.

## Decision

### PR step (APPROVED -> PR_CREATED)
`worker.steps.pr_step` -> `orchestrator/pr.run_pr`, a sandbox step (registered with the others, so only on workers that have the developer dependencies, which today means an Anthropic key, though the step itself spends no tokens). No agent runs and nothing costs tokens. Order:
1. **Live head.** `github.branch_head("odin/issue-<n>")` must equal `task.head_sha`. Missing or different: `pr_branch_moved` failed comment + BLOCKED. A missing branch is treated as moved (someone deleted it; a human must look).
2. **Odin's final checks** (decision 25): a fresh sandbox with `llm_budget_usd=None` (no gateway, no key, no agent), cloned from the branch (its head must again be `task.head_sha`), checks resolved exactly as QA does (`resolve_checks`), install + checks run by `qa.run_checks`, and `git diff --name-status <base>...HEAD` for the file list. A failure here is not a code finding (QA passed on this very commit), so: comment (likely flaky or environment) + BLOCKED, no fix round. No checks at all: the no-checks comment + BLOCKED. The result is saved as the `pr.checks` checkpoint so a retry after a GitHub failure does not run the sandbox again (reused only for the same sha).
3. **Gate (G2).** The head is read live again; then the version check and `services.findings.pr_gate(session, task, head_sha=live)`. `pr_gate` now takes the live head explicitly (ADR-0005): callers can no longer pass the cached field by accident. Refused: comment listing the reasons + BLOCKED.
4. **Contents.** Title from `ODIN_PR_TITLE_TEMPLATE` (`{title}`, `{number}`; capped at 256 characters). Body from `ODIN_PR_BODY_TEMPLATE` with `{link}` (`ODIN_PR_ISSUE_KEYWORD #n`, default `Closes`), `{summary}` (the developer's last summary), `{requirements}`, `{files}`, `{checks}` (Odin's final run, Odin's run in the approving QA round, the checks QA's agent reports), `{qa}`, `{review}`, `{rounds}`, `{limitations}` (non-blocking findings, disputes that stood, gaps) and `{cost}` (spent of budget, plus a per-role breakdown from `services.budget.spend_by_role`). All agent text goes through `agent_run.inert` (no HTML, Markdown links, images, mentions, issue references; URLs made plain with a zero-width joiner after the scheme's colon and inside `www.`, so neither a bare link nor a closing keyword followed by a full issue URL is live (QA-9 F2); emphasis escaped); file names, commands and shas are code spans. Lists are capped (`ODIN_PR_LIST_ITEMS`), the summary too (`ODIN_PR_SUMMARY_MAX_CHARS`), and the body is cut at a line to `ODIN_PR_BODY_MAX_CHARS` with a note.
5. **Open** (`github.writes.open_pull_request`, which requires the `GateDecision` and raises `PullRequestRefused` unless it allows): find an open PR from the branch into the default branch; adopt it **only if Odin's own identity opened it** (`orchestrator.comments.own_pull`: `is_odin_identity` on the PR's `user.login` / `performed_via_github_app`; pull request JSON normally has no App field, so in practice `ODIN_GITHUB_BOT_LOGIN` decides). Anyone else's open PR: `ForeignPullRequest` -> `pr_foreign` failed comment + BLOCKED, the PR left alone. No PR: create it ready for review. A 422 "already exists" or an ambiguous failure -> look again and adopt (same ownership rule); not found -> the original error is raised (the worker retries; the next attempt looks first). Never creates twice.
6. **Head check.** If GitHub's PR head is not the approved sha (a push between the gate and the create, or to an adopted PR's branch), the PR is closed and the step fails with `pr_branch_moved` + BLOCKED. (The chunk 9 version only recorded `pr.head_mismatch`.)
7. One issue comment linking the PR (`ODIN_PR_CREATED_COMMENT`), `pr_number` / `pr_url` stored, events `pr.opened` or `pr.adopted` (gate, checks, cost, title, body size, comment id), PR_CREATED. A comment GitHub refuses for good (a 4xx that is not 401 or a rate limit) is logged and recorded as `pr.comment_failed`, and the task still moves to PR_CREATED: the PR exists and must be recorded.

An edit supersedes the step: `ensure_not_superseded` before every write and the transition. No database statement runs during the sandbox or the GitHub reads before the gate; the gate's reads, the PR write and the comment share one short transaction, like every step's comments.

### Invariant: an open Odin PR exists only while its task is PR_CREATED (QA-9 F1)
A PR opened on GitHub but not recorded would show later, unapproved commits (G2): the developer keeps pushing `odin/issue-<n>` after the task leaves PR_CREATED's path. Three layers keep the invariant:
- **Every BLOCKED exit of the PR step** (`orchestrator/pr._block`) first closes Odin's open PR from the branch (`github.writes.close_own_pull_request`, `GitHubGateway.close_pull_request`: `PATCH /pulls/{n}` with `state: closed`), records `pr.closed_stale` and says so in its comment.
- **An edit that supersedes the step after the PR was opened or adopted** (`TaskSuperseded` from the comment's or the transition's version check) closes it before re-raising (best effort: a failure is logged).
- **The backstop in the context step**: the first thing `run_context_validation` does (GitHub only, before any DB statement) is close Odin's open PR from the branch. Every path back to the developer goes through validation (an edit, or a re-label after BLOCKED), so a PR left open by any failure (the step's close failed, the commit after the comment failed, a crash, the worker's BLOCKED after an exception) is closed before new commits are pushed. `pr.closed_stale` is recorded and the step's comment, if any, mentions it. Idempotent: a closed PR is no longer listed. A PR someone else opened is never closed.

Residual: between such a failure and the next validation the PR is open while the task is not PR_CREATED (no new commits are pushed in that window: only the developer pushes, and it runs after validation).

### Look before posting (decision 28), every comment path
- Every Odin comment carries a hidden marker at its end: `<!-- odin:post task=<id> scope=<latest TaskTransition id> purpose=<purpose> -->` (`github.writes.post_marker` / `with_marker`). The scope makes a retry of the same step instance find its comment while a later round posts anew. The context step adds `-r<context_revision>` to its purposes, so a reply or edit gets new questions within the same scope. Reminders use `reminder-<n>`.
- `github.writes.post_once`: list the issue's comments (`since` = the scope's transition time minus `ODIN_COMMENT_LOOKUP_MARGIN_SECONDS`, for clock skew) and skip when **Odin's own identity** (`is_odin_identity`: App id or bot login) posted one with that marker. The marker alone proves nothing: an outsider can type it. Else post. On an ambiguous failure (`sent_nothing` is false) list again: found = posted; not found = raise the original error, so the worker retries and the retry looks first. A failure of the listing itself raises the original error.
- All step comments go through `orchestrator.comments.post_task_comment` (scope, version check, `post_once`), and `post_and_record` stores the `Clarification`: `Posted.body` is the text that is on GitHub (a reused comment keeps its own wording, marker stripped), and a reused questions comment gets no `questions_hash` (QA-9 F3). The reminder job uses the same marker and lookup in its own flow: an existing comment is recorded as posted; after an ambiguous POST it looks again before falling back to the "outcome unknown" path (kept when the lookup fails).
- The issue-comment listing sends `since` as `YYYY-MM-DDTHH:MM:SSZ` in UTC (`github.client.since_param`).
- The reminder job keeps its own flow instead of `post_once`: a listing failure *before* the POST must go to `_failed` (handed back, nothing sent), while an ambiguous POST must go to "outcome unknown"; `post_once` re-raises both as exceptions that cannot be told apart.
- Residuals: a listing that still lags after an ambiguous failure lets the retry post a second copy; a retry whose step reaches a different outcome (another purpose) posts a second comment.
- `sent_nothing` moved from `worker.reminders` to `github.writes` (importers use `github.writes`). Its rule (connect errors, auth errors and 4xx sent nothing; everything else is ambiguous) is unchanged (ADR-0011).

### Permissions
The GitHub App needs **Pull requests: write** in addition to Issues: write and Contents: write (README, `.env.example`). Odin does not change App settings itself.

## Alternatives considered
- **Trusting the marker alone**: anyone could silence an Odin comment by posting the marker first. Rejected; identity decides.
- **A DB "outbox" row per comment, committed before the POST**: needs a schema change and a second transaction per comment; GitHub itself is the record, so listing it is simpler and also covers comments whose audit row was lost.
- **Marker at the start of the comment**: `CLARIFICATION_MARKER` must stay first for intake's self-detection; the end is hidden too.
- **Re-using QA's check results instead of a final run**: decision 25 asks Odin to run them itself before the PR; the cost is one sandbox run of the checks, no tokens.
- **A draft PR**: decision 29 says ready for review.
- **Updating an adopted PR's body**: only Odin's own open PR is adopted, and the invariant means one exists only from an attempt of this same PR step on the same approved commit (any earlier one was closed when the task left that path); not worth another write path.
- **Adopting any open PR from the branch** (the chunk 9 version): someone else's PR would become "Odin's" with text and commits Odin never checked.
- **Only recording a head mismatch** (the chunk 9 version): left a ready-for-review PR showing an unapproved commit.

## Consequences
- One extra GitHub listing per comment (and two after an ambiguous failure). Listings are scoped by `since`, so they stay small.
- Open question 5 is resolved: a retry after a failed commit finds the comment and does not post it again.
- Tests must strip the trailing marker when comparing comment text (`tests.conftest.strip_post_marker`). `FakeGitHub` has a PR API (`pulls`, `pr_creates`, 422 for a second open PR) and `list_issue_comments`.
- Not built: auto-merge, per-repo template overrides, updating an existing PR's body, CI-status integration.
