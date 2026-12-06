"""Per-task budget rules (product decision 15, ADR-0016). Pure: no I/O, no DB."""

import string

# Placeholders: {spent}, {budget} (dollars, two decimals), {label} (the trigger label as a code span).
DEFAULT_BUDGET_COMMENT = (
    "Odin stopped working on this issue: its budget of ${budget} is used up (spent so far: ${spent}). "
    "A maintainer can raise the repository's budget and then remove and re-add the {label} label to try again."
)
BUDGET_PLACEHOLDERS = frozenset({"spent", "budget", "label"})
MAX_BUDGET_COMMENT_CHARS = 2000


def check_budget_comment_template(template: str) -> str:
    """Validate ``ODIN_BUDGET_EXHAUSTED_COMMENT``: only the known placeholders, no format specs or
    attribute access, at most ``MAX_BUDGET_COMMENT_CHARS``. Empty = the built-in text."""
    if len(template) > MAX_BUDGET_COMMENT_CHARS:
        raise ValueError(f"budget comment template is longer than {MAX_BUDGET_COMMENT_CHARS} characters")
    try:
        fields = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"invalid budget comment template: {exc}") from None
    for _, name, spec, conversion in fields:
        if name is None:
            continue
        if name not in BUDGET_PLACEHOLDERS or spec or conversion:
            raise ValueError("budget comment placeholders are {spent}, {budget} and {label} only ({{ }} for braces)")
    return template


def render_budget_comment(template: str, *, spent_usd: float, budget_usd: float, label: str) -> str:
    """``label`` must already be a safe code span (``orchestrator.comments.code_span``)."""
    return template.format(spent=f"{spent_usd:.2f}", budget=f"{budget_usd:.2f}", label=label)


def task_budget(default_usd: float, repository_override_usd: float | None) -> float:
    """The task's budget: the repository's override when set, else the global default."""
    return default_usd if repository_override_usd is None else repository_override_usd


def remaining_budget(budget_usd: float, spent_usd: float) -> float:
    return max(0.0, budget_usd - spent_usd)


def budget_exhausted(budget_usd: float, spent_usd: float) -> bool:
    return spent_usd >= budget_usd
