"""Shared helpers for comments Odin posts on issues."""

from odin.config import Settings
from odin.db.models import Task

# Hidden marker on every comment Odin posts, so its own comments never trigger re-evaluation.
CLARIFICATION_MARKER = "<!-- odin:clarification -->"


def is_odin_authored(settings: Settings, *, login: str | None, via_app_id: object, body: str | None) -> bool:
    """Self-detection that works even without ``ODIN_GITHUB_BOT_LOGIN`` configured.

    Odin's own if any holds: the action was performed via this GitHub App
    (``performed_via_github_app.id`` == ``ODIN_GITHUB_APP_ID``), the login is the configured bot
    login, or the body carries ``CLARIFICATION_MARKER``.
    """
    return settings.is_own_app(via_app_id) or settings.is_bot_login(login) or CLARIFICATION_MARKER in (body or "")


def comment_link(task: Task, comment_id: int | None) -> str:
    return f"{task.issue_url}#issuecomment-{comment_id}" if comment_id and task.issue_url else "the comment above"
