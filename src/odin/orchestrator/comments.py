"""Shared helpers for comments Odin posts on issues."""

from odin.config import Settings
from odin.db.models import Task

# Hidden marker on every comment Odin posts, so its own comments never trigger re-evaluation.
# Anyone can type it (it is invisible on GitHub), so it is NOT proof of authorship: use it only to
# avoid re-triggering, never for a trust decision (``is_odin_identity``).
CLARIFICATION_MARKER = "<!-- odin:clarification -->"


def is_odin_identity(settings: Settings, *, login: str | None, via_app_id: object) -> bool:
    """Odin's own action, by identity only: performed via this GitHub App
    (``performed_via_github_app.id`` == ``ODIN_GITHUB_APP_ID``) or by the configured bot login.

    Use this for every trust decision (which comments reach an agent, what is labelled as Odin's
    own history). The body is deliberately not consulted (ADR-0007)."""
    return settings.is_own_app(via_app_id) or settings.is_bot_login(login)


def is_odin_authored(settings: Settings, *, login: str | None, via_app_id: object, body: str | None) -> bool:
    """Must not re-trigger Odin: ``is_odin_identity``, or the body carries ``CLARIFICATION_MARKER``.

    Only for intake's self-detection, which works even without ``ODIN_GITHUB_BOT_LOGIN``. A false
    positive there only means a comment is ignored (an outsider forging the marker is untrusted
    anyway, and a trusted user's comment with the marker merely fails to re-trigger). Never use it to
    decide what an agent may see.
    """
    return is_odin_identity(settings, login=login, via_app_id=via_app_id) or CLARIFICATION_MARKER in (body or "")


def comment_link(task: Task, comment_id: int | None) -> str:
    return f"{task.issue_url}#issuecomment-{comment_id}" if comment_id and task.issue_url else "the comment above"
