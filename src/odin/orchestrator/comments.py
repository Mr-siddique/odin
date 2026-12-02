"""Shared helpers for comments Odin posts on issues."""

from odin.db.models import Task

# Hidden marker on every comment Odin posts, so its own comments never trigger re-evaluation.
CLARIFICATION_MARKER = "<!-- odin:clarification -->"


def comment_link(task: Task, comment_id: int | None) -> str:
    return f"{task.issue_url}#issuecomment-{comment_id}" if comment_id and task.issue_url else "the comment above"
