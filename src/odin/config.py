"""Application settings, loaded from environment variables prefixed with ``ODIN_``."""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ODIN_", env_file=".env", extra="ignore")

    env: str = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://odin:odin@localhost:5432/odin"

    # Bearer token protecting the dashboard / admin API. Empty = API refuses all requests.
    api_token: SecretStr = SecretStr("")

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
    # Empty matches nobody; CLARIFICATION_MARKER remains the primary self-detection.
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

    # Worker (ADR-0012). ``ODIN_WORKER_*``.
    # A claimed task's lease; the heartbeat renews it every third of this.
    worker_lease_seconds: float = 300
    # Consecutive transient failures of one step before the task moves to FAILED.
    worker_max_attempts: int = 8
    # Retry backoff: base * 2**(attempts-1), at least GitHub's retry_after, at most the cap.
    worker_backoff_base_seconds: float = 30
    worker_backoff_cap_seconds: float = 3600
    # How long to stop claiming after an App-wide GitHub auth failure.
    worker_app_pause_seconds: float = 300
    # Process loop (chunk 3c).
    worker_poll_seconds: float = 2
    worker_concurrency: int = 4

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
