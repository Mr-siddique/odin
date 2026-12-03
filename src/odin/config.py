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
    normalize_doc_paths,
    worst_case_comment_length,
)

# A docker image reference: no whitespace, never starting with '-' (so it is never read as a flag).
IMAGE_PATTERN = r"^[a-z0-9][A-Za-z0-9._:/@-]{0,254}$"
_IMAGE = IMAGE_PATTERN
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

    # Per-repository defaults (overridable on each Repository row).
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
    anthropic_base_url: str = "https://api.anthropic.com"
    # Per-request timeout. Requests are not streamed; keep context_max_tokens modest.
    anthropic_timeout_seconds: float = Field(default=600, gt=0)
    # SDK-level quick retries (connection errors, 408/409/429/5xx). The worker retries the whole
    # step with backoff on top of this, so keep it low.
    anthropic_max_retries: int = Field(default=1, ge=0, le=5)
    # Context validation (spec §4): one structured call per evaluation.
    context_model: str = "claude-opus-5-5"
    # Opus 5.5 always thinks; effort is the only depth control (API default: medium). xhigh/max
    # are deliberately not allowed: thinking counts toward context_max_tokens (capped at 32000
    # because requests are not streamed), deeper effort makes truncation common, and a truncated
    # answer (stop_reason max_tokens) BLOCKs the task, i.e. every task one by one (ADR-0013).
    context_effort: Literal["low", "medium", "high"] = "medium"
    # Includes thinking tokens. A truncated answer BLOCKs the task, so leave headroom.
    context_max_tokens: int = Field(default=16000, ge=1024, le=32000)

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
    # Per-stack images (each must contain git and /bin/sh) and default commands. A command left
    # unset uses the built-in default that adapts to the repo's markers (e.g. ``npm ci`` only
    # with a lockfile, ``./gradlew`` when present); an empty value means "no default command".
    # Per-repository overrides (Repository.sandbox_image / install_command / test_command) win.
    sandbox_image_go: str = Field(default="golang:1.25-trixie", pattern=_IMAGE)
    sandbox_image_python: str = Field(default="python:3.12-trixie", pattern=_IMAGE)
    sandbox_image_maven: str = Field(default="maven:3.9-eclipse-temurin-21", pattern=_IMAGE)
    sandbox_image_gradle: str = Field(default="gradle:8.14-jdk21", pattern=_IMAGE)
    sandbox_image_node: str = Field(default="node:24-trixie", pattern=_IMAGE)
    sandbox_image_react_native: str = Field(default="node:24-trixie", pattern=_IMAGE)
    sandbox_image_generic: str = Field(default="buildpack-deps:trixie", pattern=_IMAGE)
    sandbox_install_go: str | None = None
    sandbox_install_python: str | None = None
    sandbox_install_maven: str | None = None
    sandbox_install_gradle: str | None = None
    sandbox_install_node: str | None = None
    sandbox_install_react_native: str | None = None
    sandbox_install_generic: str | None = None
    sandbox_test_go: str | None = None
    sandbox_test_python: str | None = None
    sandbox_test_maven: str | None = None
    sandbox_test_gradle: str | None = None
    sandbox_test_node: str | None = None
    sandbox_test_react_native: str | None = None
    sandbox_test_generic: str | None = None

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

    @field_validator("sandbox_memory", "sandbox_proxy_memory")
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
