"""Who may supply issue context (ADR-0007).

Only the issue author and repository insiders can answer clarifications or change requirements.
Comments from anyone else neither trigger re-evaluation nor reach the context validator, which
closes the easiest prompt-injection / requirement-hijack path on public repositories.
"""

from collections.abc import Iterable


def is_trusted_commenter(
    *, login: str, author_association: str | None, issue_author: str, trusted_associations: Iterable[str]
) -> bool:
    if login and login == issue_author:
        return True
    return (author_association or "NONE").upper() in set(trusted_associations)
