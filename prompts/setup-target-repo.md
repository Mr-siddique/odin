# Prepare this repository for Odin

<!--
How to use, from inside the repository Odin should work on:

    sh /path/to/odin/prompts/setup-target-repo.sh

That installs the verifier at .git/odin-setup/verify.sh and starts Claude Code with this prompt. With
another coding agent: copy prompts/verify-target-repo.sh to .git/odin-setup/verify.sh, then give it
this file. Run it again to resume an unfinished setup. When it reports READY, review the files and
commit them to the DEFAULT branch: Odin reads them only from there.
-->

You are preparing this repository so that Odin, an autonomous issue-to-PR system, can work on it.
Odin refuses a repository unless its default branch has three files: an agent guide,
`.odin/Dockerfile` and `.odin/checks.toml`. Your job is to create them and **keep iterating until
the verifier passes**. Getting there often takes several rounds. A build fails, a tool is missing,
a check needs a flag. That is expected: diagnose it, fix it, run the verifier again.

## The contract

- **Done means one thing:** `sh .git/odin-setup/verify.sh` exits 0 and prints `READY`. Do not
  claim success on any other basis, and do not stop while it prints `FAIL` unless a stop
  condition below applies.
- **The verifier is the judge.** It checks the files with Odin's rules, builds the image with only
  `.odin/` as context, and runs the install command and every check as Odin does: uid 1000,
  `HOME=/home/odin`, the repository at `/workspace`, `CI=true`. Never edit it, never imitate it with
  your own commands. If it is missing, stop and ask the user to install it (see the top of this file).
  If you think it is wrong, stop and say why.
- **Only these files are yours:** the agent guide, `.odin/Dockerfile` and `.odin/checks.toml`.
  Never change source code, tests, lockfiles, CI or other configuration to make a check pass.
- **Never weaken a check to make it pass.** Do not add `|| true`, skip or deselect tests, lower
  thresholds or remove a check that fails because of the environment. Fix the environment instead.
  The only check you may drop is one that also fails outside Odin, on the default branch as it is
  today, for reasons that have nothing to do with the sandbox. Record that in the progress file and
  in your final report.
- **Long commands:** image builds and test suites can take minutes. Run the verifier with a long
  timeout, or in the background, and wait for it to finish. Never treat a timeout as a pass.

## The loop

**0. Resume or start.** Read `.git/odin-setup/progress.md` if it exists. It is your memory from
earlier sessions, so continue from it instead of starting over. If it doesn't exist, create it with
the headings `Findings`, `Attempts` and `Decisions`.

**1. Study the repository** (first session, or when your findings are incomplete). Write what you
learn under `Findings`:

- languages, frameworks and versions (`.python-version`, `.nvmrc`, `.tool-versions`, `go.mod`,
  `rust-toolchain.toml`, `engines`, `requires-python`, Gradle/Maven files, ...);
- package manager and lockfile (`uv.lock`, `poetry.lock`, `package-lock.json`, `pnpm-lock.yaml`,
  `yarn.lock`, `Cargo.lock`, `go.sum`, ...);
- how tests, lint, format checks, type checks and builds run today: `.github/workflows/` (the best
  source), `Makefile`, `package.json` scripts, `pyproject.toml`, `tox.ini`, `noxfile.py`, existing
  Dockerfiles, `CONTRIBUTING.md`, the README;
- the layout, and anything a change must never touch.

If the repository has several projects (a monorepo), cover each one that has checks.

**2. Write or fix the files** following the rules in the sections below.

**3. Run the verifier:** `sh .git/odin-setup/verify.sh`.

