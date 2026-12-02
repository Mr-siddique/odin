# Odin — MVP Product & Engineering Specification

**Version:** 0.1  
**Status:** Draft  
**Purpose:** Define the first usable version of Odin, an autonomous GitHub issue-to-PR engineering system.

---

## 1. Product Overview

Odin is an autonomous software engineering system that takes eligible GitHub issues, understands the requested change, implements it, validates the implementation, reviews the changes independently and creates a pull request.

Odin should operate with minimal human intervention while maintaining clear quality gates, traceability and control over code changes.

The primary workflow is:

**GitHub Issue → Context Validation → Implementation → QA → Independent Review → Fixes → Pull Request**

Odin must not start implementation when an issue lacks sufficient context. It must request clarification directly on GitHub, pause execution and wait for a human reply.

## 2. MVP Goals

The MVP should demonstrate that Odin can:

1. Detect eligible GitHub issues.
2. Understand whether an issue contains sufficient implementation context.
3. Ask the issue author for missing information when necessary.
4. Resume evaluation when someone replies.
5. Implement sufficiently specified issues autonomously.
6. Run automated quality checks.
7. Independently review its implementation.
8. Resolve review findings through an iterative fix-and-review process.
9. Create a pull request when all approval conditions are satisfied.
10. Maintain a complete history of decisions, actions, test results and execution status.

## 3. Issue Intake

### Trigger

Odin should monitor configured GitHub repositories.

An issue becomes eligible when it receives the configured `agent` label.

### Initial processing

When an eligible issue is detected, Odin should:

- Validate that the repository is configured.
- Identify the issue and its associated repository.
- Fetch the issue description, labels, comments and relevant metadata.
- Check whether an active Odin task already exists for that issue.
- Create a task record and begin context evaluation.

Repeated webhook deliveries must not create duplicate tasks.

### Issue eligibility

The MVP should support:

- Bug fixes.
- Feature implementation.
- Refactoring tasks.
- UI changes.
- Backend/API changes.
- Test and maintenance tasks.

Unsupported or ambiguous tasks should be flagged rather than attempted blindly.

## 4. Context Validation — Critical Requirement

Before implementation, Odin must determine whether the issue contains enough information to make a reliable engineering change.

This is a mandatory gate.

### What constitutes sufficient context?

The issue should provide enough information to establish:

- What needs to be changed.
- Why the change is required, where relevant.
- Expected behaviour or acceptance criteria.
- Relevant screens, APIs, modules or workflows, where applicable.
- Reproduction steps for bugs, where applicable.
- Expected results or constraints.

Not every issue needs every item. Context requirements should depend on the issue type.

For example:

**Sufficient context**

> On the product details screen, the cart icon should display the total number of items currently in the cart. The count should update when an item is added or removed. It should remain consistent when navigating back to the screen.

**Insufficient context**

> Fix the cart issue.

The second issue does not explain what is broken or what behaviour is expected.

### Insufficient-context workflow

If Odin determines that the issue lacks sufficient context:

1. Do not start implementation.
2. Identify the exact missing information.
3. Post a clarification comment on the GitHub issue.
4. Update the task status to `WAITING_FOR_CONTEXT`.
5. Stop active agent execution.
6. Wait for a new comment or reply on the issue.

Example GitHub comment:

> Odin needs a little more information before it can safely implement this issue.
>
> Could you please clarify:
>
> 1. What exactly is the expected behaviour?
> 2. What is the current behaviour?
> 3. Which screen or workflow is affected?
> 4. What should happen in the expected scenario?
>
> Once these details are available, Odin will re-evaluate the issue and proceed if the requirements are sufficiently clear.

Odin should ask focused questions rather than post a generic request for more details.

### When someone replies

When a new comment is posted on an issue in `WAITING_FOR_CONTEXT`:

