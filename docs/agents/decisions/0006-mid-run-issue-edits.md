# 0006. Issue edits interrupt the run; work resumes on the same branch

- Status: Accepted
- Date: 2026-12-02 (product decision by project owner)

## Context
The spec only covers edits while Odin is waiting for context. The product decision for edits after work has started: **stop the current implementation, review the latest issue, make the relevant changes, then continue.** Label removal and issue close are covered in ADR-0009.

## Decision
1. An `issues.edited` webhook for a task in any execution state (`READY_TO_START`, `IMPLEMENTING`, `QA_IN_PROGRESS`, `REVIEW_IN_PROGRESS`, `FIXING`, `APPROVED`) moves it to `VALIDATING_CONTEXT`. It records `requirements.changed` with the interrupted state and bumps `Task.context_revision`.
2. **Interruption is cooperative.** The state change bumps `Task.version`. The worker running the old step must:
   - call `services.tasks.is_superseded(session, task_id, claimed_version)` between agent steps and periodically inside long agent loops, and abandon the step when it returns True;
   - treat `StaleDataError` on commit as "superseded" and discard the step's DB results.
   Commits already pushed to the task branch stay. They are the starting point for the revision.
3. Re-validation runs against the full, latest issue (trusted comments only, per ADR-0007). If the edit makes the issue unclear, the normal clarification flow applies.
4. On success, `requirements_version` is incremented and `requirements.revised` is recorded. **Amended by owner decision 23 (2026-12-04): an edit never starts Claude Code.** If the validation was started by an edit, the task does not go on to the developer: Odin posts one comment (`ODIN_EDIT_RELABEL_COMMENT`, placeholders `{progress}` and `{label}`; the built-in text says the edit does not start the developer agent by itself and that a maintainer can remove and re-add the label) and moves to BLOCKED. Re-adding the label (or `/odin`) unblocks it (ADR-0010); the developer then resumes `odin/issue-<n>` and changes only the delta. See "Decision 23" below.
5. **Approvals are bound to `requirements_version` as well as the commit SHA.** An approval given before the edit can never open a PR, even if the revision needed no new commit (ADR-0005).
6. An edit while `VALIDATING_CONTEXT` only bumps `context_revision`, so the in-flight evaluation fails its commit and re-runs on fresh context.

### Decision 23: an issue edit never starts Claude Code (2026-12-04, resolves open question 9)
Anyone who can edit the issue (its author, who may be an outsider, or a triager) could otherwise make Odin spend tokens again. Decision 22 made Claude Code run only on a trigger; decision 23 removes the last automatic path.
- **What the trigger is.** The context step asks `services.tasks.current_trigger`: the latest of the task's intake events `intake.labeled`, `intake.command`, `intake.unblocked` (the label or `/odin`: "label") and `intake.edited` ("edit"). Comment replies record `intake.comment`, which is not a trigger, so a reply keeps the trigger it answers. No event (a task made outside intake) counts as "label". *Why derived, not a column:* intake already writes these events in the same transaction as the state change they cause, so they cannot disagree with it; no migration, and the audit trail is the source of truth. The cost is one indexed query, made only when a check passes.
- **Flow.** An edit in any active state works as before (items 1, 2, 6): a run in progress is stopped, the context is checked again. Sufficient + trigger "label" → READY_TO_START (unchanged). Sufficient + trigger "edit" → requirements recorded (new `requirements_version`), one comment, `Clarification(kind="edit_relabel")`, event `context.edit_relabel_posted`, BLOCKED. Insufficient → questions and WAITING_FOR_CONTEXT as today; a later reply re-checks and then follows the same rule, so *label → questions → reply* continues to the developer, while *edit → questions → reply* ends in the comment and BLOCKED.
- **Strict reading.** Every edit counts, also one made while Odin waits for answers (an author who answers by editing the issue instead of replying) or during the first check after the label. A label added while the task is still active is ignored by intake as before (ADR-0010), so it does not switch the trigger back; the maintainer re-adds it once the task is BLOCKED.
- **Work of a superseded run** (simplified after review 22). The developer step pushes a finished run's work **before** it checks for supersession: the push happens whenever the run produced commits, also when the edit landed during the run or the push (the push is shielded from the heartbeat's cancellation and finishes; ADR-0017 item 7); only the comment and the state change are dropped. The context step then does not need to be told: on the edit path it reads `odin/issue-<n>` from GitHub (`GitHubGateway.branch_head`, one REST call, only when the check passes after an edit). If the branch exists, the comment says "The work so far is on the branch `odin/issue-<n>`" and `branch_name`/`head_sha` are set from GitHub (review 22 M2: this also covers an edit after the push but before the developer step committed, whose outcome checkpoint is refused by the claim check). Otherwise it says "Nothing has been implemented yet." A run stopped while Claude Code is still working has nothing exported yet: its work is dropped, as before (open question 6).
- **Out-of-order deliveries** (review 22 L1). GitHub does not guarantee webhook order. Intake stores GitHub's own time of each trigger (`github_at`: the issue's `updated_at`, for `/odin` the later of that and the comment's `created_at`) in the `intake.labeled` / `intake.command` / `intake.unblocked` event. An `issues.edited` whose `issue.updated_at` is **not later** than the latest trigger's `github_at` was made before the trigger: it is ignored (`intake.edit_ignored`, reason `predates_trigger`), so it cannot turn a label-started validation into an edit-started one. Its text is not lost: the validation reads the current issue from GitHub. Both times come from GitHub's clock, so Odin's clock skew does not matter. An edit in the same second as the label counts as "not later" and is ignored; events without `github_at` (older tasks) never ignore an edit.
- **Tests:** `tests/test_decision_23.py` (including the edit after the push, the edit during the push and the out-of-order edit), and `test_edit_during_implementation_interrupts_and_revalidates` (now BLOCKED with the comment, then a re-label reaches READY_TO_START).

## Alternatives considered
- **Ignore edits after start:** simple, but it ships stale requirements.
- **Restart from scratch on a new branch:** wastes work, and it isn't what was asked for.
- **Hard-kill the agent process:** may be needed later for cost reasons. Cooperative checks are the MVP contract. A worker may also kill the agent sandbox when `is_superseded` turns True.

## Consequences
- Frequent edits mean repeated interruptions. There is no debounce yet. Add one if it becomes a problem.
- `fix_iterations` is not reset by an edit. The fix budget is per task (memory.md product decision 12).