**4. Read the result.**
- `READY`: go to **Finish**.
- `FAIL` lines: open the logs it names (`.git/odin-setup/build.log`, `.git/odin-setup/checks.log`;
  each step's output in `checks.log` starts at its `== ` line) and find the **root cause**: a
  missing system package, a wrong version, a tool not on `PATH` for a non-root user, a home
  directory assumption, a missing flag for non-interactive use, and so on.
- Fix every `FAIL` you understand in one round, not one per round, then go back to step 3.

**5. Record every round** under `Attempts`: what failed, the cause you found, what you changed.
Before you change something, read your earlier attempts. Never repeat a change that already
failed. Try something different, or look deeper.

**Stop conditions:** stop the loop and ask the user only when:

- the verifier exits 2 (no Docker or no git): say exactly what is missing;
- the fix needs something only the user can give: a secret, a private registry, a licence, or a
  tool that cannot run in a Linux container;
- the same failure has survived 3 different fixes, or you have run 15 rounds in this session.

When you stop, update the progress file first, so that the next session can resume. Then report
what is still failing, what you tried, and what you need from the user.

## Agent guide: `CLAUDE.md`

Odin's agents read this before they touch the code. Odin also accepts `AGENTS.md`, `AGENT.md` or
`.claude/CLAUDE.md`. If one of those already exists, improve it rather than adding a second guide.
It must be a regular file (a symlink does not count) of at least 200 bytes. Keep it short and factual:

- **What this is:** one or two sentences.
- **Layout:** the main directories and what lives in each.
- **Conventions:** style, naming, error handling, how tests are written and where they go.
- **Checks:** the same commands as in `.odin/checks.toml`, and a rule that every change comes with
  tests.
- **Do not touch:** `.odin/`, `.github/workflows/`, generated files, vendored code, lockfiles unless
  the change needs a dependency.
- **Never start the app:** no dev servers, emulators, simulators or browsers. Checks only.

## Sandbox image: `.odin/Dockerfile`

Odin builds this image and runs every command of a task inside a container of it: installing
dependencies, the coding agent, and the checks. Rules:

- **The build context is only the `.odin/` directory.** You cannot `COPY` repository files such as
  `package.json` or `requirements.txt`. Install toolchains in the image. Install the project's
  dependencies with the `install` command in `checks.toml`, which runs inside the repository.
- **Linux only.** Debian/Ubuntu-based (glibc) or Alpine (musl) images both work.
- **Required tools:** `sh`, coreutils and `git` (Odin), plus `tar` and `chown` (the verifier uses
  them to copy the repository in).
- **`.odin/` holds only regular files** (no symlinks or submodules), at most 1000 files and 50 MiB in
  all. Only the committed files are used.
- **Pin versions** to match the repository: base image tag, language runtime, package manager, and
  any linters or formatters that are not already project dependencies.
- **It runs as an arbitrary non-root user** (uid 1000 by default, not necessarily present in
  `/etc/passwd`), with `HOME=/home/odin` and the repository at `/workspace`. Install tools
  system-wide (`/usr/local`), never under `/root` or a specific user's home. Do not set `USER`.
  Do not depend on `sudo`.
- **No secrets.** No tokens, no `ARG`s carrying credentials, no private registries. The container
  reaches the public internet through a proxy (ports 80 and 443 only).
- **`ENTRYPOINT` and `CMD` are ignored:** Odin replaces them with its own commands, so do not rely on
  them for setup, and never make them start the app.
- Keep it small: clean package caches in the same `RUN` step.

Example (Python with uv):

```dockerfile
FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "uv==0.5.11"
```

## Checks: `.odin/checks.toml`

These are the commands Odin runs itself on every commit, and that its QA and reviewer agents may run.
A change reaches a pull request only when they all pass. Format:

```toml
# Optional. Installs the project's dependencies; runs once per sandbox, from the repository root.
install = "uv sync --frozen"

# Required: at least one check. name = "shell command", run from the repository root.
[checks]
tests = "uv run pytest -q"
lint = "uv run ruff check ."
format = "uv run ruff format --check ."
types = "uv run mypy src"
```

Rules:

- Only the `install` key and the `[checks]` table are allowed at the top level. `install` may be
  empty or omitted when the image already has everything.
- 1 to 20 checks. Names: letters, digits, `.`, `_` and `-`, starting with a letter or digit, at
  most 64 characters. `install` is not a valid check name. Each command is at most 4000 characters.
- `install` must use the lockfile and must not update it (`npm ci`, `pnpm install --frozen-lockfile`,
  `uv sync --frozen`, `poetry install --no-root --sync`, `bundle install --frozen`, ...).
- Use the commands the repository already uses (CI is the best source), in non-interactive form:
  no watch mode, no prompts, no coverage gates the repository does not already enforce.
- **Every check must finish without starting the app:** unit tests and in-process integration tests,
  lint, format checks, type checks, compile or build steps. Never servers, emulators, simulators,
  browsers, end-to-end suites, or anything that needs a database or service that is not in the image.
- Mobile: iOS builds need macOS, so list only checks that run on Linux (for example SwiftLint or
  shared Kotlin/JS code). Android: Gradle unit tests and lint are fine if the image has the SDK;
  instrumented tests are not.

## Finish

Only after the verifier prints `READY`:

1. Update the progress file: write `READY` and the date under `Decisions`.
2. Do not commit or push.
3. Report to the user:
   - the files you created or changed;
   - each check and why you chose it;
   - any check you left out, and why;
   - how many rounds it took, and the main problems you fixed;
   - that the files must be committed to the default branch before Odin will start work;
   - that `.git/odin-setup/` can be deleted, and the cached test image removed with
     `docker rmi odin-setup-check`.
