# 0009. Started tasks run to completion

- Status: Accepted
- Date: 2026-12-02 (product decision by project owner)

## Context
What should happen if the `agent` label is removed or the issue is closed while Odin is working?

## Decision
**Once a task has started, Odin completes it.** `issues.unlabeled` and `issues.closed` do not change task state. Reply and edit handling keep working on closed issues, and the PR is still opened when the gate passes.

The label is only an entry trigger. A new task is created only by a `labeled` event on an **open** issue with no active task.

## Consequences
- Stopping a run needs an explicit cancel action. That will be a dashboard or API action, not built yet.
- A PR may be opened for an issue that was closed in the meantime. The PR description should mention that.
