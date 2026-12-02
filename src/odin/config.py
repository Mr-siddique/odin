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
    github_token: SecretStr = SecretStr("")
    # Empty secret = every webhook is rejected (fail closed).
    github_webhook_secret: SecretStr = SecretStr("")
    # Login of the GitHub account Odin posts as; its own comments never trigger re-evaluation.
    github_bot_login: str = "odin-bot"

    # Only comments from the issue author or these GitHub author associations can supply context.
    # Everyone else's comments are ignored for re-evaluation and hidden from the validator (ADR-0007).
    trusted_author_associations: frozenset[str] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

    # Reminder cadence while WAITING_FOR_CONTEXT with no reply: gap before each reminder, in hours.
    # Exponential 1d -> 2d -> 4d, then Odin waits silently with no timeout (ADR-0008).
    clarification_reminder_delays_hours: tuple[int, ...] = (24, 48, 96)

    # Per-repository defaults (overridable on each Repository row).
    default_trigger_label: str = "agent"
    default_max_fix_iterations: int = 3


@lru_cache
def get_settings() -> Settings:
    return Settings()
