"""Application settings, loaded from environment variables prefixed with ``ODIN_``."""

import ipaddress
import re
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from odin.domain.agent_docs import (
    DEFAULT_COMMENT_TEMPLATE,
    MAX_RENDERED_COMMENT_CHARS,
    check_comment_template,
    check_doc_path,
    normalize_doc_paths,
    worst_case_comment_length,
)
from odin.domain.budget import DEFAULT_BUDGET_COMMENT, check_budget_comment_template
from odin.domain.developer import (
    DEFAULT_EDIT_RELABEL_COMMENT,
    DEFAULT_FAILED_COMMENT,
    DEFAULT_NO_CHANGES_COMMENT,
    DEFAULT_PUSH_REJECTED_COMMENT,
    DEFAULT_STOPPED_COMMENT,
    EDIT_RELABEL_PLACEHOLDERS,
    FAILED_PLACEHOLDERS,
    NO_CHANGES_PLACEHOLDERS,
    PUSH_REJECTED_PLACEHOLDERS,
    STOPPED_PLACEHOLDERS,
    check_template,
)
from odin.domain.pr import (
    BODY_PLACEHOLDERS,
    CHECKS_FAILED_PLACEHOLDERS,
    CREATED_PLACEHOLDERS,
    DEFAULT_BODY,
    DEFAULT_CHECKS_FAILED_COMMENT,
    DEFAULT_CREATED_COMMENT,
    DEFAULT_GATE_REFUSED_COMMENT,
    DEFAULT_TITLE,
    GATE_REFUSED_PLACEHOLDERS,
    TITLE_PLACEHOLDERS,
)
from odin.domain.pricing import ModelPrice, UnknownModelPrice, price_for
from odin.domain.qa import (
    DEFAULT_ENVIRONMENT_COMMENT,
    DEFAULT_NO_CHECKS_COMMENT,
    DEFAULT_ROUND_LIMIT_COMMENT,
    ENVIRONMENT_PLACEHOLDERS,
    MAX_CHECKS,
    NO_CHECKS_PLACEHOLDERS,
    ROUND_LIMIT_PLACEHOLDERS,
)
from odin.domain.repo_env import (
    BUILD_FAILED_PLACEHOLDERS,
    DEFAULT_BUILD_FAILED_COMMENT,
    DEFAULT_REPO_ENV_COMMENT,
    REPO_ENV_PLACEHOLDERS,
    EnvPaths,
)
from odin.domain.repos import check_trigger_label, normalize_owners

# A docker image reference: no whitespace, never starting with '-' (so it is never read as a flag).
IMAGE_PATTERN = r"^[a-z0-9][A-Za-z0-9._:/@-]{0,254}$"
_IMAGE = IMAGE_PATTERN
# A single file name (no directory), plain characters only.
_FILE_NAME = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"
# An absolute in-container directory (not "/"), plain characters only.
_CONTAINER_DIR = r"^(/[A-Za-z0-9._-]+)+$"
# docker --memory with a unit (a unitless value means bytes, which docker refuses below 6 MB).
_MEMORY = r"^[1-9][0-9]{0,6}[kmg]$"
# docker --storage-opt size=… (empty = not set).
_STORAGE = r"^([1-9][0-9]{0,6}[kmgKMG])?$"
_MEMORY_UNITS = {"k": 1024, "m": 1024**2, "g": 1024**3}
MIN_MEMORY_BYTES = 64 * 1024**2
# A DNS name for Squid's dstdomain ACL: a leading "." also matches every subdomain.
DOMAIN_RE = re.compile(r"^\.?(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))*$")
# Destinations the sandbox egress proxy refuses after DNS resolution (ADR-0014): "this host",
# RFC 1918, CGNAT, loopback, link-local (cloud metadata), benchmarking (198.18/15), multicast,
# reserved, and the IPv6 unspecified / loopback / NAT64 / 6to4 / unique-local / link-local ranges
# (NAT64 and 6to4 embed IPv4 addresses, private ones included). IPv4-mapped IPv6 (::ffff:0:0/96)
# is deliberately absent: Squid stores every IPv4 address in that form, so the range would match
# all of IPv4; mapped destinations are matched by the IPv4 ranges instead (integration-tested).
# Docker Desktop's host.docker.internal (192.168.65.254), gateway and VM addresses are in
# 192.168.0.0/16; Docker's default bridge pools are in 172.16.0.0/12 and 192.168.0.0/16.
IPV4_MAPPED = ipaddress.ip_network("::ffff:0:0/96")
DEFAULT_BLOCKED_CIDRS = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/4",
    "240.0.0.0/4",
    "::/96",  # unspecified, loopback and IPv4-compatible (::a.b.c.d)
    "::ffff:0:0:0/96",  # IPv4-translated
    "64:ff9b::/96",
    "64:ff9b:1::/48",  # local-use NAT64 (RFC 8215)
    "2002::/16",
    "fc00::/7",
    "fe80::/10",
)


# Model prices in US dollars per million tokens (ADR-0016). Source: the Anthropic pricing page
# (platform.claude.com/docs/en/about-claude/pricing, fetched 2026-12-04) and the claude-api skill's
# shared/models.md + shared/prompt-caching.md (cache writes 1.25x input for the 5-minute TTL, 2x for
# 1 hour; cache reads 0.05x on Opus/Sonnet 5.5). Thinking is billed as output.
# Claude Haiku 5.5 (shared/models.md, shared/model-migration.md "Migrating to Claude Haiku 5.5",
# 2026-12-05): $0.10 / $0.50 per MTok when the prompt is 100K tokens or fewer, $0.50 / $2.50 above;
# cache reads 0.1x the input rate, 5-minute writes 1.25x, 1-hour writes 2x, of the tier's input rate.
# Priced with its tier (``above_tokens``, domain.pricing).
DEFAULT_MODEL_PRICES: dict[str, dict[str, float]] = {
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_write_5m": 5.0, "cache_write_1h": 8.0, "cache_read": 0.2},
    "claude-sonnet-5-5": {
        "input": 2.0,
        "output": 10.0,
        "cache_write_5m": 2.5,
        "cache_write_1h": 4.0,
        "cache_read": 0.1,
    },
    "claude-haiku-5-5": {
        "input": 0.1,
        "output": 0.5,
        "cache_write_5m": 0.125,
        "cache_write_1h": 0.2,
        "cache_read": 0.01,
        "above_tokens": 100_000,
        "above_input": 0.5,
        "above_output": 2.5,
        "above_cache_write_5m": 0.625,
        "above_cache_write_1h": 1.0,
        "above_cache_read": 0.05,
    },
}
# Product decision 27: the model of any step left unset (the cheapest one).
DEFAULT_MODEL = "claude-haiku-5-5"
# A model ID as sent to the Messages API.
MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
# An ``anthropic-beta`` allowlist entry: an exact value, or a prefix ending in ``*``.
BETA_PATTERN_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}\*?$")
# Betas Claude Code needs for ordinary coding work (ADR-0016). Deliberately absent: server-side
# MCP (``mcp-client-*``), Files API, code execution, skills and OAuth betas, and ``context-1m-*``
# (a 1M-token prompt can cost several dollars on its own; add it to ODIN_GATEWAY_ALLOWED_BETAS to
# enable it).
DEFAULT_GATEWAY_BETAS = (
    "claude-code-*",
    "interleaved-thinking-*",
    "context-management-*",
    "effort-*",
    "extended-cache-ttl-*",
    "fine-grained-tool-streaming-*",
    "token-efficient-tools-*",
    "prompt-caching-scope-*",
)
# Tool ``type`` prefixes the gateway refuses: server tools billed outside token usage (the budget
# could not see them) or that reach other systems from Anthropic's side.
DEFAULT_GATEWAY_REFUSED_TOOLS = ("web_search", "web_fetch", "code_execution", "mcp_toolset", "computer")


