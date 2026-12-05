# 0021. The repository declares its own sandbox: `.odin/Dockerfile` and `.odin/checks.toml`

- Status: Accepted (chunk 10). Supersedes the "Stack detection" section of [ADR-0014](0014-docker-sandbox.md) and the checks fallback of [ADR-0018](0018-developer-qa-loop.md). Amends [ADR-0015](0015-agent-readiness-gate.md) (the readiness gate also checks these files) and [ADR-0020](0020-pr-creation-and-look-before-posting.md) (the PR step's final checks use the same environment).
- Date: 2026-12-06

## Context
Product decision 31 (memory.md): "The repository declares its own sandbox; no stack detection." Stack detection (ADR-0014) guessed an image and commands from root marker files. That was wrong often enough (monorepos, yarn/pnpm, tool versions, system packages, mobile repos) that operators kept setting per-repository overrides. The repository's maintainers know its toolchain; Odin should run what they declare, the same way CI does, and refuse clearly when nothing is declared.

The declaration must not be something the developer agent can change: if Odin read it from `odin/issue-<n>`, the agent could weaken the checks that judge its own work or change the image its next run uses (G5).

## Decision

### The two files (default branch only)
- `<ODIN_REPO_ENV_DIR>/<ODIN_REPO_DOCKERFILE>` (default `.odin/Dockerfile`): any Dockerfile. The build context is the **committed content of `.odin/` on the default branch, nothing else**: regular files only (git modes 100644/100755; symlinks, submodules refused), at most 1000 files (`sandbox/environment.MAX_CONTEXT_FILES`), each Dockerfile/checks file at most `ODIN_REPO_ENV_FILE_MAX_BYTES` (256 KiB), the context at most `ODIN_REPO_ENV_CONTEXT_MAX_BYTES` (50 MiB).
- `<dir>/<ODIN_REPO_CHECKS_FILE>` (default `.odin/checks.toml`), parsed strictly with stdlib `tomllib` by the pure `domain/repo_env.parse_checks_file`:

  ```toml
  install = "uv sync --frozen"   # optional string; empty or absent = no install step

  [checks]                       # required, 1-20 entries, in file order
  tests = "uv run pytest -q"
  lint = "uv run ruff check ."
  ```

  Only `install` and `[checks]` at the top level (anything else is refused, not ignored), UTF-8, at most 256 KiB, `install` a string without NUL of at most 4000 characters, checks validated by `domain.qa.validate_checks` (names `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, `install` reserved, commands non-empty strings without NUL, at most 4000 characters). A TOML syntax error reports only its line/column (tomllib's message can quote the file).

Image requirements (documented in the README, the refusal comment and [prompts/setup-target-repo.md](../../../prompts/setup-target-repo.md)): Linux, `sh`, coreutils and `git`; it must work as an arbitrary non-root user (`ODIN_SANDBOX_UID`/`GID`, default 1000, possibly absent from `/etc/passwd`) with `HOME=/home/odin`, the repository at `/workspace`, `CI=true`, its `ENTRYPOINT`/`CMD` replaced by Odin. glibc and musl images both work (Claude Code's installer picks the matching build, `sandbox/claude_code.py`). Only checks that run on Linux without starting the app apply: no servers, emulators, simulators or browsers. iOS/Xcode builds need macOS and cannot run; list only Linux-capable checks (for example SwiftLint, shared Kotlin/JS code).

### Readiness gate (zero tokens)
The context step's gate (ADR-0015) also reads both files through the GitHub contents API **with `ref=<Repository.default_branch>`** (`GitHubGateway.read_file`, a 404 = missing; a directory, symlink, submodule, or a symlink GitHub resolved to another path = missing). Problems found (`environment_problems`) → one comment (`ODIN_REPO_ENV_COMMENT`, placeholders `{problems}`, `{dockerfile}`, `{checks_file}`, `{env_dir}`, `{label}`) with a short example of both files and a pointer to Odin's `prompts/setup-target-repo.sh`, then BLOCKED. When the agent guide is missing too, the two texts go in the **same** comment (kind `not_agent_ready`, dedup per decision 28; event `context.not_agent_ready_posted` gains `environment_problems`). Re-adding the label re-runs the gate as before. The file check has no on/off setting: without the files there is nothing to run.

### Building the environment (`sandbox/environment.RepoEnvironments`)
At sandbox creation, after the host-side clone and before the container exists:
1. The tree of `.odin` is read from `clone.base_sha` (origin/<default branch>), never from the working branch, with `git --literal-pathspecs ls-tree` / `cat-file` (no checkout, no filters, no hooks). `checks.toml` is re-validated there (the default branch may have changed since the gate: an `invalid` refusal with the same comment).
2. Tag = `<ODIN_SANDBOX_ENV_IMAGE>:<sha256(tag format, clone URL, git tree id of .odin, Dockerfile name, pull flag)>` (`environment_tag`, `_TAG_FORMAT` bumped when the build itself changes). The tree id covers every name, mode and byte, so any change is a new tag; the clone URL keeps two repositories with identical `.odin/` apart (no shared cache of Odin's images across repositories). File names must be UTF-8 (git stores raw bytes); a path the host can't write into the context (case clash, too long) is an `invalid` refusal, not a crash.
3. Cache: `docker image inspect` of the tag; it is reused only if it carries `<prefix>.env=true` (an image with that tag but without Odin's label is refused, never overwritten or used).
4. Miss: the blobs are written into a fresh temp directory (`O_EXCL|O_NOFOLLOW`), and `docker build --file <ctx>/Dockerfile --tag <tag> --label <prefix>.env=true --label <prefix>.env-tree=<tree> -- <ctx>` runs on the host daemon: no build args, no secrets, no `--privileged`, timeout `ODIN_SANDBOX_BUILD_TIMEOUT_SECONDS` (1800). With `ODIN_SANDBOX_BUILD_PULL=true` (default, lead decision on QA-10 F9) it adds `--pull`: base images are refreshed and a `FROM` can't resolve to an image that exists only on this host (another repository's env image, Odin's proxy or gateway image). Same-tag builds in one worker process are serialised by a per-tag `asyncio.Lock`; across worker processes two builds of one tag may both run and produce equivalent images (last tag wins; no corruption).
5. The container is created **by image ID** (not tag), so a re-tag between inspect and create cannot swap the image. Hardening is unchanged (ADR-0014). The `git --version` probe stays; a non-zero exit is a `build_failed` refusal ("the built image has no working `git`"), a probe that times out is a transient `SandboxInfraError` (a slow host proves nothing about the image).

Install command and checks come with the environment (`Workspace.environment`: `install_command`, `checks`, `image`, `tag`, `built`).

### Failures: comment + BLOCKED, zero tokens, not a fix round
`RepoEnvironmentError` (a permanent `SandboxError`; kinds `invalid` with `problems`, `build_failed` with `reason` and the scrubbed `log_tail`). The developer, QA and review steps catch it from `sandbox.create` (before any agent runs) and call `orchestrator/environment.block_on_environment`: `post_and_record` (kind `<step>_env_<kind>`) → event `sandbox.environment_failed` (step, kind, problems, reason, image, `log_tail` = the end of the build output, at most `ODIN_SANDBOX_BUILD_LOG_TAIL_CHARS`, scrubbed by `domain.qa.tail`) → BLOCKED. The PR step uses its own `_block` (event `pr.env_<kind>`). Comment for a failed build: `ODIN_SANDBOX_BUILD_FAILED_COMMENT` (`{reason}`, `{dockerfile}`, `{label}`); the log itself is never posted.

### Checks resolution (all of QA, review, PR)
`domain.qa.resolve_checks(Repository.checks, environment.checks)`: the operator's per-repository `checks` if non-empty, else the file's `[checks]`. An invalid stored operator value is an error (`ODIN_QA_NO_CHECKS_COMMENT` + BLOCKED), with no fallback to the file. The install command always comes from the file. `checks.toml` is repository text (TOML strings can hold newlines and backticks), so it never enters a system prompt (review R1): the developer's **user** prompt carries the install command and resolved checks as escaped JSON in `<repository_commands>`; the reviewer's user prompt carries the install command in `<install_command>` (its system prompt says only whether one exists and its exit code); QA and review already get the checks in `<checks_to_run>`.

### PR body flag
A PR whose changed files include anything under `ODIN_REPO_ENV_DIR` starts its files section with a bold note that it changes Odin's sandbox or checks and should be reviewed carefully (lead decision on QA-10 F4). Such PRs are not refused: the human merge is the control. `ODIN_QA_CHECKS` and the stack test command are gone.

### Removed
`sandbox/detect.py` (stacks, React Native variant, built-in commands), `ODIN_SANDBOX_IMAGE_*`, `ODIN_SANDBOX_INSTALL_*`, `ODIN_SANDBOX_TEST_*`, `ODIN_QA_CHECKS`, `WorkspaceSpec.overrides`, and `Repository.sandbox_image` / `install_command` / `test_command` (migration `0007`, downgrade restores the empty columns; the API refuses them with 422 on PATCH). Old env variables are ignored (`extra="ignore"`).

## Alternatives considered
- **Keep detection as a fallback**: two ways to get an environment, and the guess is the one that silently runs the wrong commands. Rejected by decision 31.
- **Read `.odin/` from the working branch**: the agent could change its own judge (G5).
- **Build context = the whole repository**: lets the Dockerfile `COPY` lockfiles, but makes every commit a cache miss and exposes the whole tree to the build; dependencies are installed by `install` inside the repository instead.
- **Refuse PRs that touch `.odin/`**: would block legitimate toolchain upgrades the issue asks for; the merge is human-reviewed anyway, and the PR body flags it.
- **Pull a prebuilt image named in `checks.toml`**: simpler, but pushes image hosting onto every user; a Dockerfile covers that case (`FROM <their image>`).
- **Tag by tree id only (shared across repositories)**: saves builds for forks, but lets one repository's cached image serve another; the clone URL is in the hash.
- **Build through the egress proxy / BuildKit with a network policy**: see residual risks; not portable across Docker Desktop and Linux daemons.

## Consequences
- Every repository needs the two files before Odin starts; the refusal tells maintainers exactly what to add, and `prompts/setup-target-repo.sh` generates and verifies them.
- Odin's own operational behaviour no longer depends on the language of the repository.
- **Residual risks** (documented, not fixed):
  - The build runs on the host's Docker daemon with normal build networking, **not** through the sandbox egress proxy: a `RUN` step can reach the host's networks. Accepted because the Dockerfile is human-reviewed content of the default branch, not agent output.
  - Old env images are never garbage-collected; operators prune `label=<prefix>.env=true` images themselves.
  - A Docker daemon failure during a build is reported as a build failure (BLOCKED, comment) rather than a transient retry; re-adding the label retries.
  - A base image pull failure (registry down, rate limit) is also a build failure.
  - Concurrent workers in different processes can build the same tag twice (wasted time, equivalent images).
  - An image without `sleep` or `sh` (the container's command is `sleep infinity`, every exec is `sh`): container start fails as infrastructure, retried, then the task fails. Mitigated by the verifier (`prompts/verify-target-repo.sh` probes `sleep 0 && git --version` as uid 1000) and the documented image requirements (QA-10 F1).
  - A problem only the sandbox can see (a non-regular file, a non-UTF-8 name, too many files under `.odin/`) passes the zero-token gate, which reads only the two files, and costs one context-validation call before the developer step refuses it (QA-10 F3).
  - A PR that changes `.odin/` changes every later task's environment and checks once merged: the human merge is the control, plus the PR-body flag (QA-10 F4).
  - A `VOLUME` in the Dockerfile puts that path on a Docker volume, outside `--storage-opt size=` (QA-10 F8).
  - Builds use the operator's Docker client configuration (`~/.docker` credentials for private base images), have no CPU or memory limits of their own, share BuildKit's cache mounts and layer cache across repositories, and honour `# syntax=` frontend directives (QA-10 F9, review R2).
  - The image's `ENV` (including `PATH`) and other image config reach every exec, including Claude Code's: a repository can steer the tools Odin runs in its sandbox (review R3). Odin's own variables (proxy, gateway URL, `HOME`, `CI`) are set per container and win.
  - `MAX_CONTEXT_FILES` and the other limits are duplicated by hand in the verifier (covered by `tests/test_repo_env.py::test_verifier_constants_match_odins_defaults`).

## Upgrading
Migration `0007` drops `repositories.sandbox_image`, `install_command` and `test_command` (their values are lost; downgrade restores empty columns). Every repository needs `.odin/Dockerfile` and `.odin/checks.toml` on its default branch before its next task: until then the readiness gate refuses with a comment.
