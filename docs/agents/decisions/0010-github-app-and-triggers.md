# 0010. Odin acts as a GitHub App, triggered by the label or `/odin`

- Status: Accepted (App auth implemented; `/odin` trigger pending)
- Date: 2026-12-02 (product decision by project owner)

## Context
Odin needs a GitHub identity to read issues, comment, push branches and open PRs. A personal access token would make all of Odin's actions appear as the token owner. Users also want to call Odin from a comment, not only by applying a label.

## Decision
1. **Identity: a private GitHub App**, `super-coder-odin` (App ID `6026421`, owner `Mr-siddique`). It acts as `super-coder-odin[bot]`. Odin signs a short-lived JWT with the App's private key and exchanges it for a one-hour installation token per repository. No long-lived personal token is used.
   - Permissions: Contents, Issues and Pull requests read/write; Metadata read. (Statuses read/write is currently enabled but not used yet.)
   - Events: `issues`, `issue_comment`.
   - Install only on repositories Odin should work on.
2. **Two triggers**, both subject to the trusted-commenter rule (ADR-0007):
   - the repository's trigger label (default `agent`);
   - a comment containing the slash command **`/odin`** (for example `/odin fix the cart count`).
3. **Not `@odin`:** `odin` and `odin-bot` are real GitHub users. An `@odin` mention would notify a stranger, and GitHub does not allow an App name that matches an existing account.

## Configuration (`.env`, never committed)
`ODIN_GITHUB_APP_ID`, `ODIN_GITHUB_APP_CLIENT_ID`, `ODIN_GITHUB_APP_PRIVATE_KEY_PATH` (`.secrets/github-app.pem`, git-ignored, chmod 600), `ODIN_GITHUB_WEBHOOK_SECRET`, `ODIN_GITHUB_BOT_LOGIN=super-coder-odin[bot]`. In development, webhooks go to a smee.io channel that is forwarded to localhost.

## Code changes needed
- [x] Replace `ODIN_GITHUB_TOKEN` auth in `github/client.py` with App JWT → installation-token auth (`github/app_auth.py`). The installation ID comes from each webhook payload's `installation.id` and is stored on `Repository.installation_id`.
  Decided token-caching, retry and error behaviour is listed in the `github/app_auth.py` module docstring.
- [x] `ODIN_GITHUB_BOT_LOGIN` defaults to empty (`odin-bot` is a real user); empty matches nobody. Self-detection needs no configuration: a comment is Odin's own if `performed_via_github_app.id` equals `ODIN_GITHUB_APP_ID`, the login matches the bot login, or the body has `CLARIFICATION_MARKER`.
- [ ] Add the `/odin` command to `handle_issue_comment_created`. It creates the task if none is active, using the same trust rule.
- [x] Remove `ODIN_GITHUB_TOKEN` from config and `.env.example`. (Remove it from your local `.env` too; it is ignored now.)

## Consequences
- PRs come from the bot, so humans can review and approve them.
- The private key is the main secret. If it leaks, generate a new key under Credentials → Key pairs, then delete the old one.
