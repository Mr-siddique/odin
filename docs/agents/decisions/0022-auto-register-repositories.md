# 0022. Repositories register themselves on their first trigger webhook

- Status: Accepted (chunk 11, fix round after QA-11 and the senior review). Amends [ADR-0010](0010-github-app-and-triggers.md) (the App's installation is the allowlist). [ADR-0003](0003-idempotent-intake.md) is unchanged: dedup and the active-task index still apply.
- Date: 2026-12-06

## Context
Product decision 32 (memory.md). Until now a repository had to be registered with `POST /api/repositories` (API token) before Odin acted on it; webhooks from any other repository were ignored without a word. The owner found that step unnecessary: "if web hook arrives it should take on action or post relevent comment". The operator already chooses where Odin may work by installing the GitHub App on repositories. A webhook that passes signature verification and names an `installation.id` was sent by GitHub for a repository the App is installed on.

## Decision

### Triggers that register
Two triggers, the same two that start a task (ADR-0010), and nothing else:
- `issues` / `labeled` with the label `ODIN_DEFAULT_TRIGGER_LABEL` (default `agent`, validated like the API's `trigger_label`: 1-50 printable characters), in `handle_issue_labeled`;
- `issue_comment` / `created` with an insider's `/odin` (`can_start_task` on the comment's `author_association`, then `has_odin_command`), in `handle_issue_comment_created`. Lead decision in the fix round, resolving open question 16: the owner's "if web hook arrives it should take on action" covers the command too.

Both go through `intake._register_repository`, and only when **all** of these hold:
- `ODIN_AUTO_REGISTER_REPOS` is true (default);
- `installation.id` is a positive int, not a bool (`domain/repos.github_id`, the same check `_remember_installation` uses);
- `repository.full_name` is a plain `owner/repo` (`domain/repos.is_plain_full_name`, also used by `github_clone_source` and `RepositoryIn`);
- the owner is allowed by `ODIN_AUTO_REGISTER_OWNERS` (optional JSON list of owner logins, compared ignoring case; empty = any owner; `domain/repos.owner_allowed`). Defence in depth for operators who want it.
- no row exists for the repository (see "Lookup"), enabled or not.

`issues.edited`, other labels, comments without `/odin`, an outsider's `/odin` and deliveries without an installation keep the "repository not configured → ignored" behaviour.

### After the trust checks, only when a task would start
The row is inserted **after** the handler's existing checks (label: open issue, not a PR, the issue-template rule of ADR-0010; command: open issue, insider, `/odin` present), right before the task is looked up and created. A brand-new repository has no tasks, so from there the trigger always creates one (or joins a concurrent delivery's). A delivery the checks ignore leaves no row behind. Registering earlier would be harmless (the App is installed there) but would leave rows for deliveries that start nothing, and the audit event would have no task to attach to.

### Lookup: GitHub id first, then name ignoring case
Rows used to be keyed only by the mutable `full_name`. After a rename or transfer the next trigger would register a second row: a second active task on the same issue (`uq_tasks_active_issue` is per `repository_id`), both pushing `odin/issue-<n>`, and a disabled repository switched back on. Migration `0008` adds `repositories.github_repo_id` (BigInteger, nullable, unique index `uq_repositories_github_repo_id`), set on insert and backfilled from `payload.repository.id` (strict `github_id`).

`intake.lookup_repo`, used for every delivery (`record_installation` in the route, `_resolve` for direct callers, and again inside `_register_repository`):
1. **The id matches a row.** If the name is the same: that row. Otherwise GitHub renamed or transferred the repository: if no other row holds the new name (ignoring case), the row takes it (`intake.repo_renamed`, old/new) and the delivery continues with it. If another row holds the new name, nothing is renamed or inserted and the delivery is ignored (`intake.repo_rename_conflict`). Enabled and disabled rows alike: a disabled row follows the rename and stays disabled and ignored. The id never auto-registers a second row.
2. **Else the name matches a row, ignoring case** (`func.lower`; an exact-case match first). A row recording a *different* id belongs to another repository that once had this name: ignored (`intake.repo_id_mismatch`). A row without an id gets the payload's (`intake.repo_id_backfilled`; step 1 found no row with that id, so the unique index can't collide), disabled rows too, so a later rename of a disabled repository is recognised.
3. **Else no row.** Only then may a trigger register.

Edits and comments use the same lookup, so after a rename they still reach the running task.

### The new row
Same defaults as `POST /api/repositories` with no overrides: `full_name`, `github_repo_id` and `installation_id` from the payload, `enabled=True`, `trigger_label=ODIN_DEFAULT_TRIGGER_LABEL`, `max_fix_iterations=ODIN_DEFAULT_MAX_FIX_ITERATIONS`, `budget_usd=None`, `checks={}`. `default_branch` is the payload's `repository.default_branch` when `domain/repos.is_valid_branch_name` accepts it (the check `sandbox.clone` applies before using it, now shared), otherwise the column default (`main`). Then the delivery continues as usual: task creation, and later the readiness gate (ADR-0015, decision 31), which comments on the issue with the missing files and blocks. That comment is the "relevant comment" the owner asked for.

