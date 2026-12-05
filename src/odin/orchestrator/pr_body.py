"""The pull request body (spec §9, ADR-0020). Pure: no I/O.

Everything an agent wrote (the developer's summary, the validated requirements, QA's and the
reviewer's findings, gaps and check names) and everything the repository controls (file names) is
untrusted: agent text goes through ``agent_run.inert`` (no HTML, links, images, mentions or issue
references, emphasis escaped), file names and commands are code spans. Lists are capped
(``ODIN_PR_LIST_ITEMS``), the summary too (``ODIN_PR_SUMMARY_MAX_CHARS``), and the whole body is cut
at a line to ``ODIN_PR_BODY_MAX_CHARS`` (GitHub's limit is 65536).
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from odin.config import Settings
from odin.domain.developer import check_template
from odin.domain.pr import BODY_PLACEHOLDERS
from odin.domain.qa import CheckRun, PriorFinding, rounds_text
from odin.orchestrator.agent_run import inert
from odin.orchestrator.comments import code_span

TRUNCATED_NOTE = "\n\n_The rest of this description was cut to fit GitHub's limit; Odin's task log has it all._"
_SHA = re.compile(r"^[0-9a-f]{7,64}$")

# ``git diff --name-status`` letters.
FILE_STATUS = {"A": "added", "M": "modified", "D": "deleted", "T": "type changed", "R": "renamed", "C": "copied"}


@dataclass(frozen=True)
class ChangedFile:
    status: str
    path: str


def parse_name_status(output: str) -> list[ChangedFile]:
    """``git diff --name-status --no-renames`` output (repository-controlled: only parsed, never
    trusted) as files; malformed lines are skipped."""
    files = []
    for line in output.splitlines():
        status, sep, path = line.partition("\t")
        if sep and status[:1] in FILE_STATUS and path.strip():
            files.append(ChangedFile(status[:1], path))
    return files


@dataclass(frozen=True)
class PrBodyInputs:
    issue_number: int
    requirements: Mapping[str, Any] | None
    developer_summary: str
    files: Sequence[ChangedFile] | None  # None: the diff could not be read
    final_checks: Sequence[CheckRun]
    head_sha: str
    qa_report: Mapping[str, Any]
    review_report: Mapping[str, Any]
    fix_rounds: int
    non_blocking: Sequence[PriorFinding] = ()
    standing_disputes: Sequence[PriorFinding] = ()
    spent_usd: float = 0.0
    budget_usd: float = 0.0
    spend_by_role: Mapping[str, float] = field(default_factory=dict)


def _short(sha: str) -> str:
    return code_span(sha[:12]) if _SHA.fullmatch(sha) else "(unknown)"


def _capped(lines: list[str], total: int, limit: int, what: str) -> str:
    if total > limit:
        lines.append(f"- and {total - limit} more {what} (in Odin's task log)")
    return "\n".join(lines)


def _summary(text: str, max_chars: int) -> str:
    kept: list[str] = []
    used = 0
    for raw in text.splitlines():
        if not raw.strip():
            continue
        left = max_chars - used
        if left <= 1:
            kept.append("…")
            break
        line = inert(raw, left)
        used += len(raw.strip())
        kept.append(line)
    return "\n".join(f"> {line}" for line in kept) if kept else "_The developer agent left no summary._"


def _texts(items: Iterable[Any], limit: int, n: int) -> tuple[list[str], int]:
    values = [v for v in items if isinstance(v, str) and v.strip()]
    return [f"- {inert(v, limit)}" for v in values[:n]], len(values)


def _requirements(reqs: Mapping[str, Any] | None, n: int) -> str:
    if not reqs:
        return "_None recorded._"
    parts = []
    for key, title in (("requirements", "Requirements"), ("acceptance_criteria", "Acceptance criteria")):
        raw = reqs.get(key)
        lines, total = _texts(raw if isinstance(raw, list) else [], 300, n)
        if lines:
            parts.append(f"{title}:\n\n" + _capped(lines, total, n, "items"))
    return "\n\n".join(parts) or "_None recorded._"


def _files(files: Sequence[ChangedFile] | None, n: int, env_dir: str) -> str:
    if files is None:
        return "_Odin could not read the list of changed files; see the pull request's Files tab._"
    if not files:
        return "_No file changes found against the default branch._"
    lines = [f"- {FILE_STATUS[f.status]}: {code_span(f.path[:300])}" for f in files[:n]]
    text = _capped(lines, len(files), n, "files")
    if any(f.path == env_dir or f.path.startswith(env_dir + "/") for f in files):
        # Lead decision (QA-10 F4): the human merge is the control; make it hard to miss.
        text = (
            f"**This pull request changes Odin's sandbox or checks ({code_span(env_dir)}).** Once merged, "
            "Odin builds every task's environment and runs every check from these files: review them "
            "carefully.\n\n" + text
        )
    return text


def _check_line(name: Any, command: Any, passed: bool, agent: bool) -> str:
    label = inert(str(name), 100) if agent else code_span(str(name)[:100])
    cmd = f" ({code_span(str(command)[:200])})" if command and not agent else ""
    return f"- {label}{cmd}: {'passed' if passed else 'failed'}"


def _checks(inputs: PrBodyInputs, n: int) -> str:
    final = [_check_line(r.name, r.command, r.passed, False) for r in inputs.final_checks]
    out = [f"Odin's final run on {_short(inputs.head_sha)} (before opening this pull request):\n\n"
           + (_capped(final[:n], len(final), n, "checks") or "- (none)")]  # fmt: skip
    odin = inputs.qa_report.get("odin_checks")
    if isinstance(odin, list) and odin:
        rows = [c for c in odin if isinstance(c, dict)]
        lines = [_check_line(c.get("name"), c.get("command"), c.get("passed") is True, False) for c in rows[:n]]
        out.append("Odin's run in the approving QA round:\n\n" + _capped(lines, len(rows), n, "checks"))
    qa = inputs.qa_report.get("qa")
    agent_checks = qa.get("checks") if isinstance(qa, dict) else None
    if isinstance(agent_checks, list) and agent_checks:
        rows = [c for c in agent_checks if isinstance(c, dict)]
        lines = [_check_line(c.get("name"), None, c.get("passed") is True, True) for c in rows[:n]]
        out.append("Reported by Odin's QA agent:\n\n" + _capped(lines, len(rows), n, "checks"))
    return "\n\n".join(out)


def _gaps(report: Mapping[str, Any], key: str) -> list[Any]:
    inner = report.get(key)
    gaps = inner.get("gaps") if isinstance(inner, dict) else None
    return gaps if isinstance(gaps, list) else []


def _outcome(who: str, report: Mapping[str, Any], key: str, sha: str, findings: int) -> str:
    gaps = len([g for g in _gaps(report, key) if isinstance(g, str) and g.strip()])
    text = f"{who} approved commit {_short(sha)}"
    extra = [f"{findings} non-blocking finding{'s' if findings != 1 else ''}"] if findings else []
    if gaps:
        extra.append(f"{gaps} gap{'s' if gaps != 1 else ''} noted")
    return text + (f" ({', '.join(extra)}; see Known limitations)." if extra else ".")


def _finding_line(f: PriorFinding) -> str:
    where = f" ({code_span((f'{f.file}:{f.line}' if f.line else f.file)[:200])})" if f.file else ""
    who = "review" if f.source == "review" else "QA"
    return f"- {who} {code_span(f.key[:64])}{where}: {inert(f.summary)}"


def _limitations(inputs: PrBodyInputs, n: int) -> str:
    parts = []
    if inputs.non_blocking:
        lines = [_finding_line(f) for f in inputs.non_blocking[:n]]
        parts.append("Non-blocking findings:\n\n" + _capped(lines, len(inputs.non_blocking), n, "findings"))
    if inputs.standing_disputes:
        lines = [f"{_finding_line(f)} The developer disputed it: {inert(f.response, 300)}"
                 for f in inputs.standing_disputes[:n]]  # fmt: skip
        parts.append("Findings the developer disputed (the dispute stood):\n\n"
                     + _capped(lines, len(inputs.standing_disputes), n, "disputes"))  # fmt: skip
    for who, key, report in (("QA", "qa", inputs.qa_report), ("review", "review", inputs.review_report)):
        lines, total = _texts(_gaps(report, key), 300, n)
        if lines:
            parts.append(f"Gaps noted by {who}:\n\n" + _capped(lines, total, n, "gaps"))
    return "\n\n".join(parts) or "None reported."


def _cost(inputs: PrBodyInputs) -> str:
    text = f"Odin's agents spent ${inputs.spent_usd:.2f} of this task's ${inputs.budget_usd:.2f} budget."
    roles = [f"- {code_span(role[:40])}: ${usd:.2f}" for role, usd in inputs.spend_by_role.items()]
    return text + ("\n\n" + "\n".join(roles) if roles else "")


def fit(body: str, max_chars: int) -> str:
    """``body`` if it fits, else cut at the last line break that leaves room for the note (never in
    the middle of a line, so no escape or code span is split)."""
    if len(body) <= max_chars:
        return body
    room = max_chars - len(TRUNCATED_NOTE)
    cut = body.rfind("\n", 0, room)
    return body[: cut if cut > 0 else room].rstrip() + TRUNCATED_NOTE


def render_body(settings: Settings, inputs: PrBodyInputs) -> str:
    """The PR body from ``ODIN_PR_BODY_TEMPLATE`` (or the built-in one)."""
    n = settings.pr_list_items
    nb_qa = sum(1 for f in inputs.non_blocking if f.source != "review")
    values = {
        "link": f"{settings.pr_issue_keyword} #{inputs.issue_number}",
        "summary": _summary(inputs.developer_summary, settings.pr_summary_max_chars),
        "requirements": _requirements(inputs.requirements, n),
        "files": _files(inputs.files, n, settings.repo_env_dir),
        "checks": _checks(inputs, n),
        "qa": _outcome("Odin's QA agent", inputs.qa_report, "qa", inputs.head_sha, nb_qa),
        "review": _outcome(
            "Odin's senior reviewer", inputs.review_report, "review", inputs.head_sha, len(inputs.non_blocking) - nb_qa
        ),
        "rounds": f"{rounds_text(inputs.fix_rounds)} before both agents approved.",
        "limitations": _limitations(inputs, n),
        "cost": _cost(inputs),
    }
    body = check_template(settings.pr_body(), BODY_PLACEHOLDERS, "ODIN_PR_BODY_TEMPLATE").format(**values)
    return fit(body, settings.pr_body_max_chars)
