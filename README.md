# Odin

Odin is an autonomous GitHub issue-to-PR engineering system. Label an issue `agent`. Odin checks the issue has enough context, and asks focused questions on the issue if it doesn't. Once the context is sufficient, it implements the change, runs QA and an independent review, and opens a PR. The PR is opened only when QA and the reviewer have approved the same commit.

- Product spec: [project.md](project.md)
- Contributor and agent guide: [CLAUDE.md](CLAUDE.md)
- Guardrails: [docs/agents/guardrails.md](docs/agents/guardrails.md)
- Status and open questions: [docs/agents/memory.md](docs/agents/memory.md)
- Design decisions: [docs/agents/decisions/](docs/agents/decisions/)

## Quickstart

```bash
uv sync
cp .env.example .env            # fill in tokens and secrets
docker compose up -d postgres
uv run alembic upgrade head
uv run odin                     # http://127.0.0.1:8000/docs (ODIN_API_HOST / ODIN_API_PORT)
```

Then point the GitHub App's webhook at `POST /webhooks/github`. Use content type `application/json`, the same secret as `ODIN_GITHUB_WEBHOOK_SECRET`, and subscribe to the **Issues** and **Issue comments** events.

The GitHub App needs these repository permissions: **Issues: write** (comments), **Contents: write** (pushing `odin/issue-<n>`), **Pull requests: write** (opening the PR) and **Metadata: read**. Odin opens the PR ready for review once QA and the reviewer approve the same commit and its own final run of the checks passes. It never merges.

### Enabling a repository

Install the GitHub App on the repository and add the trigger label (`agent`, `ODIN_DEFAULT_TRIGGER_LABEL`) to an issue, or have a repository insider comment `/odin`. That is all: the first trigger registers the repository with the defaults and starts the task in the same webhook delivery (decision 32, [ADR-0022](docs/agents/decisions/0022-auto-register-repositories.md)). If the repository isn't prepared yet (next section), Odin comments on the issue with what to add and blocks the task.

- Only the App's own webhook registers repositories: its deliveries name the installation, a repository-level webhook's don't.
- Only the default label registers; a repository you pre-register with another label uses that label.
- A renamed or transferred repository keeps its row, settings and tasks: Odin matches GitHub's repository id and updates the stored name. Names are compared ignoring case.
- `ODIN_AUTO_REGISTER_OWNERS` (optional, a JSON list such as `["acme"]`) limits auto-registration to repositories of those owners.

> [!WARNING]
> **Every repository the App is installed on can start Odin** and spend its budget.
> - **Keep the App private.** In the App's settings, "Where can this GitHub App be installed?" must be **Only on this account**. A public App can be installed by any GitHub user, who could then start Odin on your budget.
> - When you install the App, choose **Only select repositories** and pick the ones you want.
> - **Don't auto-apply the trigger label** with a GitHub Action, bot or automation. Odin ignores a label that an issue template applies for an outsider, but a label applied by an automation looks like an insider's and starts a run for any issue, including ones outsiders wrote.
> - To require explicit registration instead, set `ODIN_AUTO_REGISTER_REPOS=false`: Odin then acts only on repositories added through the API below.

**Upgrading from an earlier version:** auto-registration is on by default. If your App is installed on **All repositories**, narrow the installation to the repositories you want, or set `ODIN_AUTO_REGISTER_REPOS=false`, before you upgrade. Migration `0008` adds `repositories.github_repo_id`; existing rows get it from their next webhook. A repository renamed before that is not recognised: its next trigger registers it again as a new row under the new name (the old row and its tasks stay behind). If that matters, switch the new row off with `PATCH /api/repositories/{id}` and `{"enabled": false}`.

The repository API is optional. Use it to pre-register a repository, to change its settings (trigger label, budget, checks, fix rounds), or to switch it off with `"enabled": false`. A repository that is switched off stays off; a new label never re-enables it.