### Concurrency
`_register_repository` first runs the lookup (no insert when a row exists: no wasted insert). Two first deliveries for the same repository (two issues labelled at once) can both pass it. The insert is `INSERT ... ON CONFLICT DO NOTHING RETURNING id` (SQLAlchemy's Postgres and SQLite dialect inserts; no conflict target, so both unique keys, `full_name` and `github_repo_id`, count). On Postgres the second insert waits for the first transaction; after it commits the insert does nothing, and a second lookup (a new statement under READ COMMITTED) finds the committed row. Both deliveries continue with the single row; the task race is then the existing `uq_tasks_active_issue` handling. If the row found has another trigger label (pre-registered concurrently through the API), a label delivery is ignored (`intake.repo_not_configured`, `reason=label_mismatch`). Tests: `test_decision_32_pg_overlapping_first_deliveries_one_row_no_error` (needs `ODIN_TEST_POSTGRES_URL`), `test_decision_32_row_committed_by_concurrent_delivery_is_reused`, `test_decision_32_row_registered_concurrently_with_another_label_is_not_triggered`.

### Existing disabled repositories
No insert; the delivery is ignored (`intake.repo_not_configured`, `reason=disabled`). Auto-registration never re-enables a row. The only writes to an existing row are the rename and the id backfill above, and `installation_id` for enabled rows (unchanged, ADR-0010).

### Audit
Structured log `intake.repo_auto_registered` (repo, installation_id, github_repo_id, repository_id), and a `TaskEvent` `intake.repo_auto_registered` (`repo`, `installation_id`, `github_repo_id`, `trigger_label`, `trigger` = `label` or `command`) on the task the same delivery created. No new table: the task's event history is the natural per-task audit place, and the row's own `created_at` dates the registration.

### API
`POST/PATCH/GET /api/repositories` stay as the optional way to pre-register or override (trigger label, budget, checks, fix rounds). Changes:
- `RepositoryIn.trigger_label` defaults to `ODIN_DEFAULT_TRIGGER_LABEL` instead of a hard-coded `agent`.
- `RepositoryIn` validates `full_name` (`is_plain_full_name`) and `default_branch` (`is_valid_branch_name`).
- `POST` for a repository that already has a row (same name ignoring case, or the unique index at commit) returns **409** "repository already registered (id N); use PATCH /api/repositories/N" instead of a 500.
- `enabled` is accepted by `POST` (default true) and `PATCH` (non-null). Before this the API had no way to switch a repository off, which auto-registration makes necessary (deleting a row would just let the next trigger register it again).

### Operator guidance (README, `.env.example`)
- The App must stay **private** ("Where can this GitHub App be installed?" → "Only on this account"). A public App can be installed by any GitHub user on their own repositories, and every installation can start Odin on the operator's budget.
- Install it on "Only select repositories".
- Don't auto-apply the trigger label with an Action, bot or automation: the template rule (ADR-0010) only recognises a label the issue author applied, so an automation's label looks like an insider's and starts a run on any issue, including outsiders' issues.
- **Upgrade note:** auto-registration is on by default. A deployment whose App is installed on "All repositories" should narrow the installation or set `ODIN_AUTO_REGISTER_REPOS=false` before upgrading.

## Alternatives considered
- **Register in `record_installation`, for any signed delivery.** Rejected: an edit, a plain comment or any label would create rows; registration is limited to the two triggers.
- **Ask GitHub which repositories the installation covers** (installation API at startup or per delivery, or `installation_repositories` events) as the allowlist. Rejected (reviewer): a network call in the webhook path (G4 keeps handlers to recording facts), and the signed delivery already proves the installation covers the repository. `ODIN_AUTO_REGISTER_OWNERS` is the cheap extra filter.
- **Register before the trust checks.** Possible and harmless, but leaves rows for deliveries that start nothing; see above.
- **Treat a rename as a new repository** (the first version). Rejected after QA: duplicate tasks on one issue, and a disabled repository comes back on.
- **Savepoint plus re-select.** Works, but ON CONFLICT avoids an exception path on the two databases Odin supports (Postgres; SQLite in tests), so no other-dialect fallback was written.

## Consequences
- **"Insiders only" means insiders of whichever repository has the App installed**, not of the operator's organisation: the label needs triage access and `/odin` an OWNER/MEMBER/COLLABORATOR association *on that repository*. With "All repositories", or a public App, that is a much larger group than the operator may intend; hence the guidance above.
- The webhook secret remains the only proof of origin, as before: anyone holding it could forge a first delivery for any `owner/repo`. The row alone grants nothing; GitHub calls still need the App installed on that repository.
- Uninstalling the App from a repository does not disable its row (no `installation_repositories` handler); webhooks simply stop arriving. A row left behind is inert.
- The route's `record_installation` still logs `intake.repo_not_configured` for the first delivery before the handler registers the repository.
- Migration `0008` (nullable column + unique index, no backfill in SQL).

### Residuals (accepted, not built)
- **F2:** a legacy row (registered before `0008`) whose repository is renamed before any webhook backfilled its id is not recognised: the next trigger registers a new row under the new name, and the old row keeps its tasks.
- **F3:** a `POST /api/repositories` and a first webhook racing with different casing of the same name can create two rows (`full_name` is unique case-sensitively; there is no unique index on `lower(full_name)`). The webhook side then matches the exact-case row first.
- **F5:** `default_branch` can't be patched through the API. A later fix adds it to `RepositoryPatch`, validated with `is_valid_branch_name`; it is never refreshed automatically from payloads.
- **F6:** a repository switched off (`enabled=false`) only stops new triggers and replies; its active tasks run to completion and still get clarification reminders (ADR-0009).
- **R4:** the `assert candidate is not None` in the handlers stays (it documents an invariant the code above guarantees).
