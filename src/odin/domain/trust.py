"""Who may supply issue context (ADR-0007) and who may start a task by comment (ADR-0010).

Only the issue author and repository insiders can answer clarifications or change requirements.
Comments from anyone else neither trigger re-evaluation nor reach the context validator, which
closes the easiest prompt-injection / requirement-hijack path on public repositories.
"""

import re
from collections.abc import Iterable

# An HTML comment as GitHub's Markdown hides it: ``<!-->`` and ``<!--->`` included, and an
# unclosed ``<!--`` hides the rest of the text (an HTML block that never ends).
_HTML_COMMENT = re.compile(r"<!--(?:-?>|.*?-->|.*\Z)", re.DOTALL)


def is_trusted_commenter(
    *, login: str, author_association: str | None, issue_author: str, trusted_associations: Iterable[str]
) -> bool:
    if login and login == issue_author:
        return True
    return (author_association or "NONE").upper() in set(trusted_associations)


def can_start_task(*, author_association: str | None, trusted_associations: frozenset[str]) -> bool:
    """Only repository insiders may start a task with ``/odin``. Being the issue author is not
    enough (unlike replying): anyone can open an issue and then command Odin on it."""
    return (author_association or "NONE").upper() in trusted_associations


def strip_html_comments(text: str) -> str:
    """``text`` without HTML comments (``<!-- ... -->``). GitHub does not render them, so a triager
    never sees what they say; agents must not get what the triager can't see (hidden
    instructions). Applied to the issue body and every comment before they reach an agent prompt.
    Errs toward hiding: an unclosed ``<!--`` drops the rest, even where GitHub would show it."""
    return _HTML_COMMENT.sub("", text)