def memory_bytes(value: str) -> int:
    """Bytes of a validated docker memory value such as ``"512m"``."""
    return int(value[:-1]) * _MEMORY_UNITS[value[-1]]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ODIN_", env_file=".env", extra="ignore")

    env: str = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://odin:odin@localhost:5432/odin"

    # Bearer token protecting the dashboard / admin API. Empty = API refuses all requests.
    api_token: SecretStr = SecretStr("")
    # Where ``odin`` (the API server) listens. Loopback by default: put a reverse proxy or a tunnel
    # (e.g. smee for webhooks) in front, or set 0.0.0.0 deliberately to listen on every interface.
    api_host: str = Field(default="127.0.0.1", min_length=1)
    api_port: int = Field(default=8000, ge=1, le=65535)

    # GitHub
    github_api_url: str = "https://api.github.com"
    # GitHub App identity (ADR-0010). The JWT issuer is the Client ID if set, else the numeric App ID.
    github_app_id: str = ""
    github_app_client_id: str = ""
    # Path to the App's private key (.pem). Relative paths resolve against the working directory.
    github_app_private_key_path: str = ""
    # Empty secret = every webhook is rejected (fail closed).
    github_webhook_secret: SecretStr = SecretStr("")
    # Login of the GitHub account Odin posts as (e.g. "super-coder-odin[bot]"); its own comments never
    # trigger re-evaluation. Empty by default: a real user's login here would silence that user.
    # Empty matches nobody. Without it, intake still recognises Odin's comments by the App ID or the
    # CLARIFICATION_MARKER, but trust decisions (what reaches an agent) use identity only (ADR-0007).
    github_bot_login: str = ""

    # Only comments from the issue author or these GitHub author associations can supply context.
    # Everyone else's comments are ignored for re-evaluation and hidden from the validator (ADR-0007).
    trusted_author_associations: frozenset[str] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

    # Reminder cadence while WAITING_FOR_CONTEXT with no reply: gap before each reminder, in hours.
    # Exponential 1d -> 2d -> 4d, then Odin waits silently with no timeout (ADR-0008).
    clarification_reminder_delays_hours: tuple[int, ...] = (24, 48, 96)

    # Decision 32 (ADR-0022): the GitHub App's installation is the allowlist. A signed
    # ``issues.labeled`` webhook with ODIN_DEFAULT_TRIGGER_LABEL from a repository Odin has no row for
    # registers it with the defaults below, then handles the label as usual. False = only repositories
    # registered through ``POST /api/repositories`` are acted on.
    auto_register_repos: bool = True
    # Optional defence in depth: JSON list of GitHub owner logins (users or organisations) whose
    # repositories may auto-register, compared ignoring case, e.g. ["acme", "acme-labs"]. Empty = any
    # owner the App is installed for. Rows that already exist are not affected.
    auto_register_owners: frozenset[str] = frozenset()

    # Per-repository defaults (overridable on each Repository row). The trigger label is also the
    # label of auto-registered repositories and the API's default for a new repository.
    default_trigger_label: str = "agent"
    default_max_fix_iterations: int = 3

    # Agent-readiness gate (product decision 14, ADR-0015). Before the (paid) context validator,
    # Odin checks the target repo's default branch for an agent guide via the GitHub contents API;
    # without one it posts an explanatory comment and BLOCKs the task. False = no check and no
    # GitHub call at all (no ``context.agent_docs`` event either).
    agent_docs_required: bool = True
    # Paths relative to the repo root (JSON list in the env var). The file name matches ignoring
    # case, directories exactly; only regular files count (not directories, symlinks, submodules).
    # One contents-API listing per distinct directory (plus the root), so keep the list short.
    agent_docs_files: tuple[str, ...] = ("CLAUDE.md", "AGENTS.md", "AGENT.md", ".claude/CLAUDE.md")
    # A file smaller than this does not count (an empty or stub guide). At least 1.
    agent_docs_min_bytes: int = Field(default=200, ge=1, le=1_000_000)
    # Refusal comment template. Empty = the built-in text (domain.agent_docs.DEFAULT_COMMENT_TEMPLATE).
    # Placeholders: {files} (the accepted paths as code spans), {label} (the trigger label as a code
    # span), {min_bytes}; {{ and }} for literal braces. Anything else is rejected at startup.
    agent_docs_comment: str = ""

    # Worker (ADR-0012). ``ODIN_WORKER_*``. Bounds are validated at startup: zero or negative
    # values would make the loop spin, never drain, or retry without delay.
    # A claimed task's lease; the heartbeat renews it every third of this.
    worker_lease_seconds: float = Field(default=300, gt=0)
    # Consecutive transient failures of one step before the task moves to FAILED.
    worker_max_attempts: int = Field(default=8, ge=1)
    # Retry backoff: base * 2**(attempts-1), at least GitHub's retry_after, at most the cap.
    worker_backoff_base_seconds: float = Field(default=30, gt=0)
    worker_backoff_cap_seconds: float = Field(default=3600, gt=0)
    # How long to stop claiming after an App-wide GitHub auth failure.
    worker_app_pause_seconds: float = Field(default=300, gt=0)
    # Process loop (chunk 3c).
    worker_poll_seconds: float = Field(default=2, gt=0)
    worker_concurrency: int = Field(default=4, ge=1)
    # On SIGTERM/SIGINT: how long in-flight steps may finish before they are cancelled.
    worker_shutdown_grace_seconds: float = Field(default=30, ge=0)
    # How often the worker looks for due clarification reminders (ADR-0008).
    worker_reminder_interval_seconds: float = Field(default=60, gt=0)

    # Claude (ADR-0013). Empty key = no ContextValidator: odin-worker does not register the
    # VALIDATING_CONTEXT step (startup warning) and such tasks wait. Never logged.
    anthropic_api_key: SecretStr = SecretStr("")
    # Passed explicitly so an ambient ANTHROPIC_BASE_URL can never redirect the key elsewhere.
    # https only: the key travels to it (from the validator and from the LLM gateway, ADR-0016).
    anthropic_base_url: str = Field(default="https://api.anthropic.com", pattern=r"^https://[^\s@/]+(/[^\s@]*)?$")
    # Per-request timeout. Requests are not streamed; keep context_max_tokens modest.
    anthropic_timeout_seconds: float = Field(default=600, gt=0)
    # SDK-level quick retries (connection errors, 408/409/429/5xx). The worker retries the whole
    # step with backoff on top of this, so keep it low.
    anthropic_max_retries: int = Field(default=1, ge=0, le=5)
    # Models per step (product decision 27). A step's model left unset or empty is ``default_model``
    # (the cheapest: Claude Haiku 5.5, the weakest coder; raise any step as needed). Every model must
    # have a price in ``model_prices`` (startup fails otherwise).
    default_model: str = DEFAULT_MODEL
    # Context validation (spec §4): one structured call per evaluation (``output_config.format`` +
    # ``output_config.effort``, no ``thinking`` parameter: valid on Opus 5.5, Sonnet 5.5, Haiku 5.5).
    context_model: str = ""
    # Opus/Haiku 5.5 think adaptively; effort is the only depth control (API default: medium). xhigh/max
    # are deliberately not allowed: thinking counts toward context_max_tokens (capped at 32000
    # because requests are not streamed), deeper effort makes truncation common, and a truncated
    # answer (stop_reason max_tokens) BLOCKs the task, i.e. every task one by one (ADR-0013).
    context_effort: Literal["low", "medium", "high"] = "medium"
    # Includes thinking tokens. A truncated answer BLOCKs the task, so leave headroom.
    context_max_tokens: int = Field(default=16000, ge=1024, le=32000)

    # Budget (product decisions 15/27, ADR-0016). Per task, across all agents (context validation,
    # developer, QA, review), computed from ``agent.usage`` tokens and the prices below. A
    # repository's ``budget_usd`` overrides it. 0 = no model call at all.
    task_budget_usd: float = Field(default=5.0, ge=0, le=10_000)
    # Prices per model, US dollars per million tokens (JSON object in the env var). Every model
    # Odin may call (the step models, the sandbox's allowed models) must have one: startup fails
    # otherwise. A dated snapshot ID (``<id>-YYYYMMDD``) uses its alias's price. Optional
    # prompt-length tier: ``above_tokens`` plus ``above_input``/``above_output``/
    # ``above_cache_write_5m``/``above_cache_write_1h``/``above_cache_read`` (domain.pricing).
    model_prices: dict[str, dict[str, float]] = Field(default_factory=lambda: dict(DEFAULT_MODEL_PRICES))
    # Comment posted when a task's budget is used up (BLOCKED). Empty = the built-in text.
    # Placeholders: {spent}, {budget} (dollars, two decimals), {label} (trigger label as a code span).
    budget_exhausted_comment: str = ""

    # Developer agent (product decisions 18/27; chunk 6b): Claude Code inside the sandbox, talking
    # only to the per-run LLM gateway (ADR-0016). Empty = ``default_model``.
    developer_model: str = ""
    # QA agent (chunk 7, ADR-0018): a second Claude Code run that checks the developer's work.
    qa_model: str = ""
    # Senior reviewer (chunk 8, ADR-0019): a third Claude Code run, after QA approved. Empty =
    # ``default_model``.
    reviewer_model: str = ""
    # Models the gateway lets the sandbox use (JSON list). Empty = the developer, QA and reviewer
    # models. When set, it must contain all three.
    developer_allowed_models: tuple[str, ...] = ()
    # Wall-clock limit of one Claude Code run in the sandbox. Reaching it stops the run like an
    # exhausted budget: the work so far is pushed, a comment explains, the task is BLOCKED.
    developer_timeout_seconds: float = Field(default=3600, gt=0, le=6 * 3600)
    # ``claude --max-turns``: agentic turns per run (same outcome as the time limit when reached).
    developer_max_turns: int = Field(default=200, ge=1, le=10_000)
    # Author and committer of the commits made in the sandbox (Claude Code's and Odin's own
    # "work in progress" commit). Set them to the GitHub App's bot identity
    # (``<app-user-id>+<app-slug>[bot]@users.noreply.github.com``) to have commits attributed to it.
    developer_git_name: str = Field(default="Odin", min_length=1, max_length=100, pattern=r"^[^\x00-\x1f<>\n]+$")
    developer_git_email: str = Field(
        default="odin@users.noreply.github.com", min_length=3, max_length=200, pattern=r"^[^\s<>@]+@[^\s<>@]+$"
    )
    # Comment when a developer run stops before finishing (budget, time or turn limit; decision 20).
    # Empty = built-in text. Placeholders: {reason}, {spent}, {budget}, {progress}, {label}.
    developer_stopped_comment: str = ""
    # Comment when a run finished without a new commit (earlier runs' commits on a resumed branch do
    # not count). Empty = built-in text.
    # Placeholder: {label}.
    developer_no_changes_comment: str = ""
    # Comment when GitHub rejected the push by policy (workflow files without the Workflows
    # permission, push protection, file size, a ruleset, a pre-receive hook; the task is BLOCKED, no
    # retry). Empty = built-in text. Placeholders: {reason} (Odin's fixed phrase for the kind of
    # rejection, never GitHub's message), {label}.
    developer_push_rejected_comment: str = ""
    # Decision 22: Odin never re-runs Claude Code by itself. Comment when a run failed after Claude
    # Code started (an error, an interrupted run) or its work could not be pushed (the push failed
    # for good or after all its tries): the work so far is pushed if possible, then BLOCKED. Empty =
    # built-in text. Placeholders: {reason} (Odin's fixed phrase), {spent}, {budget}, {progress},
    # {label}.
    developer_failed_comment: str = ""
    # Decision 23: an issue edit never starts Claude Code. Comment when the context re-check after an
    # edit passes: the task goes to BLOCKED and a maintainer re-adds the label to continue. Empty =
    # built-in text. Placeholders: {progress} (Odin's sentence about the branch), {label}.
    edit_relabel_comment: str = ""
    # Decision 22: the push of a run's branch is retried inside the step (the bundle only exists
    # there), never by re-running Claude Code: this many tries in all for a transient failure
    # (network, timeout, GitHub 5xx), this many seconds apart. Then: comment + BLOCKED.
    developer_push_attempts: int = Field(default=3, ge=1, le=10)
    developer_push_retry_seconds: float = Field(default=10, ge=0, le=300)

    # QA agent and the developer <-> QA loop (chunk 7, product decisions 24-26, ADR-0018).
    # Wall-clock and turn limits of one QA Claude Code run (reaching either: comment + BLOCKED).
    qa_timeout_seconds: float = Field(default=1800, gt=0, le=6 * 3600)
    qa_max_turns: int = Field(default=100, ge=1, le=10_000)
    # Odin runs the checks itself (zero tokens) before the QA agent: each one's time limit.
    qa_check_timeout_seconds: float = Field(default=900, gt=0, le=6 * 3600)
    # How much of a check's output (its end) Odin keeps as evidence and shows the developer.
    qa_output_tail_chars: int = Field(default=3000, ge=200, le=50_000)
    # The QA agent's JSON report is refused if larger than this (it is sandbox-written: untrusted).
    qa_report_max_bytes: int = Field(default=256 * 1024, ge=4096, le=4 * 1024 * 1024)
    # The developer's closing summary passed to QA is cut to this many characters.
    qa_summary_max_chars: int = Field(default=4000, ge=200, le=50_000)
    # Comment when the fix-round limit (repository ``max_fix_iterations``) is reached with blocking
    # findings open: BLOCKED. Empty = built-in text. Placeholders: {rounds}, {findings} (Odin's list
    # of the open findings, sanitised), {progress}, {label}.
    qa_round_limit_comment: str = ""
    # Comment when the operator's per-repository checks are invalid (so there are none to run): BLOCKED.
    # Placeholder: {label}.
    qa_no_checks_comment: str = ""
    # Comment when checks fail because of the environment, not the code (spec §6): BLOCKED.
    # Placeholders: {checks} (the failing check names as code spans), {label}.
    qa_environment_comment: str = ""

    # Robust agent reports (decision 33, ADR-0023). When a QA or review agent finished normally but its
    # report is missing or invalid, Odin asks the same agent, in the same sandbox and before teardown,
    # to rewrite only the report file (``--resume`` of its session when possible), giving it Odin's
    # validation errors: at most this many follow-up calls (0 = off: the report_invalid failure at
    # once). Each call has its own turn and wall-clock limit; the run's gateway and budget apply.
    report_repair_attempts: int = Field(default=2, ge=0, le=5)
    report_repair_max_turns: int = Field(default=15, ge=1, le=1000)
    report_repair_timeout_seconds: float = Field(default=600, gt=0, le=3600)

    # Senior reviewer (chunk 8, ADR-0019): wall-clock and turn limits of one review Claude Code run
    # (reaching either: comment + BLOCKED, never re-run). Its report uses ``qa_report_max_bytes``.
    reviewer_timeout_seconds: float = Field(default=1800, gt=0, le=6 * 3600)
    reviewer_max_turns: int = Field(default=100, ge=1, le=10_000)
    # Items of each list of QA's summary (Odin's checks, QA's checks, gaps, non-blocking findings)
    # shown to the reviewer; the rest is left out.
    reviewer_qa_items: int = Field(default=20, ge=1, le=200)

    # The pull request (chunk 9, product decisions 25/28/29, ADR-0020). Title and body templates
    # (empty = built-in). Title placeholders: {title} (the issue's title, made plain), {number}.
    # Body placeholders: {link} (the issue link line), {summary}, {requirements}, {files}, {checks},
    # {qa}, {review}, {rounds}, {limitations}, {cost}; all Odin-rendered, agent text neutralised.
    pr_title_template: str = ""
    pr_body_template: str = ""
    # How the body links the issue: a closing keyword (the issue closes when the PR is merged into
    # the default branch) or "Refs" (linked only).
    pr_issue_keyword: Literal["Closes", "Fixes", "Resolves", "Refs"] = "Closes"
    # The body is cut (at a line, with a note) to stay under this; GitHub's limit is 65536.
    pr_body_max_chars: int = Field(default=60_000, ge=2000, le=65_536)
    # Items listed per section (files, checks, findings, gaps); the rest are counted.
    pr_list_items: int = Field(default=20, ge=1, le=200)
    # The developer's summary in the body is cut to this many characters.
    pr_summary_max_chars: int = Field(default=3000, ge=200, le=20_000)
    # Issue comment linking the new PR. Placeholders: {link}, {sha}.
    pr_created_comment: str = ""
    # Odin's final checks failed on the approved commit (no PR, BLOCKED). Placeholders: {checks},
    # {progress}, {label}.
    pr_checks_failed_comment: str = ""
    # The G2 gate refused the PR (BLOCKED). Placeholders: {reasons}, {progress}, {label}.
    pr_gate_refused_comment: str = ""
    # Decision 28: before posting, Odin lists the issue's comments updated since the task's latest
    # state change minus this margin (clock skew between Odin and GitHub).
    comment_lookup_margin_seconds: float = Field(default=600, ge=0, le=86_400)

    # Claude Code, the developer agent's CLI (ADR-0017). The worker downloads this pinned version's
    # standalone Linux binary once (verified against the release manifest's SHA-256) into the cache
    # and copies it into each sandbox; the sandbox itself never downloads it.
    claude_code_version: str = Field(default="2.1.332", pattern=r"^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}$")
    # Release bucket: ``<url>/<version>/manifest.json`` and ``<url>/<version>/<platform>/claude``.
    claude_code_dist_url: str = Field(
        default="https://downloads.claude.ai/claude-code-releases", pattern=r"^https://[^\s@]+[^/\s@]$"
    )
    # Host directory for the downloaded binaries. Empty = ``$XDG_CACHE_HOME/odin/claude-code``
    # (``~/.cache/odin/claude-code``). About 400 MB per version and platform.
    claude_code_cache_dir: str = ""
    claude_code_download_timeout_seconds: float = Field(default=900, gt=0, le=3600)

    # Per-run LLM gateway (ADR-0016). ``ODIN_GATEWAY_*``. One container per task run on the run's
    # internal network; it holds the Anthropic key, forwards to ODIN_ANTHROPIC_BASE_URL (https)
    # through the egress proxy and refuses requests once the run's budget is spent.
    # Default: a local tag built from the bundled Dockerfile (``src/odin/gateway/Dockerfile``).
    gateway_image: str = Field(default="odin-llm-gateway:py3.12-trixie", pattern=_IMAGE)
    # Missing image: true = build it from the bundled Dockerfile; false = docker pull it.
    gateway_build: bool = True
    # Non-root uid/gid the gateway runs as; it owns the key file (0400).
    gateway_uid: int = Field(default=10001, ge=1, le=65535)
    gateway_gid: int = Field(default=10001, ge=1, le=65535)
    gateway_port: int = Field(default=8080, ge=1024, le=65535)
    gateway_memory: str = Field(default="256m", pattern=_MEMORY)
    gateway_cpus: float = Field(default=1.0, gt=0, le=64)
    gateway_pids_limit: int = Field(default=64, ge=16, le=65536)
    gateway_ready_timeout_seconds: float = Field(default=30, gt=0, le=600)
    # Metered requests forwarded at once. Each is admitted only if its worst-case cost fits what is
    # left after the others' reservations, so more slots mean more parallelism, not more overshoot.
    gateway_max_concurrent_requests: int = Field(default=1, ge=1, le=64)
    # Requests of any kind the gateway handles at once, body reading
    # included; the rest wait. With the body limit it bounds the gateway's memory (about
    # open requests x 2 x body limit, plus one JSON parse): raise ODIN_GATEWAY_MEMORY with them.
    gateway_max_open_requests: int = Field(default=4, ge=1, le=64)
    # Request bodies larger than this are refused (413) before they are read. Claude Code's
    # requests are a few MB at most with a 200k-token context.
    gateway_max_request_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=512 * 1024 * 1024)
    # ``max_tokens`` above this is lowered to it: bounds what one (overshooting) response can cost.
    gateway_max_output_tokens: int = Field(default=32000, ge=1024, le=256_000)
    # ``max_tokens`` is never lowered below this to fit the budget: a smaller answer is useless to
    # the agent, so the gateway answers 402 (over budget) instead. At most MAX_OUTPUT_TOKENS.
    gateway_min_output_tokens: int = Field(default=2048, ge=1, le=256_000)
    # ``retry-after`` of the gateway's retryable 503 (its count_tokens call failed, or in-flight
    # requests did not settle in time). Claude Code stops retrying when this is above 60.
    gateway_retry_after_seconds: int = Field(default=10, ge=1, le=60)
    # How long a request that doesn't fit waits for in-flight requests to settle (only with
    # ODIN_GATEWAY_MAX_CONCURRENT_REQUESTS > 1) before that retryable 503.
    gateway_admission_timeout_seconds: float = Field(default=300, gt=0, le=3600)
    # Log rotation of the gateway container (json-file driver ``max-size``/``max-file``); an empty
    # size leaves the Docker daemon's default driver and options.
    gateway_log_max_size: str = Field(default="10m", pattern=r"^([1-9][0-9]{0,5}[kmg])?$")
    gateway_log_max_file: int = Field(default=3, ge=1, le=100)
    # One upstream request (a long streamed answer included).
    gateway_upstream_timeout_seconds: float = Field(default=900, gt=0, le=3600)
    # After the sandbox hangs up mid-stream, the gateway keeps reading the API's stream (without
    # relaying it) up to this long to learn the real usage; past it, the request is billed
    # conservatively (input + max_tokens of output). Still bounded by the upstream timeout.
    gateway_drain_timeout_seconds: float = Field(default=300, gt=0, le=3600)
    # ``anthropic-beta`` values forwarded (JSON list; ``x-*`` = prefix). Others are stripped.
    gateway_allowed_betas: tuple[str, ...] = DEFAULT_GATEWAY_BETAS
    # Requests declaring a tool whose ``type`` starts with one of these are refused (JSON list).
    gateway_refused_tool_types: tuple[str, ...] = DEFAULT_GATEWAY_REFUSED_TOOLS

    # Sandbox (ADR-0014). ``ODIN_SANDBOX_*``. One Docker container per task run; nothing from the
    # host (env, files, Docker socket, credentials) is passed in.
    sandbox_docker_binary: str = Field(default="docker", min_length=1)
    sandbox_git_binary: str = Field(default="git", min_length=1)
    # Non-root uid/gid inside the container; they own the workspace and home directories.
    sandbox_uid: int = Field(default=1000, ge=1, le=65535)
    sandbox_gid: int = Field(default=1000, ge=1, le=65535)
    sandbox_workspace_dir: str = Field(default="/workspace", pattern=_CONTAINER_DIR)
    sandbox_home_dir: str = Field(default="/home/odin", pattern=_CONTAINER_DIR)
    # Prefix of container/network labels (``<prefix>.managed``, ``.task``, ``.worker``, ``.created``,
    # ``.proxy``, ``.egress``) and names (``<prefix>-task-<id>-<run>``, ``<prefix>-run-<id>-<run>``,
    # ``<prefix>-sandbox-proxy``, ``<prefix>-sandbox-egress``). The startup sweep only touches its
    # own prefix, and Odin refuses to replace a same-named object without its label.
    sandbox_label_prefix: str = Field(default="odin", pattern=r"^[a-z][a-z0-9-]{0,29}$")
    # docker --memory (swap disabled: --memory-swap is the same value), e.g. "4g", "512m". A unit is
    # required and the value must be at least 64m.
    sandbox_memory: str = Field(default="4g", pattern=_MEMORY)
    sandbox_cpus: float = Field(default=2.0, gt=0, le=64)
    sandbox_pids_limit: int = Field(default=512, ge=32, le=65536)
    # ``--ulimit nofile`` (soft = hard) for sandbox containers.
    sandbox_nofile_limit: int = Field(default=65536, ge=256, le=1048576)
    # ``--storage-opt size=`` for the container's writable layer (e.g. "20g"). Empty = not set.
    # Only some storage drivers support it (overlay2 needs xfs with pquota); docker create fails
    # otherwise. Without it a command can fill the Docker host's disk (ADR-0014 residual risks).
    sandbox_storage_size: str = Field(default="", pattern=_STORAGE)
    # Default timeout of one command in the workspace (install, tests).
    sandbox_exec_timeout_seconds: float = Field(default=1800, gt=0, le=6 * 3600)
    # Tail of stdout/stderr kept per command (each stream).
    sandbox_output_limit_bytes: int = Field(default=65536, ge=1024, le=10 * 1024 * 1024)
    # read_file / write_file size cap, and the exported bundle's cap.
    sandbox_max_file_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=1024**3)
    sandbox_max_bundle_bytes: int = Field(default=200 * 1024 * 1024, ge=1024, le=4 * 1024**3)
    # ``docker create`` (may pull the image), the host-side clone, every other docker CLI call.
    sandbox_create_timeout_seconds: float = Field(default=900, gt=0, le=3600)
    sandbox_clone_timeout_seconds: float = Field(default=600, gt=0, le=3600)
    sandbox_docker_timeout_seconds: float = Field(default=120, gt=0, le=3600)
    # odin-worker removes this prefix's containers older than this at startup.
    sandbox_max_age_seconds: float = Field(default=86400, ge=600)
    sandbox_sweep_on_start: bool = True
    # The ``git --version`` check run in every new container.
    sandbox_probe_timeout_seconds: float = Field(default=60, gt=0, le=3600)
    # Where host-side clones are staged (deleted right after the copy). Empty = system temp dir.
    sandbox_tmp_dir: str = ""
    # Git host for clones (the token is sent as a header to this origin only, so https only).
    sandbox_git_base_url: str = Field(default="https://github.com", pattern=r"^https://[^/@\s]+/?$")

    # Sandbox network (ADR-0014 "Network"). ``proxy`` (default): each run gets its own
    # ``--internal`` Docker network (no route out, no external DNS) and reaches the internet only
    # through one shared Squid egress proxy that allows the ports below and refuses the blocked
    # CIDRs after DNS resolution (so the Docker host, Odin's Postgres, cloud metadata and other
    # sandboxes are unreachable). ``none``: the internal network without the proxy (no network at
    # all). ``open``: the default bridge, as before: UNSAFE, the sandbox can reach the Docker host's
    # published ports and other containers.
    sandbox_network_mode: Literal["proxy", "none", "open"] = "proxy"
    # Must provide ``/usr/sbin/squid`` (Squid >= 5; tested with 6.13) and the user below; Odin copies
    # in its own config. The default is a local tag built from Odin's bundled Dockerfile
    # (``src/odin/sandbox/proxy/Dockerfile``, Debian trixie's squid) when it is missing.
    sandbox_proxy_image: str = Field(default="odin-sandbox-proxy:trixie", pattern=_IMAGE)
    # When the proxy image is missing locally: true = build it from the bundled Dockerfile under
    # that tag (``docker build --pull``); false = ``docker pull`` it (set false for a registry image).
    sandbox_proxy_build: bool = True
    # Non-root user the proxy runs as (name or uid:gid inside the proxy image).
    sandbox_proxy_user: str = Field(default="proxy", pattern=r"^[a-z0-9_][a-z0-9_.:-]{0,63}$")
    sandbox_proxy_port: int = Field(default=3128, ge=1024, le=65535)
    # Destination ports the proxy allows (plain HTTP and CONNECT). JSON list in the env var.
    sandbox_proxy_allowed_ports: tuple[int, ...] = Field(default=(80, 443), min_length=1)
    # Ports a CONNECT tunnel may target (must also be allowed above). JSON list.
    sandbox_proxy_connect_ports: tuple[int, ...] = Field(default=(443,), min_length=1)
    # Destination networks the proxy refuses after resolving the name. JSON list in the env var.
    # Add the Docker host's own public address on Linux hosts that have one.
    sandbox_proxy_blocked_cidrs: tuple[str, ...] = Field(default=DEFAULT_BLOCKED_CIDRS, min_length=1)
    # Names the proxy refuses before resolving (".x" = x and its subdomains). JSON list.
    sandbox_proxy_blocked_domains: tuple[str, ...] = (".docker.internal", ".localhost")
    sandbox_proxy_memory: str = Field(default="256m", pattern=_MEMORY)
    sandbox_proxy_cpus: float = Field(default=1.0, gt=0, le=64)
    sandbox_proxy_pids_limit: int = Field(default=256, ge=32, le=65536)
    # Squid's ``max_filedescriptors`` and the proxy's ``--ulimit nofile`` (bounds concurrent
    # connections of all sandboxes; each one costs memory within PROXY_MEMORY).
    sandbox_proxy_max_filedescriptors: int = Field(default=65536, ge=1024, le=1048576)
    # How long a newly started proxy may take to listen.
    sandbox_proxy_ready_timeout_seconds: float = Field(default=30, gt=0, le=600)
    # The startup sweep removes proxies (of any configuration) that serve no run network and are
    # older than this. A proxy is named after its configuration, so a settings change or a rebuilt
    # image starts a new proxy while the old one drains.
    sandbox_proxy_gc_grace_seconds: float = Field(default=3600, ge=0)
    # Log rotation of the proxy container (json-file ``max-size``/``max-file``); an empty size
    # leaves the Docker daemon's default. Applies to proxies created from then on.
    sandbox_proxy_log_max_size: str = Field(default="10m", pattern=r"^([1-9][0-9]{0,5}[kmg])?$")
    sandbox_proxy_log_max_file: int = Field(default=3, ge=1, le=100)
    # The repository-declared sandbox (product decision 31, ADR-0021). Each repository keeps, on its
    # default branch, ``<ODIN_REPO_ENV_DIR>/<ODIN_REPO_DOCKERFILE>`` (the environment) and
    # ``<ODIN_REPO_ENV_DIR>/<ODIN_REPO_CHECKS_FILE>`` (``install`` + ``[checks]``). Odin reads both
    # only from the default branch, never from its working branch. The readiness gate refuses a
    # repository without them (comment + BLOCKED, zero tokens).
    repo_env_dir: str = ".odin"
    repo_dockerfile: str = Field(default="Dockerfile", pattern=_FILE_NAME)
    repo_checks_file: str = Field(default="checks.toml", pattern=_FILE_NAME)
    # Size cap of the Dockerfile and of the checks file (each), and of the whole build context (every
    # file under ODIN_REPO_ENV_DIR together). The file cap stays under the GitHub contents API's 1 MB
    # limit for inline content (the gate reads both files through it, review R5).
    repo_env_file_max_bytes: int = Field(default=256 * 1024, ge=1024, le=1_000_000)
    repo_env_context_max_bytes: int = Field(default=50 * 1024 * 1024, ge=1024, le=4 * 1024**3)
    # Refusal comment when a file is missing or invalid. Empty = the built-in text (with an example
    # of both files). Placeholders: {problems} (Odin's list), {dockerfile}, {checks_file}, {env_dir},
    # {label} (code spans).
    repo_env_comment: str = ""
    # The image built from a repository's Dockerfile is tagged ``<ODIN_SANDBOX_ENV_IMAGE>:<hash>``
    # (hash of the clone URL and the default branch's ODIN_REPO_ENV_DIR tree) and reused while those
    # files don't change. Old tags are not removed by Odin.
    sandbox_env_image: str = Field(default="odin-sandbox-env", pattern=r"^[a-z0-9]+([._-][a-z0-9]+)*$")
    # ``docker build`` of a repository's Dockerfile (runs on the host's Docker daemon; not a fix
    # round: a failure is a comment + BLOCKED).
    sandbox_build_timeout_seconds: float = Field(default=1800, gt=0, le=6 * 3600)
    # How much of a failed build's output (its end, scrubbed) is kept in the task's event.
    sandbox_build_log_tail_chars: int = Field(default=3000, ge=200, le=50_000)
    # ``docker build --pull`` on a cache miss: base images are refreshed, and a ``FROM`` can't resolve
    # to an image that exists only on this host (another repository's env image, Odin's proxy or
    # gateway image). Part of the image tag, so changing it rebuilds.
    sandbox_build_pull: bool = True
    # Comment when the build fails. Empty = built-in text. Placeholders: {reason} (Odin's phrase),
    # {dockerfile}, {label} (code spans).
    sandbox_build_failed_comment: str = ""

    @field_validator("auto_register_owners", mode="before")
    @classmethod
    def _auto_register_owners(cls, value: object) -> frozenset[str]:
        return normalize_owners(value)

    @field_validator("default_trigger_label")
    @classmethod
    def _default_trigger_label(cls, value: str) -> str:
        return check_trigger_label(value)

    @field_validator("agent_docs_files")
    @classmethod
    def _agent_doc_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return normalize_doc_paths(value)

    @field_validator("agent_docs_comment")
    @classmethod
    def _agent_docs_comment(cls, value: str) -> str:
        return check_comment_template(value)

    @model_validator(mode="after")
    def _agent_docs_configured(self) -> "Settings":
        if self.agent_docs_required and not self.agent_docs_files:
            raise ValueError("ODIN_AGENT_DOCS_FILES needs at least one path while ODIN_AGENT_DOCS_REQUIRED is true")
        template = self.agent_docs_comment if self.agent_docs_comment.strip() else DEFAULT_COMMENT_TEMPLATE
        if worst_case_comment_length(template, self.agent_docs_files) > MAX_RENDERED_COMMENT_CHARS:
            raise ValueError(
                "ODIN_AGENT_DOCS_COMMENT rendered with ODIN_AGENT_DOCS_FILES can exceed GitHub's comment "
                f"limit ({MAX_RENDERED_COMMENT_CHARS} characters)"
            )
        return self

    @field_validator("model_prices")
    @classmethod
    def _prices(cls, value: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
        for model, price in value.items():
            if not MODEL_ID_RE.fullmatch(model):
                raise ValueError(f"invalid model ID {model[:100]!r}")
            ModelPrice.from_mapping(price)
        return value

    @field_validator("default_model")
    @classmethod
    def _model_id(cls, value: str) -> str:
        if not MODEL_ID_RE.fullmatch(value):
            raise ValueError("invalid model ID")
        return value

    @field_validator("developer_model", "context_model", "qa_model", "reviewer_model")
    @classmethod
    def _step_model_id(cls, value: str) -> str:
        value = value.strip()
        if value and not MODEL_ID_RE.fullmatch(value):
            raise ValueError("invalid model ID")
        return value

    @model_validator(mode="after")
    def _step_models_default(self) -> "Settings":
        """Decision 27: a step's model left unset or empty is ``default_model``."""
        for name in ("context_model", "developer_model", "qa_model", "reviewer_model"):
            if not getattr(self, name):
                setattr(self, name, self.default_model)
        return self

    @field_validator("repo_env_dir")
    @classmethod
    def _repo_env_dir(cls, value: str) -> str:
        try:
            return check_doc_path(value)
        except ValueError as exc:  # same rules as a doc path, but name the setting (review R6)
            raise ValueError(str(exc).replace("agent doc path", "ODIN_REPO_ENV_DIR")) from None

    @field_validator("repo_env_comment")
    @classmethod
    def _repo_env_comment(cls, value: str) -> str:
        return check_template(value, REPO_ENV_PLACEHOLDERS, "ODIN_REPO_ENV_COMMENT")

    @field_validator("sandbox_build_failed_comment")
    @classmethod
    def _build_failed_comment(cls, value: str) -> str:
        return check_template(value, BUILD_FAILED_PLACEHOLDERS, "ODIN_SANDBOX_BUILD_FAILED_COMMENT")

    def repo_env_comment_template(self) -> str:
        return self.repo_env_comment if self.repo_env_comment.strip() else DEFAULT_REPO_ENV_COMMENT

    def build_failed_comment_template(self) -> str:
        text = self.sandbox_build_failed_comment
        return text if text.strip() else DEFAULT_BUILD_FAILED_COMMENT

    def repo_env_paths(self) -> EnvPaths:
        """The repository's sandbox paths (the one place they are built, review simplification 2)."""
        return EnvPaths.of(self.repo_env_dir, self.repo_dockerfile, self.repo_checks_file)

    @field_validator("qa_round_limit_comment")
    @classmethod
    def _round_limit_comment(cls, value: str) -> str:
        return check_template(value, ROUND_LIMIT_PLACEHOLDERS, "ODIN_QA_ROUND_LIMIT_COMMENT")

    @field_validator("qa_no_checks_comment")
    @classmethod
    def _no_checks_comment(cls, value: str) -> str:
        return check_template(value, NO_CHECKS_PLACEHOLDERS, "ODIN_QA_NO_CHECKS_COMMENT")

    @field_validator("qa_environment_comment")
    @classmethod
    def _environment_comment(cls, value: str) -> str:
        return check_template(value, ENVIRONMENT_PLACEHOLDERS, "ODIN_QA_ENVIRONMENT_COMMENT")

    @field_validator("pr_title_template")
    @classmethod
    def _pr_title(cls, value: str) -> str:
        return check_template(value, TITLE_PLACEHOLDERS, "ODIN_PR_TITLE_TEMPLATE")

    @field_validator("pr_body_template")
    @classmethod
    def _pr_body(cls, value: str) -> str:
        return check_template(value, BODY_PLACEHOLDERS, "ODIN_PR_BODY_TEMPLATE")

    @field_validator("pr_created_comment")
    @classmethod
    def _pr_created(cls, value: str) -> str:
        return check_template(value, CREATED_PLACEHOLDERS, "ODIN_PR_CREATED_COMMENT")

    @field_validator("pr_checks_failed_comment")
    @classmethod
    def _pr_checks_failed(cls, value: str) -> str:
        return check_template(value, CHECKS_FAILED_PLACEHOLDERS, "ODIN_PR_CHECKS_FAILED_COMMENT")

    @field_validator("pr_gate_refused_comment")
    @classmethod
    def _pr_gate_refused(cls, value: str) -> str:
        return check_template(value, GATE_REFUSED_PLACEHOLDERS, "ODIN_PR_GATE_REFUSED_COMMENT")

    def pr_title(self) -> str:
        return self.pr_title_template if self.pr_title_template.strip() else DEFAULT_TITLE

    def pr_body(self) -> str:
        return self.pr_body_template if self.pr_body_template.strip() else DEFAULT_BODY

    def pr_created_template(self) -> str:
        return self.pr_created_comment if self.pr_created_comment.strip() else DEFAULT_CREATED_COMMENT

    def pr_checks_failed_template(self) -> str:
        text = self.pr_checks_failed_comment
        return text if text.strip() else DEFAULT_CHECKS_FAILED_COMMENT

    def pr_gate_refused_template(self) -> str:
        text = self.pr_gate_refused_comment
        return text if text.strip() else DEFAULT_GATE_REFUSED_COMMENT

    def round_limit_comment_template(self) -> str:
        return self.qa_round_limit_comment if self.qa_round_limit_comment.strip() else DEFAULT_ROUND_LIMIT_COMMENT

    def no_checks_comment_template(self) -> str:
        return self.qa_no_checks_comment if self.qa_no_checks_comment.strip() else DEFAULT_NO_CHECKS_COMMENT

    def environment_comment_template(self) -> str:
        return self.qa_environment_comment if self.qa_environment_comment.strip() else DEFAULT_ENVIRONMENT_COMMENT

    @field_validator("developer_allowed_models")
    @classmethod
    def _model_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not MODEL_ID_RE.fullmatch(v) for v in value):
            raise ValueError("invalid model ID")
        return tuple(dict.fromkeys(value))

    @field_validator("gateway_allowed_betas")
    @classmethod
    def _betas(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not BETA_PATTERN_RE.fullmatch(v) for v in value):
            raise ValueError("beta entries are lowercase names, optionally ending in *")
        return value

    @field_validator("gateway_refused_tool_types")
    @classmethod
    def _tool_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not re.fullmatch(r"^[a-z][a-z0-9_]{0,63}$", v) for v in value):
            raise ValueError("tool type prefixes are lowercase names")
        return value

    @field_validator("budget_exhausted_comment")
    @classmethod
    def _budget_comment(cls, value: str) -> str:
        return check_budget_comment_template(value)

    @field_validator("developer_stopped_comment")
    @classmethod
    def _stopped_comment(cls, value: str) -> str:
        return check_template(value, STOPPED_PLACEHOLDERS, "ODIN_DEVELOPER_STOPPED_COMMENT")

    @field_validator("developer_no_changes_comment")
    @classmethod
    def _no_changes_comment(cls, value: str) -> str:
        return check_template(value, NO_CHANGES_PLACEHOLDERS, "ODIN_DEVELOPER_NO_CHANGES_COMMENT")

    @field_validator("developer_failed_comment")
    @classmethod
    def _failed_comment(cls, value: str) -> str:
        return check_template(value, FAILED_PLACEHOLDERS, "ODIN_DEVELOPER_FAILED_COMMENT")

    @field_validator("edit_relabel_comment")
    @classmethod
    def _edit_relabel_comment(cls, value: str) -> str:
        return check_template(value, EDIT_RELABEL_PLACEHOLDERS, "ODIN_EDIT_RELABEL_COMMENT")

    def edit_relabel_comment_template(self) -> str:
        text = self.edit_relabel_comment
        return text if text.strip() else DEFAULT_EDIT_RELABEL_COMMENT

    @field_validator("developer_push_rejected_comment")
    @classmethod
    def _push_rejected_comment(cls, value: str) -> str:
        return check_template(value, PUSH_REJECTED_PLACEHOLDERS, "ODIN_DEVELOPER_PUSH_REJECTED_COMMENT")

    def push_rejected_comment_template(self) -> str:
        text = self.developer_push_rejected_comment
        return text if text.strip() else DEFAULT_PUSH_REJECTED_COMMENT

    def failed_comment_template(self) -> str:
        text = self.developer_failed_comment
        return text if text.strip() else DEFAULT_FAILED_COMMENT

    def stopped_comment_template(self) -> str:
        return self.developer_stopped_comment if self.developer_stopped_comment.strip() else DEFAULT_STOPPED_COMMENT

    def no_changes_comment_template(self) -> str:
        text = self.developer_no_changes_comment
        return text if text.strip() else DEFAULT_NO_CHANGES_COMMENT

    @model_validator(mode="after")
    def _models_priced(self) -> "Settings":
        allowed = self.developer_allowed_models
        if allowed and self.developer_model not in allowed:
            raise ValueError("ODIN_DEVELOPER_MODEL must be one of ODIN_DEVELOPER_ALLOWED_MODELS")
        if allowed and self.qa_model not in allowed:
            raise ValueError("ODIN_QA_MODEL must be one of ODIN_DEVELOPER_ALLOWED_MODELS (the sandbox runs it)")
        if allowed and self.reviewer_model not in allowed:
            raise ValueError("ODIN_REVIEWER_MODEL must be one of ODIN_DEVELOPER_ALLOWED_MODELS (the sandbox runs it)")
        prices = self.price_table()
        for model in (self.context_model, *self.developer_models()):
            try:
                price_for(model, prices)
            except UnknownModelPrice:
                raise ValueError(f"ODIN_MODEL_PRICES has no price for {model}") from None
        return self

    @model_validator(mode="after")
    def _sandbox_outlives_a_run(self) -> "Settings":
        """A worker's startup sweep removes this prefix's sandboxes older than
        ``sandbox_max_age_seconds``, whoever runs them (QA-6b F6). It must never catch a live
        developer run: its age bound is the longest a run may take (clone, create, Claude Code
        download, the run itself, and a margin of ten docker calls for the rest)."""
        # The QA step (ADR-0018): install, at most MAX_CHECKS checks, then the QA agent.
        # Both read-only agents may get report repair calls after their run (ADR-0023); a resumed call
        # that fails to start is retried once as a fresh call within the same attempt.
        repairs = (
            2
            * self.report_repair_attempts
            * (self.report_repair_timeout_seconds + 4 * self.sandbox_docker_timeout_seconds)
        )
        qa_run = (
            self.sandbox_exec_timeout_seconds + MAX_CHECKS * self.qa_check_timeout_seconds + self.qa_timeout_seconds
            + repairs
        )  # fmt: skip
        # The review step (ADR-0019): install, then the reviewer agent.
        review_run = self.sandbox_exec_timeout_seconds + self.reviewer_timeout_seconds + repairs
        longest = (
            self.sandbox_clone_timeout_seconds
            + self.sandbox_build_timeout_seconds
            + self.sandbox_create_timeout_seconds
            + self.claude_code_download_timeout_seconds
            + max(self.developer_timeout_seconds, qa_run, review_run)
            + 10 * self.sandbox_docker_timeout_seconds
        )
        if self.sandbox_max_age_seconds <= longest:
            raise ValueError(
                f"ODIN_SANDBOX_MAX_AGE_SECONDS must exceed the longest developer, QA or review run ({longest:.0f} s: "
                "ODIN_DEVELOPER_TIMEOUT_SECONDS, the install, check and QA timeouts, or the install and reviewer "
                "timeouts, the report repair calls (ODIN_REPORT_REPAIR_ATTEMPTS x "
                "ODIN_REPORT_REPAIR_TIMEOUT_SECONDS), plus the clone, build, create, "
                "download and docker timeouts), or the startup sweep could remove a running sandbox"
            )
        return self

    @model_validator(mode="after")
    def _gateway_output_floor(self) -> "Settings":
        if self.gateway_min_output_tokens > self.gateway_max_output_tokens:
            raise ValueError("ODIN_GATEWAY_MIN_OUTPUT_TOKENS must not exceed ODIN_GATEWAY_MAX_OUTPUT_TOKENS")
        return self

    def price_table(self) -> dict[str, ModelPrice]:
        return {m: ModelPrice.from_mapping(p) for m, p in self.model_prices.items()}

    def developer_models(self) -> tuple[str, ...]:
        """Models the LLM gateway allows the sandbox (``developer_allowed_models``, else the developer,
        QA and reviewer models: all three run in sandboxes behind the gateway)."""
        return self.developer_allowed_models or tuple(
            dict.fromkeys((self.developer_model, self.qa_model, self.reviewer_model))
        )

    def budget_comment_template(self) -> str:
        return self.budget_exhausted_comment if self.budget_exhausted_comment.strip() else DEFAULT_BUDGET_COMMENT

    @field_validator("sandbox_memory", "sandbox_proxy_memory", "gateway_memory")
    @classmethod
    def _memory_floor(cls, value: str) -> str:
        if memory_bytes(value) < MIN_MEMORY_BYTES:
            raise ValueError("must be at least 64m")
        return value

    @field_validator("sandbox_proxy_allowed_ports", "sandbox_proxy_connect_ports")
    @classmethod
    def _ports(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(not 1 <= p <= 65535 for p in value):
            raise ValueError("ports must be 1-65535")
        return tuple(sorted(set(value)))

    @field_validator("sandbox_proxy_blocked_cidrs")
    @classmethod
    def _cidrs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # Normalised (``str(ip_network)``), so only digits, '.', ':', '/' reach the proxy config.
        nets = [ipaddress.ip_network(v.strip(), strict=True) for v in value]
        if any(n.version == 6 and n.overlaps(IPV4_MAPPED) for n in nets):
            raise ValueError("a range covering ::ffff:0:0/96 would block all of IPv4 in Squid")
        # Squid silently keeps only one of two overlapping ranges, which can drop the wider one
        # (re-review N1): refuse overlaps instead of guessing which the operator meant.
        for i, a in enumerate(nets):
            for b in nets[i + 1 :]:
                if a.version == b.version and a.overlaps(b):
                    raise ValueError(f"blocked CIDRs {a} and {b} overlap; Squid would ignore one of them")
        return tuple(str(n) for n in nets)

    @field_validator("sandbox_proxy_blocked_domains")
    @classmethod
    def _domains(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        out = tuple(v.strip().lower() for v in value)
        if any(not DOMAIN_RE.fullmatch(v) for v in out):
            raise ValueError("invalid domain name")
        return out

    def is_own_app(self, app_id: object) -> bool:
        """True only if ``app_id`` is this App's numeric ID (``github_app_id`` set and numeric)."""
        configured = self.github_app_id.strip()
        if not configured.isdigit() or not isinstance(app_id, int) or isinstance(app_id, bool):
            return False
        return app_id == int(configured)

    def is_bot_login(self, login: str | None) -> bool:
        """True only for Odin's own configured login. An empty setting or login never matches."""
        return bool(self.github_bot_login) and bool(login) and login == self.github_bot_login


@lru_cache
def get_settings() -> Settings:
    return Settings()
