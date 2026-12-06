# Odin

Odin turns GitHub issues into reviewed pull requests. Label an issue `agent` (or comment `/odin`). Odin checks the issue has enough context and asks focused questions on the issue if it doesn't. Once the context is sufficient, it implements the change, runs QA and an independent review, and opens a PR. The PR is opened only when QA and the reviewer have approved the same commit. Odin never merges.

**Status: alpha, experimental.** Odin has opened real pull requests end to end on test repositories (issue, context check, implementation, QA, review, PR), but expect rough edges and breaking changes.

- Product spec: [project.md](project.md)
- Security policy, threat model and operator responsibilities: [SECURITY.md](SECURITY.md)
- Using Odin (triggers, questions, blocked tasks, models and budget, task API, troubleshooting): [docs/usage.md](docs/usage.md)
- Operating Odin (enabling repositories, target-repo rules, CI secrets, workers): [docs/operating.md](docs/operating.md)
- Contributing: [CONTRIBUTING.md](CONTRIBUTING.md)
- Design record: [docs/agents/](docs/agents/) (guardrails, current state, decision records). It is written primarily for AI coding agents working on Odin, and is also the project's design record.

## Before you use it

- **Claude Code is not part of Odin** and is not covered by its licence. Odin downloads it from Anthropic at runtime (`ODIN_CLAUDE_CODE_DIST_URL`, version pinned by `ODIN_CLAUDE_CODE_VERSION`) and runs it inside its sandboxes. Odin also calls the Anthropic API directly (the context validator). Your use of both is governed by Anthropic's terms.
- **Odin authenticates with an API key only** (`ODIN_ANTHROPIC_API_KEY`); it does not support a Claude subscription or OAuth login.
- **Every run costs money.** LLM spend is metered per task and capped by `ODIN_TASK_BUDGET_USD` (default `5`, US dollars; per-repository override through the API). A task that reaches its budget stops and is blocked with a comment.
- **Odin is not affiliated with or endorsed by Anthropic.**
- **Docker access is root-equivalent.** Odin drives the host's Docker daemon to build and run sandboxes. Run it on a dedicated machine or VM (see [SECURITY.md](SECURITY.md)).
- **Agent-written PRs are untrusted code.** QA and review approvals are LLM judgements, not a security review. Your CI may run Odin's branch and PR with your secrets unless you guard it: read [Keep CI secrets away](docs/operating.md#keep-ci-secrets-away-from-odins-branches-and-prs) before enabling a repository.
- **Third-party software is fetched at runtime:** `docker compose` pulls the `postgres` image; Odin builds its egress proxy image (Squid on `debian:trixie-slim`) and its LLM gateway image (`python:3.12-slim-trixie`) from bundled Dockerfiles, and each target repository's own sandbox image from its `.odin/Dockerfile`.