```bash
# Optional: pre-register with overrides (fields left out take the ODIN_* defaults)
curl -X POST localhost:8000/api/repositories \
  -H "Authorization: Bearer $ODIN_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"full_name": "owner/repo", "budget_usd": 3}'
# Optional: switch a repository off (its id is in GET /api/repositories)
curl -X PATCH localhost:8000/api/repositories/1 \
  -H "Authorization: Bearer $ODIN_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

### Prepare the target repository

Odin starts work only when the repository's **default branch** has:

- **An agent guide:** `CLAUDE.md`, `AGENTS.md`, `AGENT.md` or `.claude/CLAUDE.md`: a regular file (not a symlink) of at least 200 bytes. It describes the layout, conventions and checks.
- **`.odin/Dockerfile`:** the sandbox image. Odin builds it with only `.odin/` as the build context. It must be Linux, have `git`, and work as an arbitrary non-root user.
- **`.odin/checks.toml`:** the commands Odin runs on every commit, without ever starting the app:

  ```toml
  install = "uv sync --frozen"      # optional

  [checks]
  tests = "uv run pytest -q"
  lint = "uv run ruff check ."
  ```

**Upgrading from an earlier version:** migration `0007` drops the per-repository `sandbox_image`, `install_command` and `test_command` overrides (their values are lost), and every repository needs `.odin/Dockerfile` and `.odin/checks.toml` on its default branch before its next task.

Rules Odin enforces ([ADR-0021](docs/agents/decisions/0021-repo-declared-sandbox.md)):

- Odin reads both files **only from the default branch**, never from its working branch, so its agents can't change their own environment or checks. The image is rebuilt when anything under `.odin/` changes and reused otherwise.
- **The image:** Linux (glibc or musl), with `sh`, coreutils and `git`. Odin runs it as uid/gid 1000 (`ODIN_SANDBOX_UID`/`GID`; the user need not exist in `/etc/passwd`) with `HOME=/home/odin`, the repository at `/workspace` and `CI=true`, and replaces `ENTRYPOINT`/`CMD`. Install toolchains system-wide. `.odin/` may hold only regular files (at most 1000, 50 MiB in all). Builds get no secrets or build args.
- **`checks.toml`:** only `install` (optional string) and a `[checks]` table of 1 to 20 `name = "command"` entries. Names use letters, digits, `.`, `_` and `-` (at most 64, starting with a letter or digit, not `install`). Each command is at most 4000 characters. Unknown keys are refused.
- **Never run the app.** List only checks that finish without starting it: unit tests, lint, format and type checks, builds. No servers, emulators, simulators or browsers. iOS/Xcode builds need macOS and can't run in the Linux sandbox, so list only Linux-capable checks (SwiftLint, shared Kotlin/JS code).
- Per-repository `checks` set by an operator through `/api/repositories` override the file's `[checks]`; the install command always comes from the file.

The quickest way to create them is the setup script. Run it inside the target repository; it needs Claude Code and Docker:

```bash
cd /path/to/target-repo
sh /path/to/odin/prompts/setup-target-repo.sh
```

The agent studies the repository and writes the three files. It then loops until a verifier passes: the verifier checks the files with Odin's rules, builds the image, and runs the install and every check as Odin will. Progress is kept in `.git/odin-setup/` (never committed), so running the script again resumes an unfinished setup. When it reports READY, review the files and commit them to the default branch. You can run the verifier yourself at any time with `sh /path/to/odin/prompts/verify-target-repo.sh`.

The files are in [prompts/](prompts/): `setup-target-repo.md` is the prompt (usable with any coding agent), `verify-target-repo.sh` is the verifier, and `setup-target-repo.sh` is the launcher. If a file is missing or invalid when an issue is labelled, Odin comments on the issue with what to fix and blocks the task. Re-add the label once it's fixed.

### Before you enable Odin on a repository: keep CI secrets away from `odin/**`

Odin's developer agent pushes its work to the branch `odin/issue-<n>` **in the same repository** (decision 21). The agent writes code that your CI may run (test scripts, build files, package manifests), and an issue could be written to steer it (prompt injection). Odin limits this: only repository insiders can trigger it, hidden HTML comments in issues are never shown to the agent, and pushes that change `.github/workflows/` are refused and stop the task. The remaining risk is yours to manage:

- **Do not expose secrets to workflows running on `odin/**` branches.** Put secrets behind [environment protection rules](https://docs.github.com/actions/deployment/targeting-different-environments/using-environments-for-deployment) that exclude `odin/**`, or add `branches-ignore: ['odin/**']` to the `push` trigger of every workflow that uses secrets.
- Do not grant Odin's GitHub App the **Workflows** permission unless you want it to be able to change workflow files.

Pushing to a fork instead is future scope (ADR-0017).

### Running workers

- **Claude Code runs only when someone adds the trigger label** (decisions 22 and 23). Odin never re-runs it by itself: a failed or interrupted run, and an issue edit, end in a comment and `BLOCKED`; re-adding the label resumes from the branch `odin/issue-<n>`.
- **Pushes are retried in place.** A finished run's branch is pushed right away by the worker that ran it, retried there for network or GitHub trouble (`ODIN_DEVELOPER_PUSH_ATTEMPTS`, `ODIN_DEVELOPER_PUSH_RETRY_SECONDS`); no shared volume is needed between workers. If the push still fails, the task is blocked with a comment.
- **Drain workers between runs.** Stopping a worker mid-run ends that run for good (the task is blocked with an "interrupted" comment). A push in progress is finished before the worker stops.

## Development

```bash
uv run pytest -q
uv run pytest -q -m "docker or online"   # sandbox integration tests: need Docker (and internet)
uv run ruff check . && uv run ruff format . && uv run mypy src
```

## Layout

```
src/odin/
  domain/        pure logic: state machine, PR gate
  db/            SQLAlchemy models, session
  services/      task transitions + audit, webhook intake
  orchestrator/  workflow steps (context validation, developer, QA, review, PR)
  agents/        agent role Protocols + structured I/O models
  github/        REST client, webhook signature
  api/           FastAPI routes (webhooks, dashboard API)
migrations/      Alembic
docs/agents/     guardrails, memory, decision records
prompts/         target-repo setup: prompt, verifier, launcher (run in the user's own repository)
```
