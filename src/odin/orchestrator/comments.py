"""Shared helpers for comments Odin posts on issues."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings
from odin.db.models import Clarification, Task, TaskTransition
from odin.github.client import GitHubGateway, IssueComment, PullRequest
from odin.github.writes import OwnComment, OwnPull, Posted, post_marker, post_once
from odin.services.tasks import ensure_not_superseded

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


@dataclass(frozen=True)
class CommentScope:
    """Where a comment's marker is valid (decision 28): the task's latest transition (0 if none),
    and the earliest time a comment of this scope can carry (``since`` for the listing, the
    transition's time minus ``ODIN_COMMENT_LOOKUP_MARGIN_SECONDS`` for clock skew; None = all)."""

    scope: int
    since: datetime | None


async def comment_scope(session: AsyncSession, task_id: int, margin_seconds: float) -> CommentScope:
    row = (
        await session.execute(
            select(TaskTransition.id, TaskTransition.created_at)
            .where(TaskTransition.task_id == task_id)
            .order_by(TaskTransition.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None:
        return CommentScope(0, None)
    at = row.created_at if row.created_at.tzinfo is not None else row.created_at.replace(tzinfo=UTC)  # SQLite
    return CommentScope(row.id, at - timedelta(seconds=margin_seconds))


def own_comment(settings: Settings) -> OwnComment:
    def own(comment: IssueComment) -> bool:
        return is_odin_identity(settings, login=comment.author, via_app_id=comment.via_app_id)

    return own


def own_pull(settings: Settings) -> OwnPull:
    """Odin opened this pull request (identity only, like ``own_comment``)."""

    def own(pull: PullRequest) -> bool:
        return is_odin_identity(settings, login=pull.author, via_app_id=pull.via_app_id)

    return own


async def post_task_comment(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int, body: str,
    purpose: str,
) -> Posted:  # fmt: skip
    """Every Odin comment of a step goes through here (decision 28, ADR-0020): the task's version is
    checked (``TaskSuperseded``: nothing posted), then the comment is posted once per task, scope
    (latest transition) and ``purpose``: an existing comment by Odin's identity with the same marker
    is reused, also after an ambiguous failure (``Posted.body`` is then the text on GitHub)."""
    scope = await comment_scope(session, task.id, settings.comment_lookup_margin_seconds)
    await ensure_not_superseded(session, task.id, claimed_version)
    return await post_once(
        github, task.repository.full_name, task.issue_number, body, post_marker(task.id, scope.scope, purpose),
        own=own_comment(settings), since=scope.since,
    )  # fmt: skip


async def post_and_record(
    session: AsyncSession, task: Task, github: GitHubGateway, settings: Settings, claimed_version: int, body: str,
    kind: str, *, purpose: str | None = None, questions_hash: str | None = None,
) -> Posted:  # fmt: skip
    """``post_task_comment`` (``purpose`` defaults to ``kind``) and the ``Clarification`` row of what
    is actually on GitHub: a reused comment keeps its own text, and no ``questions_hash`` (that
    hash would describe questions nobody saw)."""
    posted = await post_task_comment(session, task, github, settings, claimed_version, body, purpose or kind)
    session.add(Clarification(task_id=task.id, kind=kind, github_comment_id=posted.comment_id, body=posted.body,
                              questions_hash=None if posted.reused else questions_hash))  # fmt: skip
    return posted


def code_span(text: str) -> str:
    """Operator config (a label, a file path) as one inline code span, shown verbatim.

    Only whitespace is collapsed (one line). CommonMark: a code span opened by N backticks may
    contain shorter runs, so the fence is one longer than the longest run, padded if it has any."""
    text = " ".join(text.split())
    fence = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if "`" in text else ""
    return f"{fence}{pad}{text}{pad}{fence}"
