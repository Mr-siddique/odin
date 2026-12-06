"""Developer step rules (chunk 6b, ADR-0017): how a run ended and what Odin says about it.

Pure: no I/O. Comment templates are operator configuration (``ODIN_DEVELOPER_*_COMMENT``) filled
only with Odin-produced values (numbers, fixed phrases, a branch name and the trigger label as code
spans), never with issue, repository or model text.
"""

import string
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

MAX_TEMPLATE_CHARS = 2000


class RunEnd(StrEnum):
    """How a Claude Code run ended, as Odin classifies it."""

    COMPLETED = "completed"  # Claude Code reported success
    BUDGET = "budget"  # the LLM gateway refused a request for budget reasons (decision 20)
    TIMEOUT = "timeout"  # ODIN_DEVELOPER_TIMEOUT_SECONDS reached; Odin killed the run
    MAX_TURNS = "max_turns"  # ODIN_DEVELOPER_MAX_TURNS reached
    FAILED = "failed"  # anything else: Claude Code errored (API errors after retries, crash, ...)


# Ends that stop the task with the work so far pushed, a comment and BLOCKED (decision 20 and, by
# the same logic, the time and turn limits: retrying would only spend the budget again).
LIMIT_ENDS = frozenset({RunEnd.BUDGET, RunEnd.TIMEOUT, RunEnd.MAX_TURNS})

STOPPED_PLACEHOLDERS = frozenset({"reason", "spent", "budget", "progress", "label"})
NO_CHANGES_PLACEHOLDERS = frozenset({"label"})
PUSH_REJECTED_PLACEHOLDERS = frozenset({"reason", "label"})
FAILED_PLACEHOLDERS = frozenset({"reason", "spent", "budget", "progress", "label"})
EDIT_RELABEL_PLACEHOLDERS = frozenset({"progress", "label"})

DEFAULT_STOPPED_COMMENT = (
    "Odin stopped working on this issue before it finished: {reason}. It has spent ${spent} of its "
    "${budget} budget. {progress} No pull request was opened. A maintainer can raise the repository's "
    "budget or limits if needed, then remove and re-add the {label} label to continue."
)
DEFAULT_NO_CHANGES_COMMENT = (
    "Odin worked on this issue but made no new change, so there is nothing new to review. If a code change "
    "is needed, edit the issue to describe it more precisely; a maintainer can then remove and re-add the "
    "{label} label to try again."
)

DEFAULT_PUSH_REJECTED_COMMENT = (
    "Odin worked on this issue, but GitHub refused to accept its branch: {reason}. Nothing was pushed and "
    "no pull request was opened. Once the cause is dealt with (or the issue is edited so the change avoids "
    "it), a maintainer can remove and re-add the {label} label to try again."
)

DEFAULT_FAILED_COMMENT = (
    "Odin stopped working on this issue: {reason}. It has spent ${spent} of its ${budget} budget. {progress} "
    "No pull request was opened, and Odin will not run its agents again by itself. A maintainer can "
    "remove and re-add the {label} label to try again."
)

# Decision 23: an issue edit never starts Claude Code. When the re-check after an edit passes, Odin
# posts this and BLOCKS; re-adding the label resumes from the branch.
DEFAULT_EDIT_RELABEL_COMMENT = (
    "The issue changed, so Odin checked it again. It is clear enough to work on, but an edit does not "
    "start Odin's developer agent by itself. {progress} A maintainer can remove and re-add the {label} "
    "label to let Odin continue."
)

# Why a run ended in the failed comment (decision 22: no automatic re-run of Claude Code). Keys are
# ``PendingOutcome.failure`` / ``push_failed`` values in ``orchestrator.develop``; fixed phrases.
FAILURE_REASONS = {
    "agent_error": "the developer agent (Claude Code) ended with an error",
    "interrupted": (
        "its run was interrupted (the worker stopped or lost the task while the developer agent was working)"
    ),
    "export_error": (
        "its work could not be saved from the sandbox (for example the change is larger than Odin accepts, "
        "or the worker's disk failed)"
    ),
    "push_error": "its work could not be pushed to GitHub",
    # The QA step (chunk 7, ADR-0018).
    "qa_error": "the QA agent (Claude Code) ended with an error",
    "qa_interrupted": (
        "its QA run was interrupted (the worker stopped or lost the task while the QA agent was working)"
    ),
    "qa_report_invalid": "the QA agent did not produce a valid report",
    "branch_moved": (
        "its branch no longer points at the commit Odin's developer pushed (someone else pushed to it), and "
        "Odin only approves the commit it made"
    ),
    # The senior review step (chunk 8, ADR-0019).
    "reviewer_error": "the senior reviewer agent (Claude Code) ended with an error",
    "reviewer_interrupted": (
        "its review was interrupted (the worker stopped or lost the task while the reviewer agent was working)"
    ),
    "reviewer_report_invalid": "the senior reviewer agent did not produce a valid report",
    "qa_approval_missing": (
        "its senior review only starts on a commit Odin's QA approved for the current requirements, and the "
        "branch's commit has no such approval"
    ),
    # The PR step (chunk 9, ADR-0020).
    "pr_branch_moved": (
        "its branch no longer points at the commit its QA and senior review agents approved (someone else "
        "pushed to it or deleted it), and Odin only opens a pull request for the approved commit"
    ),
    "pr_foreign": (
        "an open pull request from its branch already exists that Odin did not open, and Odin never takes "
        "over someone else's pull request (close it, then try again)"
    ),
}

