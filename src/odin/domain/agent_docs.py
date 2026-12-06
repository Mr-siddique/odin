"""Agent-readiness gate (product decision 14, ADR-0015): pure rules, no I/O.

A target repository must describe itself for coding agents with at least one non-empty agent doc
(``CLAUDE.md``, ``AGENTS.md``, ...). The paths, the minimum size and the refusal comment are
operator settings (``ODIN_AGENT_DOCS_*``); this module validates them and decides readiness.
"""

import string
import unicodedata
from collections.abc import Iterable, Sequence
from typing import Protocol

MAX_DOC_PATH_CHARS = 255
MAX_DOC_PATHS = 20
MAX_COMMENT_TEMPLATE_CHARS = 4000
# The only placeholders a comment template may use (``{name}``, no conversion or format spec).
TEMPLATE_FIELDS = frozenset({"files", "label", "min_bytes"})

# The built-in refusal comment (``ODIN_AGENT_DOCS_COMMENT`` empty). Rendered after
# ``CLARIFICATION_MARKER``; ``files`` and ``label`` arrive as markdown code spans.
DEFAULT_COMMENT_TEMPLATE = (
    "Odin can't work on this repository yet: it has no agent guide of at least {min_bytes} bytes. Add {files} "
    "to the default branch (paths are relative to the repository root) describing the project for "
    "coding agents: what it is, how to install, test and run it, where the code lives, and its conventions "
    "(it can link to more docs). A coding agent can write it with Odin's `prompts/setup-target-repo.sh`. "
    "Then a maintainer can remove and re-add the {label} label to try again."
)


class SizedFile(Protocol):
    @property
    def path(self) -> str: ...

    @property
    def size(self) -> int: ...


def check_doc_path(path: str) -> str:
    """A configured agent-doc path: relative, ``/``-separated, no empty/``.``/``..`` segments, no
    leading ``/``, no backslash, no control/format characters, no surrounding whitespace, at most
    ``MAX_DOC_PATH_CHARS``. Returned unchanged; raises ``ValueError``."""
    if not path or len(path) > MAX_DOC_PATH_CHARS:
        raise ValueError(f"agent doc path must be 1-{MAX_DOC_PATH_CHARS} characters")
    if path != path.strip():
        raise ValueError(f"agent doc path {path!r} has surrounding whitespace")
    # Only single ASCII spaces: the refusal comment shows paths as code spans, which collapse
    # whitespace runs, so it would name a different file than the gate looks for (QA-R1).
    if "`" in path:
        # Paths are shown as code spans; a backtick would need longer fences (review L1) and no
        # real agent guide is named with one.
        raise ValueError(f"agent doc path {path!r} contains a backtick")
    if any(ch.isspace() and ch != " " for ch in path) or "  " in path:
        raise ValueError(f"agent doc path {path!r} has whitespace other than single spaces")
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in path) or "\\" in path:
        raise ValueError(f"agent doc path {path!r} contains a control character or a backslash")
    if path.startswith("/"):
        raise ValueError(f"agent doc path {path!r} must be relative to the repository root")
    if any(seg in ("", ".", "..") for seg in path.split("/")):
        raise ValueError(f"agent doc path {path!r} has an empty, '.' or '..' segment")
    return path


def normalize_doc_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Validate each path and drop duplicates (same directory, file name ignoring case), in order."""
    seen: set[tuple[str, str]] = set()
    out: list[str] = []
    for path in paths:
        check_doc_path(path)
        directory, _, name = path.rpartition("/")
        key = (directory, name.casefold())
        if key not in seen:
            seen.add(key)
            out.append(path)
    if len(out) > MAX_DOC_PATHS:
        raise ValueError(f"at most {MAX_DOC_PATHS} agent doc paths")
    return tuple(out)


def check_comment_template(template: str) -> str:
    """Accept only ``{files}``, ``{label}`` and ``{min_bytes}`` (``{{``/``}}`` for literal braces).

    Positional (``{}``, ``{0}``), attribute/index (``{files.x}``, ``{label[0]}``), unknown names,
    conversions (``!r``) and format specs (``:>10``) are rejected, so rendering can never reach an
    object's attributes. Malformed braces raise too. Returns the template unchanged."""
    if len(template) > MAX_COMMENT_TEMPLATE_CHARS:
        raise ValueError(f"comment template is longer than {MAX_COMMENT_TEMPLATE_CHARS} characters")
    for _literal, field, spec, conversion in string.Formatter().parse(template):
        if field is None:
            continue
        if field not in TEMPLATE_FIELDS:
            raise ValueError(
                f"comment template placeholder {{{field}}} is not allowed; use only "
                + ", ".join(f"{{{f}}}" for f in sorted(TEMPLATE_FIELDS))
            )
        if spec or conversion:
            raise ValueError(f"comment template placeholder {{{field}}} must not have a conversion or format spec")
    return template


# GitHub rejects comment bodies over 65,536 characters (422). Leave room for the marker line.
MAX_RENDERED_COMMENT_CHARS = 60_000
# Upper bounds used to check a template at settings load. Paths contain no backticks, so a path's
# code span adds 2 characters; the label (``Repository.trigger_label``, String(100)) may contain
# backticks: fences of up to 101 backticks plus a padding space on each side; " or " is the longest
# separator; min_bytes has at most 7 digits (settings bound).
TRIGGER_LABEL_MAX_CHARS = 100
_WORST_LABEL_CHARS = TRIGGER_LABEL_MAX_CHARS + 2 * (TRIGGER_LABEL_MAX_CHARS + 1) + 2
_PATH_SPAN_OVERHEAD = 2


def worst_case_comment_length(template: str, paths: Iterable[str]) -> int:
    """An upper bound of the rendered refusal comment for ``paths`` (QA-R3, review L1)."""
    files = " or ".join("x" * (len(p) + _PATH_SPAN_OVERHEAD) for p in paths)
    return len(render_comment_template(template, files=files, label="x" * _WORST_LABEL_CHARS, min_bytes=9_999_999))


def render_comment_template(template: str, *, files: str, label: str, min_bytes: int) -> str:
    """Fill a template accepted by ``check_comment_template`` (re-checked here)."""
    return check_comment_template(template).format(files=files, label=label, min_bytes=min_bytes)


def ready_docs[F: SizedFile](found: Sequence[F], min_bytes: int) -> list[F]:
    """The found agent docs that count: at least ``min_bytes`` bytes."""
    return [f for f in found if f.size >= min_bytes]
