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
4. On success, `requirements_version` is incremented and `requirements.revised` is recorded. The developer is called with `resume_branch=task.branch_name`. It compares the new requirements with what is already on the branch and changes only the delta.
5. **Approvals are bound to `requirements_version` as well as the commit SHA.** An approval given before the edit can never open a PR, even if the revision needed no new commit (ADR-0005).
6. An edit while `VALIDATING_CONTEXT` only bumps `context_revision`, so the in-flight evaluation fails its commit and re-runs on fresh context.

## Alternatives considered
- **Ignore edits after start:** simple, but it ships stale requirements.
- **Restart from scratch on a new branch:** wastes work, and it isn't what was asked for.
- **Hard-kill the agent process:** may be needed later for cost reasons. Cooperative checks are the MVP contract. A worker may also kill the agent sandbox when `is_superseded` turns True.

## Consequences
- Frequent edits mean repeated interruptions. There is no debounce yet. Add one if it becomes a problem.
- `fix_iterations` is not reset by an edit. Whether a requirements change should reset the fix budget is an open question in memory.md.
