# Operating Odin

Details for operators. Start with the [README](../README.md) (setup) and [SECURITY.md](../SECURITY.md) (threat model and operator responsibilities).

## Enabling a repository

Install the GitHub App on the repository and add the trigger label (`agent`, `ODIN_DEFAULT_TRIGGER_LABEL`) to an issue, or have a repository insider comment `/odin`. That is all: the first trigger registers the repository with the defaults and starts the task in the same webhook delivery ([ADR-0022](agents/decisions/0022-auto-register-repositories.md)). If the repository isn't prepared yet ([below](#prepare-the-target-repository)), Odin comments on the issue with what to add and blocks the task.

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

## Prepare the target repository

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

Rules Odin enforces ([ADR-0021](agents/decisions/0021-repo-declared-sandbox.md)):

- Odin reads both files **only from the default branch**, never from its working branch, so its agents can't change their own environment or checks. The image is rebuilt when anything under `.odin/` changes and reused otherwise.
- **The image:** Linux (glibc or musl), with `sh`, coreutils and `git`. Odin runs it as uid/gid 1000 (`ODIN_SANDBOX_UID`/`GID`; the user need not exist in `/etc/passwd`) with `HOME=/home/odin`, the repository at `/workspace` and `CI=true`, and replaces `ENTRYPOINT`/`CMD`. Install toolchains system-wide. `.odin/` may hold only regular files (at most 1000, 50 MiB in all). Builds get no secrets or build args.
- **`checks.toml`:** only `install` (optional string) and a `[checks]` table of 1 to 20 `name = "command"` entries. Names use letters, digits, `.`, `_` and `-` (at most 64, starting with a letter or digit, not `install`). Each command is at most 4000 characters. Unknown keys are refused.
- **Never run the app.** List only checks that finish without starting it: unit tests, lint, format and type checks, builds. No servers, emulators, simulators or browsers. iOS/Xcode builds need macOS and can't run in the Linux sandbox, so list only Linux-capable checks (SwiftLint, shared Kotlin/JS code).
- **`.odin/` is trusted code.** Odin builds the image on the host's Docker daemon with ordinary networking (not through the sandbox proxy), with your Docker credentials and no CPU or memory limits of its own. Review changes to `.odin/`, and Odin PRs that touch it, as you would CI configuration.
- Per-repository `checks` set by an operator through `/api/repositories` override the file's `[checks]`; the install command always comes from the file.

The quickest way to create them is the setup script. Run it inside the target repository; it needs Claude Code and Docker. The verifier it runs (`prompts/verify-target-repo.sh`) builds the image and runs the repository's install and checks in your local Docker with ordinary networking, so run it only on repositories you trust:

```bash
cd /path/to/target-repo
sh /path/to/odin/prompts/setup-target-repo.sh
```

The agent studies the repository and writes the three files. It then loops until a verifier passes: the verifier checks the files with Odin's rules, builds the image, and runs the install and every check as Odin will. Progress is kept in `.git/odin-setup/` (never committed), so running the script again resumes an unfinished setup. When it reports READY, review the files and commit them to the default branch. You can run the verifier yourself at any time with `sh /path/to/odin/prompts/verify-target-repo.sh`.

The files are in [prompts/](../prompts/): `setup-target-repo.md` is the prompt (usable with any coding agent), `verify-target-repo.sh` is the verifier, and `setup-target-repo.sh` is the launcher. If a file is missing or invalid when an issue is labelled, Odin comments on the issue with what to fix and blocks the task. Re-add the label once it's fixed.

## Keep CI secrets away from Odin's branches and PRs

Odin's developer agent pushes its work to the branch `odin/issue-<n>` **in the same repository**, and Odin opens its PR from that branch. The agent writes code that your CI may run (test scripts, build files, package manifests, `.github/actions/`), and an issue could be written to steer it (prompt injection). A same-repository PR gets the repository's secrets, so a `pull_request` workflow runs the agent's code with them before any human has looked.

Odin limits this: only repository insiders can trigger it, hidden HTML comments in issues are never shown to the agent, and GitHub refuses pushes that change `.github/workflows/` while the App lacks the Workflows permission (Odin then stops the task). The remaining risk is yours to manage, for **both** triggers:

- **`push`:** add `branches-ignore: ['odin/**']` to the `push` trigger of every workflow that uses secrets.
- **`pull_request`:** `branches-ignore` there filters the *base* branch, so it does not help. Guard every job that uses secrets with `if: ${{ !startsWith(github.head_ref, 'odin/') }}`.
- Or keep the secrets in an [environment](https://docs.github.com/actions/deployment/targeting-different-environments/using-environments-for-deployment) with required reviewers, so a human approves each run that can read them.
- **Never grant the App the Workflows permission.** These guards live in workflow files; they hold only because the agent cannot change them.

Pushing to a fork instead is future scope ([ADR-0017](agents/decisions/0017-developer-step.md)).

## Running workers

- **Claude Code runs only when an insider triggers it** (the label or `/odin`). Odin never re-runs it by itself: a failed or interrupted run, and an issue edit, end in `BLOCKED` (usually with a comment); triggering again resumes from the branch `odin/issue-<n>`.
- **Pushes are retried in place.** A finished run's branch is pushed right away by the worker that ran it, retried there for network or GitHub trouble (`ODIN_DEVELOPER_PUSH_ATTEMPTS`, `ODIN_DEVELOPER_PUSH_RETRY_SECONDS`); no shared volume is needed between workers. If the push still fails, the task is blocked with a comment.
- **Drain workers before stopping them.** A stop (Ctrl-C/SIGTERM) gives running steps `ODIN_WORKER_SHUTDOWN_GRACE_SECONDS` (default 30) to finish, then ends them for good: the task is blocked with an "interrupted" comment. Either stop workers when `GET /api/tasks` shows no task in `READY_TO_START`, `IMPLEMENTING`, `FIXING`, `QA_IN_PROGRESS`, `REVIEW_IN_PROGRESS` or `APPROVED`, or run them with a grace longer than a run (for example `ODIN_WORKER_SHUTDOWN_GRACE_SECONDS=3900`), so that a stop waits. A second Ctrl-C stops at once.

## Updating Odin

From the checkout's root:

```bash
git pull
uv sync
uv run alembic upgrade head   # before restarting: code newer than the schema fails webhooks with 500
```

Then restart the API (`uv run odin`) and the workers (`uv run odin-worker`). Drain the workers first ([above](#running-workers)).