# ``{reason}`` of the push-rejected comment, per ``sandbox.push.REJECTION_KINDS``: fixed phrases, never
# GitHub's own message (it can quote repository paths and commit text; that goes to the event only).
PUSH_REJECTION_REASONS = {
    "workflows": (
        "the change edits GitHub Actions workflow files (`.github/workflows/`), which Odin's GitHub App "
        "may not push without the **Workflows** permission. Either grant the App that permission (read "
        "and write; see the security note in Odin's README first) or edit the issue so the change does "
        "not need workflow files"
    ),
    "secret": "GitHub push protection found what looks like a secret in the change",
    "large_file": "the change contains a file larger than GitHub accepts",
    "ruleset": "a repository rule or branch protection does not allow this push",
    "hook": "a pre-receive hook on the server declined the push",
    "other": "the server rejected the push (the details are in Odin's task log)",
}


def check_template(template: str, allowed: Iterable[str], setting: str) -> str:
    """Accept only the ``allowed`` ``{name}`` placeholders (no positional fields, attribute or
    index access, conversions or format specs; ``{{``/``}}`` for braces), at most
    ``MAX_TEMPLATE_CHARS``. Empty = the built-in text. Returns the template unchanged."""
    names = frozenset(allowed)
    if len(template) > MAX_TEMPLATE_CHARS:
        raise ValueError(f"{setting} is longer than {MAX_TEMPLATE_CHARS} characters")
    try:
        fields = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"invalid {setting}: {exc}") from None
    for _, name, spec, conversion in fields:
        if name is None:
            continue
        if name not in names or spec or conversion:
            shown = ", ".join("{" + n + "}" for n in sorted(names))
            raise ValueError(f"{setting} placeholders are {shown} only ({{{{ }}}} for braces)")
    return template


def stop_reason_text(end: RunEnd, *, timeout_seconds: float, max_turns: int, agent: str = "") -> str:
    """A fixed phrase for the stopped comment's ``{reason}``. ``agent``: e.g. ``"QA "`` to say whose
    limit it was (empty: the developer's, as before)."""
    if end is RunEnd.BUDGET:
        return "its budget is used up"
    if end is RunEnd.TIMEOUT:
        minutes = max(1, round(timeout_seconds / 60))
        return f"it reached its {agent}time limit of {minutes} minute{'s' if minutes != 1 else ''}"
    if end is RunEnd.MAX_TURNS:
        return f"it reached its {agent}limit of {max_turns} agent turns"
    raise ValueError(f"{end} is not a limit")


@dataclass(frozen=True)
class Progress:
    """What is on Odin's branch after a run."""

    branch_span: str  # the branch name, already a safe code span
    pushed: bool
    commits: int  # commits on the branch beyond the default branch
    # Odin does not know what the branch holds (an interrupted run; earlier runs' work): point at it
    # instead of claiming nothing was saved (QA-22 F3).
    unknown: bool = False


def progress_text(p: Progress) -> str:
    if p.unknown:
        return f"Any work that reached GitHub is on the branch {p.branch_span}."
    if not p.pushed or p.commits == 0:
        return "No changes were saved."
    plural = "s" if p.commits != 1 else ""
    return f"The work so far ({p.commits} commit{plural}) is on the branch {p.branch_span}."


def render_stopped(
    template: str, *, reason: str, spent_usd: float, budget_usd: float, progress: Progress, label: str
) -> str:
    """``label`` must already be a safe code span."""
    return check_template(template, STOPPED_PLACEHOLDERS, "stopped comment").format(
        reason=reason,
        spent=f"{spent_usd:.2f}",
        budget=f"{budget_usd:.2f}",
        progress=progress_text(progress),
        label=label,
    )


def render_no_changes(template: str, *, label: str) -> str:
    return check_template(template, NO_CHANGES_PLACEHOLDERS, "no-changes comment").format(label=label)


def render_push_rejected(template: str, *, kind: str, label: str) -> str:
    """``kind``: a ``sandbox.push.REJECTION_KINDS`` value (unknown = ``other``)."""
    reason = PUSH_REJECTION_REASONS.get(kind, PUSH_REJECTION_REASONS["other"])
    return check_template(template, PUSH_REJECTED_PLACEHOLDERS, "push-rejected comment").format(
        reason=reason, label=label
    )


def render_failed(
    template: str, *, failure: str, spent_usd: float, budget_usd: float, progress: Progress, label: str
) -> str:
    """``failure``: a ``FAILURE_REASONS`` key (unknown = ``agent_error``). ``label`` must already be
    a safe code span."""
    reason = FAILURE_REASONS.get(failure, FAILURE_REASONS["agent_error"])
    return check_template(template, FAILED_PLACEHOLDERS, "failed comment").format(
        reason=reason,
        spent=f"{spent_usd:.2f}",
        budget=f"{budget_usd:.2f}",
        progress=progress_text(progress),
        label=label,
    )


def render_edit_relabel(template: str, *, branch_span: str | None, label: str) -> str:
    """Decision 23. ``branch_span``: Odin's branch as a safe code span if it holds work, else None.
    ``label`` must already be a safe code span."""
    progress = (
        f"The work so far is on the branch {branch_span}." if branch_span else "Nothing has been implemented yet."
    )
    return check_template(template, EDIT_RELABEL_PLACEHOLDERS, "edit comment").format(progress=progress, label=label)