1. Detect the new comment.
2. Fetch the latest issue description and all relevant comments.
3. Re-evaluate the complete issue context, not just the latest reply.
4. Determine whether the new information resolves the missing requirements.
5. If context is still insufficient:
   - Post a follow-up clarification comment.
   - Remain in `WAITING_FOR_CONTEXT`.
   - Do not start implementation.
6. If context is sufficient:
   - Record the validated requirements.
   - Move to `READY_TO_START`.
   - Begin the implementation workflow.

The reply must not automatically trigger implementation. It must trigger a fresh context evaluation.

### Additional context rules

- Odin must not interpret silence as approval.
- Odin must not repeatedly post identical clarification comments.
- Odin should preserve the conversation history.
- Odin should consider all relevant comments, including subsequent clarifications.
- If requirements conflict, Odin should ask for clarification instead of choosing an interpretation arbitrarily.
- If the issue is edited while waiting, Odin must include the latest description in its evaluation.

## 5. Autonomous Implementation

Once context validation succeeds, Odin begins implementation.

The implementation agent should:

1. Read repository-level instructions and relevant documentation.
2. Understand the existing architecture and coding conventions.
3. Identify relevant source files, dependencies and tests.
4. Produce an implementation plan.
5. Implement the requested change.
6. Run relevant targeted tests.
7. Inspect its own diff for unintended changes.
8. Commit the implementation to a dedicated branch.

The agent should prefer minimal, focused changes and avoid unrelated refactoring.

### Implementation boundaries

- Work only within the configured repository and task workspace.
- Do not modify unrelated files without a clear requirement.
- Do not commit directly to the default branch.
- Do not create a PR before all quality gates pass.
- Record relevant implementation decisions and assumptions.
- If an unexpected blocker makes implementation unsafe, stop and request clarification.

## 6. Quality Assurance

QA must validate the implementation independently of the developer's claim that the task is complete.

### Automated checks

The quality gate should support the checks configured for each repository, such as:

- Linting.
- Type checking.
- Unit tests.
- Integration tests.
- Build validation.
- Relevant end-to-end tests.
- Additional repository-specific checks.

Odin should determine which checks apply to the changed files and the issue.

### QA responsibilities

The QA agent should:

- Understand the original requirements.
- Inspect the implementation.
- Execute relevant tests.
- Identify missing scenarios.
- Report reproducible failures.
- Distinguish actual failures from environmental problems.

QA should not approve an implementation merely because the developer agent reports success.

### QA output

Each QA run should produce:

- Commit SHA tested.
- Checks executed.
- Pass/fail status.
- Test failures and relevant output.
- Identified gaps.
- Final QA decision.

## 7. Independent Code Review

A separate reviewer should evaluate the implementation against the original issue and acceptance criteria.

The reviewer should have read-only access to the implementation.

### Review responsibilities

Check for:

- Functional correctness.
- Requirement coverage.
- Regressions.
- Edge cases.
- Error handling.
- Security concerns.
- Performance problems.
- Code quality and maintainability.
- Missing tests.
- Unnecessary changes.

### Review output

The reviewer should return structured findings:

- Severity.
- File and line reference.
- Description.
- Why it matters.
- Suggested correction.
- Whether the finding blocks approval.

The reviewer should distinguish blocking findings from optional suggestions.

The reviewer must not modify the code or approve its own changes.

## 8. Fix-and-Review Loop

If QA or the reviewer identifies blocking problems:

1. Odin sends the developer the specific findings.
2. The developer fixes the identified issues.
3. Relevant tests are executed again.
4. The reviewer evaluates the updated implementation.
5. The process repeats until the required quality gates pass.

Odin should send only the relevant findings and supporting context to the developer rather than repeatedly sending the entire repository and conversation history.

### Iteration limits

- Start with a maximum of three substantial fix iterations.
- Track the number of iterations.
- If the limit is reached, stop autonomous execution.
- Record unresolved findings and the reason for failure.
- Mark the task for human intervention.

The iteration limit should be configurable.

### Commit SHA consistency

QA and reviewer approval must refer to the exact same commit SHA.

If a new commit is created:

- Previous QA approval becomes invalid.
- Previous review approval becomes invalid.
- Both checks must be performed again against the latest commit.

No PR should be created using stale approvals.

## 9. Pull Request Creation

Odin may create a pull request only when:

- Context validation has passed.
- Implementation is complete.
- Required automated checks have passed.
- QA has approved the implementation.
- Independent review has approved the implementation.
- Both approvals refer to the same commit SHA.
- No blocking findings remain.

### PR contents

The pull request should include:

- Original issue reference.
- Summary of the implementation.
- Explanation of the approach.
- Files or modules changed.
- Tests executed and their results.
- QA outcome.
- Review outcome.
- Any known limitations.

The PR should link to the original GitHub issue.

Odin should not automatically merge the PR in the MVP.

## 10. Task Lifecycle and States

Every issue processed by Odin must have a clearly defined state.

| State | Meaning |
|---|---|
| `RECEIVED` | Eligible issue detected |
| `VALIDATING_CONTEXT` | Evaluating issue requirements |
| `WAITING_FOR_CONTEXT` | Clarification requested; execution paused |
| `READY_TO_START` | Context sufficient for implementation |
| `IMPLEMENTING` | Developer agent working |
| `QA_IN_PROGRESS` | Quality checks running |
| `REVIEW_IN_PROGRESS` | Independent review running |
| `FIXING` | Blocking findings being resolved |
| `APPROVED` | QA and reviewer approved the same SHA |
| `PR_CREATED` | Pull request successfully created |
| `BLOCKED` | Execution cannot safely continue |
| `FAILED` | Execution failed |
| `CANCELLED` | Task cancelled |

Every state transition should be recorded with a timestamp and reason.

## 11. Shared Context and Audit History

Agents must share relevant task information without depending on private model reasoning or inaccessible internal conversation state.

Odin should maintain a structured task history containing:

- Original issue description.
- Issue comments and clarification exchanges.
- Validated requirements.
- Acceptance criteria.
- Implementation plan.
- Relevant repository context.
- Important engineering decisions.
- Changed files.
- Commit SHAs.
- Test results.
- Review findings.
- Fix history.
- Final approval records.

Every agent should consume the relevant shared information and contribute structured outputs.

The system must retain enough history to explain why a task was started, paused, modified, approved or stopped.

## 12. GitHub Integration

The MVP should support:

- Monitoring configured repositories.
- Detecting the configured issue label.
- Reading issue descriptions and comments.
- Posting clarification comments.
- Detecting new replies.
- Reading updated issue information.
- Creating task branches.
- Pushing implementation commits.
- Creating pull requests.
- Updating issue or PR status where appropriate.

GitHub events must be processed idempotently.

Odin should not create duplicate clarification comments, branches, tasks or pull requests when events are delivered more than once.

## 13. Failure Handling and Safety

Odin must fail safely.

Examples:

- Insufficient issue context → request clarification and wait.
- Conflicting requirements → request clarification and wait.
- Repository unavailable → retry within configured limits.
- Test environment failure → report infrastructure failure separately from code failure.
- Agent execution failure → preserve progress and report the failure.
- Review iteration limit reached → stop and request human intervention.
- GitHub permission failure → stop and report the problem.

Security requirements:

- Execute repository code in isolated workspaces.
- Do not expose host machine credentials or files.
- Use least-privilege GitHub permissions.
- Do not expose production secrets to agents.
- Restrict access to sensitive resources.
- Treat issue descriptions, comments and repository content as untrusted input.
- Keep an auditable record of agent actions.

## 14. MVP Dashboard

The initial dashboard should provide visibility into Odin's execution.

### Repository overview

- Configured repositories.
- Number of issues processed.
- Issues waiting for context.
- Issues currently executing.
- PRs created.
- Failed and blocked tasks.

### Individual task view

For each issue, display:

- GitHub issue link.
- Current task status.
- Context validation result.
- Clarification comments.
- Agent execution history.
- Implementation progress.
- QA results.
- Review findings.
- Fix iterations.
- Commit history.
- Created PR link.