## Prerequisites

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker (with `docker compose`)
- git on the host, 2.45.1 or newer (Odin clones untrusted repositories on the host; older versions have clone-time code-execution bugs)
- A GitHub account that can create a GitHub App
- An Anthropic API key
- A public HTTPS URL that forwards to Odin, for GitHub webhooks. For local testing, a tunnel tool: [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) or [smee-client](https://github.com/probot/smee-client)
- [Claude Code](https://docs.claude.com/en/docs/claude-code) on your machine, for the target-repository setup script

## Getting started

Run every command from the root of the Odin checkout: `.env` and a relative key path are resolved from the working directory.

1. **Clone and install.**

   ```bash
   git clone https://github.com/Mr-siddique/odin.git && cd odin
   uv sync
   ```

2. **Create your config:** `cp .env.example .env`. `.env` is git-ignored; never commit it. To use a Postgres password other than `odin`, set `ODIN_POSTGRES_PASSWORD` before the first `docker compose up`, and use the same password in `ODIN_DATABASE_URL`.

3. **Get a public HTTPS URL** that forwards to `http://127.0.0.1:8000` (the API's default address). The App needs it in the next step.
   - **smee.io** gives a stable URL: create a channel at [smee.io](https://smee.io), then run (needs Node.js) `npx smee-client --url https://smee.io/<channel> --target http://127.0.0.1:8000/webhooks/github`. The webhook URL is the channel URL.
   - **cloudflared quick tunnel:** `cloudflared tunnel --url http://127.0.0.1:8000` prints a `https://….trycloudflare.com` URL. It changes on every restart, so update the App's webhook URL each time.
   - **Real use:** a stable domain (a reverse proxy with TLS that publishes only `/webhooks/github`) or a named tunnel.

4. **Create a GitHub App** (GitHub → Settings → Developer settings → GitHub Apps → New GitHub App):
   - **Webhook URL:** `https://<your-host>/webhooks/github` (or the smee channel URL). Set a **webhook secret** (a long random string).
   - **Repository permissions:** Issues: Read and write; Contents: Read and write; Pull requests: Read and write; Metadata: Read. Nothing else (in particular, not Workflows).
   - **Subscribe to events:** Issues, Issue comment.
   - **Where can this GitHub App be installed?** Only on this account.
   - Create it, then **generate a private key** and save it in the checkout: `mkdir -p .secrets`, move the downloaded file to `.secrets/github-app.pem` (git-ignored), and `chmod 600` it.
   - **Install** the App on **Only select repositories**, and pick the ones Odin may work on.

5. **Fill in `.env`:**

   | Setting | Value |
   |---|---|
   | `ODIN_GITHUB_APP_ID` | The App ID (App settings page) |
   | `ODIN_GITHUB_APP_CLIENT_ID` | The Client ID (preferred JWT issuer; optional) |
   | `ODIN_GITHUB_APP_PRIVATE_KEY_PATH` | `.secrets/github-app.pem` |
   | `ODIN_GITHUB_WEBHOOK_SECRET` | The webhook secret from step 4 |
   | `ODIN_GITHUB_BOT_LOGIN` | `<app-slug>[bot]` (the slug is in the App's URL, `github.com/apps/<app-slug>`) |
   | `ODIN_ANTHROPIC_API_KEY` | Your Anthropic API key |
   | `ODIN_API_TOKEN` | Optional: a bearer token for the `/api` endpoints (empty = `/api` refuses every request) |

6. **Start Postgres and create the schema.**

   ```bash
   docker compose up -d postgres
   uv run alembic upgrade head
   ```

7. **Run the API and the worker**, each in its own terminal, from the checkout's root:

   ```bash
   uv run odin          # API and webhook receiver on http://127.0.0.1:8000 (ODIN_API_HOST / ODIN_API_PORT)
   uv run odin-worker   # runs the tasks: context check, sandboxes, agents, PRs
   ```

8. **Prepare a target repository and trigger Odin.**
   - Commit an agent guide, `.odin/Dockerfile` and `.odin/checks.toml` to its **default branch**. The setup script writes and verifies them: `cd /path/to/target-repo && sh /path/to/odin/prompts/setup-target-repo.sh` (details in [docs/operating.md](docs/operating.md#prepare-the-target-repository)).
   - Create the trigger label in that repository (Issues → Labels → New label `agent`, or `gh label create agent`).
   - As a repository insider, label an issue `agent`, or comment with a line that starts with `/odin`. Odin comments on the issue as it works, and opens a PR when QA and the reviewer approve. See [docs/usage.md](docs/usage.md).

## Configuration

Every setting has a default in [`src/odin/config.py`](src/odin/config.py). To override one, set `ODIN_<FIELD>` (upper case) in the environment or in `.env`, for example `ODIN_TASK_BUDGET_USD=2`. [`.env.example`](.env.example) lists them all with explanations. For GitHub Enterprise Server, set `ODIN_GITHUB_API_URL=https://<host>/api/v3` and `ODIN_SANDBOX_GIT_BASE_URL=https://<host>`.

## Security and operations

- [SECURITY.md](SECURITY.md): how to report a vulnerability, the threat model, and what you as the operator must do (private App, CI secrets, a dedicated Docker host, the sandbox network mode, keeping the API off the internet).
- [docs/operating.md](docs/operating.md): enabling repositories and the repository API, the rules for `.odin/` and the setup script, keeping CI secrets away from Odin's branches and PRs, running workers, and updating Odin.

## Development

```bash
uv sync
uv run pytest -q
uv run pytest -q -m "docker or online"   # sandbox integration tests: need Docker (and internet)
uv run ruff check . && uv run ruff format --check . && uv run mypy src
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the definition of done, migrations and design records.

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
  sandbox/       Docker sandbox, egress proxy, Claude Code install, branch push
  gateway/       per-run LLM gateway (holds the API key, meters the budget)
  worker/        odin-worker: leases, steps, reminders
migrations/      Alembic
docs/agents/     guardrails, memory, decision records
prompts/         target-repo setup: prompt, verifier, launcher (run in the user's own repository)
```

## License

[Apache License 2.0](LICENSE). Claude Code, which Odin downloads at runtime, is not part of Odin and is not covered by this licence.
