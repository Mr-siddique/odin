"""Repository names, branch names and trigger labels (decision 32, ADR-0022). Pure: no I/O.

Shared by the API (``POST/PATCH /api/repositories``), ``Settings`` (``ODIN_DEFAULT_TRIGGER_LABEL``),
webhook intake (auto-registration) and the sandbox clone, so every path accepts the same values.
"""

import re
from typing import TypeGuard

# GitHub's label name limit.
MAX_LABEL_CHARS = 50

# A branch name Odin passes to git: no leading dash or dot, no spaces, refspec or shell characters.
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
# "owner/repo" as GitHub allows it: owner up to 39 characters (letters, digits, dashes, not leading),
# repo up to 100 of letters, digits, ``.``, ``_`` and ``-``. One slash, no query or encoded bytes.
_FULL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")


def check_trigger_label(value: str) -> str:
    """The stripped label, or ValueError: 1-50 printable characters (GitHub's limit)."""
    value = value.strip()
    if not value or len(value) > MAX_LABEL_CHARS or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError(f"trigger label must be 1-{MAX_LABEL_CHARS} printable characters")
    return value


def is_valid_branch_name(value: object) -> TypeGuard[str]:
    """True for a branch name Odin may hand to git (``sandbox.clone`` refuses anything else)."""
    return isinstance(value, str) and _BRANCH_RE.fullmatch(value) is not None and ".." not in value


def is_plain_full_name(value: object) -> TypeGuard[str]:
    """True for a plain ``owner/repo`` that Odin can clone (``github_clone_source``) and look up."""
    if not isinstance(value, str) or not _FULL_NAME_RE.fullmatch(value) or ".." in value:
        return False
    return value.split("/", 1)[1] != "."


def github_id(value: object) -> int | None:
    """A GitHub numeric id from a payload (``installation.id``, ``repository.id``): a positive int,
    never a bool, float or string. Anything else is None."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    return value


_OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")


def normalize_owners(owners: object) -> frozenset[str]:
    """``ODIN_AUTO_REGISTER_OWNERS``: GitHub owner logins, lower-cased. ValueError for anything that
    isn't a login (so a typo such as ``acme/shop`` fails at startup instead of matching nothing)."""
    if isinstance(owners, str) or not isinstance(owners, (set, frozenset, list, tuple)):
        raise ValueError("ODIN_AUTO_REGISTER_OWNERS must be a JSON list of GitHub owner logins")
    result: set[str] = set()
    for owner in owners:
        if not isinstance(owner, str) or not _OWNER_RE.fullmatch(owner.strip()):
            raise ValueError(f"invalid GitHub owner login in ODIN_AUTO_REGISTER_OWNERS: {owner!r}")
        result.add(owner.strip().lower())
    return frozenset(result)


def owner_allowed(full_name: str, owners: frozenset[str]) -> bool:
    """True if ``owners`` is empty (any owner) or holds ``full_name``'s owner, ignoring case."""
    return not owners or full_name.split("/", 1)[0].lower() in owners