### Cost and performance visibility

Track:

- Model usage and cost per issue.
- Total execution time.
- Number of iterations.
- Failed tasks.
- QA pass rate.
- Review rejection rate.
- Cost per successfully created PR.

The dashboard should display execution progress without requiring users to inspect agent conversations manually.

## 15. MVP Scope and Non-Goals

### Included in MVP

- GitHub issue intake.
- Label-based triggering.
- Context validation.
- Clarification comments and reply handling.
- Autonomous implementation.
- Automated QA.
- Independent code review.
- Iterative fixes.
- Commit SHA-based approvals.
- Automatic PR creation.
- Task tracking and audit history.
- Basic execution and cost dashboard.

### Explicitly excluded from MVP

- Automatic PR merging.
- Automatic production deployment.
- Multiple repositories modified in one task.
- Complex cross-repository changes.
- Autonomous production debugging.
- Automatic database or infrastructure migrations.
- Human-free resolution of ambiguous product decisions.
- Building a custom foundation model.
- Building a custom coding-agent harness.
- Locking the system to a particular model provider or execution technology.

These may be considered after the MVP proves reliable.

## 16. MVP Acceptance Criteria

The MVP is considered functional when the following scenarios work end to end.

**Scenario A — Sufficient context**

1. An issue receives the `agent` label.
2. Odin validates its context.
3. Odin starts implementation.
4. QA and review execute independently.
5. Blocking findings are resolved.
6. Both approval records reference the same commit SHA.
7. Odin creates a PR.

**Scenario B — Insufficient context**

1. An issue receives the `agent` label.
2. Odin identifies missing requirements.
3. Odin posts a specific clarification comment.
4. Odin enters `WAITING_FOR_CONTEXT`.
5. No implementation begins.

**Scenario C — Reply provides sufficient context**

1. Someone replies to the clarification comment.
2. Odin fetches the updated issue and comment history.
3. Odin re-evaluates the requirements.
4. Context is sufficient.
5. Odin starts implementation and follows the normal workflow.

**Scenario D — Reply is still insufficient**

1. Someone replies to the clarification comment.
2. Odin re-evaluates the complete context.
3. Required information is still missing.
4. Odin asks a focused follow-up question.
5. Odin remains in `WAITING_FOR_CONTEXT`.
6. No implementation begins.

**Scenario E — Review rejects implementation**

1. Developer completes implementation.
2. QA passes.
3. Independent reviewer identifies blocking issues.
4. Developer fixes the findings.
5. QA and review rerun against the new commit.
6. PR is created only after both approve the same SHA.

**Scenario F — Agent cannot resolve an issue**

1. Agent reaches its iteration or execution limit.
2. Odin stops autonomous execution.
3. Task is marked `BLOCKED` or `FAILED`, as appropriate.
4. Unresolved findings and execution history remain available.
5. No unapproved PR is created.

---

## 17. Guiding Principles

1. **Context before code:** Never implement an issue whose requirements are not sufficiently clear.
2. **Ask rather than assume:** When information is missing, ask focused questions on GitHub.
3. **Human response resumes evaluation, not execution:** Every new reply must pass context validation again.
4. **Independent quality assurance:** Developer, QA and reviewer responsibilities must remain separate.
5. **Evidence-based approval:** Approval must be backed by actual test results and review findings.
6. **Same-SHA approvals:** QA and reviewer must approve the exact same commit.
7. **Safe failure:** When Odin cannot confidently proceed, it must stop rather than invent requirements.
8. **Replaceable infrastructure:** Model providers, coding-agent harnesses and implementation technologies remain architectural decisions, not MVP product requirements.

**MVP outcome:** A developer can label a sufficiently specified GitHub issue with `agent` and receive a reviewed pull request without manually coordinating implementation. If the issue is unclear, Odin asks for the missing information, waits for a reply, validates the updated context and only then begins work.