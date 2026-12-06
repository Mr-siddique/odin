# Security policy

## Reporting a vulnerability

Report vulnerabilities **privately** through GitHub: on the repository's **Security** tab, choose **Report a vulnerability**. Never report them in a public issue, pull request or discussion.

Include what you found, how to reproduce it and the impact you expect. We will acknowledge the report and keep you informed while it is fixed.

## Supported versions

Odin is alpha software. Only the latest `main` is supported; fixes are not backported.

## Threat model in brief

Odin runs an AI coding agent on code and text it does not control. The design assumes both are hostile. The details are in [docs/agents/guardrails.md](docs/agents/guardrails.md) and the decision records in [docs/agents/decisions/](docs/agents/decisions/).

- **Issue text and repository code are untrusted** (prompt injection). Only the issue author and repository insiders (`OWNER`, `MEMBER`, `COLLABORATOR`) can supply context; other comments never reach an agent, and hidden HTML comments are stripped. Issue text is framed as untrusted data in the prompts (escaped JSON in delimited blocks). This reduces prompt injection but cannot rule it out.
- **Only insiders can start work.** Applying the trigger label needs triage access, and the `/odin` command is accepted only from insiders. A label applied by an issue template on an outsider's behalf is ignored.
- **Sandbox.** Repository code and the agents run in a Docker container per task run, as a non-root user with all capabilities dropped and `no-new-privileges`. No GitHub token, host environment, host files or Docker socket are passed in. The container sits on an internal network whose only way out is an egress proxy that refuses private, loopback, link-local and Docker-host addresses after DNS resolution ([ADR-0014](docs/agents/decisions/0014-docker-sandbox.md)).
- **The sandbox can reach the public internet.** Any public host is reachable on ports 80 and 443 (CONNECT tunnels only to 443), so sandboxed code can send out the repository and anything an agent has read. There is no domain allowlist. The default blocked ranges cover only private and special-purpose addresses: on a host with a public IP, add that IP to `ODIN_SANDBOX_PROXY_BLOCKED_CIDRS` or firewall it.
- **The Anthropic API key never enters the sandbox.** It lives in a per-run LLM gateway container outside it; the sandbox gets a dummy key, and the gateway enforces the task budget ([ADR-0016](docs/agents/decisions/0016-llm-gateway-and-budget.md)).
- **The sandbox definition comes from the default branch only.** `.odin/Dockerfile` and `.odin/checks.toml` are read from the repository's default branch, never from Odin's working branch, so the agent cannot change its own environment or weaken its checks ([ADR-0021](docs/agents/decisions/0021-repo-declared-sandbox.md)). That makes `.odin/` **trusted code**: Odin builds the image on the host's Docker daemon with ordinary networking (not through the proxy), with the operator's Docker credentials and no CPU or memory limits of its own.
- **Same-SHA PR gate.** A PR is opened only when QA and the reviewer approved the same commit as the branch's live head, for the current issue text, and Odin's own final run of the checks passed ([ADR-0005](docs/agents/decisions/0005-same-sha-pr-gate.md), [ADR-0020](docs/agents/decisions/0020-pr-creation-and-look-before-posting.md)). QA and reviewer approvals are LLM judgements, not a security review: **every PR is untrusted code until a human reviews it.**
- **Odin never merges.** A human reviews and merges every PR.
- **Changes to `.github/workflows/` are refused.** Without the App's Workflows permission, GitHub rejects such a push, and Odin blocks the task ([ADR-0017](docs/agents/decisions/0017-developer-step.md)). Other files your CI runs (scripts, `.github/actions/`, package manifests) can be changed: see Operator responsibilities.
- **Repositories register themselves only through the App's installation.** The installation is the allowlist ([ADR-0022](docs/agents/decisions/0022-auto-register-repositories.md)).

## Operator responsibilities

- **Keep the GitHub App private** ("Only on this account") and install it on **selected repositories** only. Every repository it is installed on can start Odin and spend its budget.
- **Keep CI secrets away from Odin's branch and PR.** Odin pushes agent-written code to `odin/issue-<n>` in the same repository and opens its PR from there; a same-repository PR gets the repository's secrets, so a `pull_request` workflow would run that code with them before anyone looks. Cover both triggers:
  - `push`: `branches-ignore: ['odin/**']` on every workflow that uses secrets.
  - `pull_request`: `branches-ignore` filters the base branch there, so it does not help. Guard jobs that use secrets with `if: ${{ !startsWith(github.head_ref, 'odin/') }}`.
  - Or keep the secrets in an environment with required reviewers.

  These guards live in workflow files, so they hold only while the agent cannot change those: **never grant the App the Workflows permission.** Details: [docs/operating.md](docs/operating.md#keep-ci-secrets-away-from-odins-branches-and-prs).
- **Review `.odin/` like CI configuration.** Review changes to it on the default branch, and any Odin PR that touches it, before merging. `prompts/verify-target-repo.sh` also builds the image and runs the repository's install and checks in your local Docker with ordinary networking.
- **Docker daemon access is root-equivalent.** Odin drives the host's Docker daemon. Run it on a dedicated machine or VM, not on a workstation or a shared server.
- **Keep the default sandbox network mode, `proxy`** (`ODIN_SANDBOX_NETWORK_MODE`). Agent steps require it: in `none` or `open` the developer, QA and reviewer steps refuse to start, because the LLM gateway reaches the API only through the proxy. `open` is also unsafe: it puts sandboxes on Docker's default bridge, where repository code can reach the Docker host's published ports (including Odin's Postgres) and other containers.
- **Keep the API on loopback** (the default, `ODIN_API_HOST=127.0.0.1`) and publish only `/webhooks/github` through a reverse proxy with TLS, or put the whole API behind authentication and TLS. A tunnel to the API port publishes every route: `/docs` and `/openapi.json` are unauthenticated, `/api` needs `ODIN_API_TOKEN`, and webhooks need a valid signature (`ODIN_GITHUB_WEBHOOK_SECRET`).
- **Protect the secrets:** `.env`, the App's private key (`.secrets/github-app.pem`, `chmod 600`) and the Anthropic key. If the private key leaks, generate a new one in the App's settings and delete the old one.
