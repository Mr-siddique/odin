"""The pull request Odin opens (chunk 9, ADR-0020): templates, placeholders and the title. Pure.

Templates are operator configuration (``ODIN_PR_*``). They are filled only with values Odin rendered
and made safe (``orchestrator.pr_body``): agent and issue text there is already neutralised.
"""

import re
import unicodedata

from odin.domain.developer import check_template

# GitHub refuses PR titles over 256 characters.
MAX_TITLE_CHARS = 256

TITLE_PLACEHOLDERS = frozenset({"title", "number"})
BODY_PLACEHOLDERS = frozenset(
    {"link", "summary", "requirements", "files", "checks", "qa", "review", "rounds", "limitations", "cost"}
)
CREATED_PLACEHOLDERS = frozenset({"link", "sha"})
CHECKS_FAILED_PLACEHOLDERS = frozenset({"checks", "progress", "label"})
GATE_REFUSED_PLACEHOLDERS = frozenset({"reasons", "progress", "label"})

DEFAULT_TITLE = "{title}"
DEFAULT_BODY = (
    "{link}\n\n"
    "This pull request was opened by Odin. Its QA and senior review agents approved this exact commit; "
    "Odin re-ran the checks on it before opening the pull request. Odin never merges: a maintainer "
    "reviews and merges.\n\n"
    "## Summary and approach\n\n{summary}\n\n"
    "## Requirements it implements\n\n{requirements}\n\n"
    "## Files changed\n\n{files}\n\n"
    "## Checks\n\n{checks}\n\n"
    "## QA\n\n{qa}\n\n"
    "## Review\n\n{review}\n\n"
    "## Fix rounds\n\n{rounds}\n\n"
    "## Known limitations\n\n{limitations}\n\n"
    "## Cost\n\n{cost}"
)
DEFAULT_CREATED_COMMENT = (
    "Odin opened a pull request for this issue: {link}. Its QA and senior review agents approved commit "
    "{sha}, and Odin's own run of the checks passed on it. Odin does not merge pull requests; a maintainer "
    "reviews and merges it."
)
DEFAULT_CHECKS_FAILED_COMMENT = (
    "Odin did not open a pull request: its final run of the checks failed on the approved commit ({checks}), "
    "although they passed in QA on that same commit. That usually means a flaky test or a problem in the "
    "test environment rather than the change itself (the output is in Odin's task log). {progress} A "
    "maintainer can look into it, then remove and re-add the {label} label to try again: that runs the "
    "developer, QA and review agents again (it costs tokens)."
)
DEFAULT_GATE_REFUSED_COMMENT = (
    "Odin did not open a pull request because its approval gate refused it:\n\n{reasons}\n\n{progress} "
    "A maintainer can remove and re-add the {label} label to try again: that runs the developer, QA and "
    "review agents again (it costs tokens)."
)


def stale_pr_note(number: int) -> str:
    """Added to the comment of a step that closed Odin's earlier, now stale pull request (ADR-0020:
    an open Odin PR exists only while its task is PR_CREATED)."""
    return (
        f"\n\nOdin closed its earlier pull request #{number} for this issue: it no longer matches approved "
        "work. Odin opens a new one once its QA and review agents approve again."
    )


# Visible characters only, one line; GitHub cross-references and mentions neutralised with a
# zero-width joiner (the title is plain text on GitHub, so no HTML or Markdown escaping).
_INVISIBLE = frozenset({"Cc", "Cf"})
_MENTION = re.compile(r"@(?=[A-Za-z0-9_-])")
_REF = re.compile(r"#(?=[0-9])")
_GH_REF = re.compile(r"\b(GH-)(?=[0-9])", re.IGNORECASE)
_ZWJ = "‍"


def plain_title(text: str) -> str:
    """Issue text as a PR title fragment: one line, no invisible characters, mentions and issue
    references neutralised (they would notify people or cross-reference other issues)."""
    text = "".join(ch for ch in " ".join(text.split()) if unicodedata.category(ch) not in _INVISIBLE)
    text = _REF.sub("#" + _ZWJ, text)
    text = _GH_REF.sub(lambda m: m.group(1) + _ZWJ, text)
    return _MENTION.sub("@" + _ZWJ, text).strip()


def render_title(template: str, *, issue_title: str, number: int) -> str:
    """The PR title from ``ODIN_PR_TITLE_TEMPLATE`` (``{title}`` = the issue's title, made plain;
    ``{number}`` = the issue number), at most ``MAX_TITLE_CHARS``; the issue number if empty."""
    title = plain_title(issue_title) or f"Issue {number}"
    text = check_template(template, TITLE_PLACEHOLDERS, "PR title").format(title=title, number=number)
    text = " ".join(text.split())
    return text if len(text) <= MAX_TITLE_CHARS else text[: MAX_TITLE_CHARS - 1].rstrip() + "…"


def render_created(template: str, *, link: str, sha: str) -> str:
    return check_template(template, CREATED_PLACEHOLDERS, "PR-created comment").format(link=link, sha=sha)


def render_checks_failed(template: str, *, checks: str, progress: str, label: str) -> str:
    """``checks``: the failing check names, already code spans."""
    return check_template(template, CHECKS_FAILED_PLACEHOLDERS, "PR checks-failed comment").format(
        checks=checks, progress=progress, label=label
    )


def render_gate_refused(template: str, *, reasons: str, progress: str, label: str) -> str:
    """``reasons``: Odin's gate reasons as a Markdown list (Odin's own strings)."""
    return check_template(template, GATE_REFUSED_PLACEHOLDERS, "PR gate-refused comment").format(
        reasons=reasons, progress=progress, label=label
    )
