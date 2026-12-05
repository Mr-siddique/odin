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

Register a repository:

```bash
curl -X POST localhost:8000/api/repositories \
  -H "Authorization: Bearer $ODIN_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"full_name": "owner/repo", "trigger_label": "agent"}'
```

Then point a GitHub webhook at `POST /webhooks/github`. Use content type `application/json`, the same secret as `ODIN_GITHUB_WEBHOOK_SECRET`, and subscribe to the **Issues** and **Issue comments** events.

The GitHub App needs these repository permissions: **Issues: write** (comments), **Contents: write** (pushing `odin/issue-<n>`), **Pull requests: write** (opening the PR) and **Metadata: read**. Odin opens the PR ready for review once QA and the reviewer approve the same commit and its own final run of the checks passes. It never merges.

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
