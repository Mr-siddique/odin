# 0010. Odin acts as a GitHub App, triggered by the label or `/odin`

- Status: Accepted (implemented)
- Date: 2026-12-02 (product decision by project owner)

## Context
Odin needs a GitHub identity to read issues, comment, push branches and open PRs. A personal access token would make all of Odin's actions appear as the token owner. Users also want to call Odin from a comment, not only by applying a label.

## Decision
1. **Identity: a private GitHub App owned by the operator.** Odin acts as `<app-slug>[bot]`. Odin signs a short-lived JWT with the App's private key and exchanges it for a one-hour installation token per repository. No long-lived personal token is used.
   - Permissions: Contents, Issues and Pull requests read/write; Metadata read.
   - Events: `issues`, `issue_comment`.
   - Install only on repositories Odin should work on. **Amended by decision 32 (ADR-0022):** the installation is now the allowlist. The first trigger (the default label, or an insider's `/odin`) from an installed repository with no row registers it; edits, other labels and plain comments never do. Rows follow renames and transfers by GitHub repository id. The App must stay private ("Only on this account"). `ODIN_AUTO_REGISTER_REPOS=false` restores explicit registration; `ODIN_AUTO_REGISTER_OWNERS` limits it to listed owners.
2. **Two triggers.** Both need an insider: applying a label needs triage access on GitHub, and `/odin` needs `author_association` in `ODIN_TRUSTED_AUTHOR_ASSOCIATIONS` (OWNER/MEMBER/COLLABORATOR). Being the issue author is **not** enough to start work, because on a public repo anyone can open an issue and runs cost money (owner decision, 2026-12-02). Issue authors can still answer Odin's questions on a running task (ADR-0007).
   - **Issue templates and forms** apply their labels on behalf of whoever opens the issue. A `labeled` event whose sender is the issue author, where the author is not an insider, is therefore ignored (`intake.label_ignored_untrusted_template`). A missing `issue.author_association` counts as `NONE` (fail closed). Avoid putting the trigger label in templates anyway.
   - Outsiders never reach the `/odin` parser: open-issue and insider checks run first.
   - the repository's trigger label (default `agent`);
   - a comment with a line starting with the slash command **`/odin`** (for example `/odin fix the cart count`). `domain/commands.has_odin_command` follows GitHub rendering: `/odin` inside code (fenced or indented), quotes (including lazy continuation lines) or HTML comments does not count. Only `issue_comment.created` triggers; editing a comment to add `/odin` does nothing, by design.
3. **Not `@odin`:** `odin` and `odin-bot` are real GitHub users. An `@odin` mention would notify a stranger, and GitHub does not allow an App name that matches an existing account.
4. **Re-triggering** (label or `/odin`) when no task is active looks at the issue's latest task:
   - `BLOCKED`: the same task resumes (`BLOCKED → VALIDATING_CONTEXT`, event `intake.unblocked`).
   - `PR_CREATED`: nothing starts (event `intake.trigger_ignored_pr_open`). Follow-ups belong on the PR.
   - `FAILED`, `CANCELLED` or none: a fresh task.
   - If an active task exists, `/odin` is an ordinary reply on it.
   - Unblocking does not reset `fix_iterations` (memory.md product decision 12).

## Configuration (`.env`, never committed)
`ODIN_GITHUB_APP_ID`, `ODIN_GITHUB_APP_CLIENT_ID`, `ODIN_GITHUB_APP_PRIVATE_KEY_PATH` (`.secrets/github-app.pem`, git-ignored, chmod 600), `ODIN_GITHUB_WEBHOOK_SECRET`, `ODIN_GITHUB_BOT_LOGIN=<app-slug>[bot]`. In development, webhooks first went to a smee.io channel forwarded to localhost. Either a smee.io channel or a tunnel such as `cloudflared tunnel --url http://127.0.0.1:8000` works; real deployments need a stable public HTTPS URL (README, Getting started).

## Code changes needed
- [x] Replace `ODIN_GITHUB_TOKEN` auth in `github/client.py` with App JWT → installation-token auth (`github/app_auth.py`). The installation ID comes from each webhook payload's `installation.id` and is stored on `Repository.installation_id`.
  Decided token-caching, retry and error behaviour is listed in the `github/app_auth.py` module docstring.
- [x] `ODIN_GITHUB_BOT_LOGIN` defaults to empty (`odin-bot` is a real user); empty matches nobody. Self-detection needs no configuration: a comment is Odin's own if `performed_via_github_app.id` equals `ODIN_GITHUB_APP_ID`, the login matches the bot login, or the body has `CLARIFICATION_MARKER`.
- [x] Add the `/odin` command to `handle_issue_comment_created` (insiders only; re-trigger rules above).
- [x] Remove `ODIN_GITHUB_TOKEN` from config and `.env.example`. (Remove it from your local `.env` too; it is ignored now.)

## Consequences
- PRs come from the bot, so humans can review and approve them.
- The private key is the main secret. If it leaks, generate a new key under Credentials → Key pairs, then delete the old one.
