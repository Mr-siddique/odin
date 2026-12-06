"""Context validation step — the mandatory gate before any code is written (spec §4)."""

import dataclasses
import hashlib
import json
import re
import unicodedata
from datetime import datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.errors import AgentOutputError
from odin.agents.protocols import ContextValidator, ContextVerdict
from odin.config import Settings
from odin.db.models import Clarification, Task, utcnow
from odin.domain.agent_docs import DEFAULT_COMMENT_TEMPLATE, ready_docs, render_comment_template
from odin.domain.budget import budget_exhausted, render_budget_comment
from odin.domain.developer import render_edit_relabel
from odin.domain.pr import stale_pr_note
from odin.domain.resume import (
    REQUIREMENTS_ACCEPTED_EVENT,
    RESUMED_EVENT,
    ResumeFacts,
    context_fingerprint,
    resume_target,
    same_requirements,
)
from odin.domain.states import TaskState
from odin.domain.trust import is_trusted_commenter
from odin.github.client import GitHubGateway, IssueSnapshot, RepoFile
from odin.github.writes import Posted, close_own_pull_request
from odin.orchestrator.comments import (
    CLARIFICATION_MARKER,
    code_span,
    comment_link,
    is_odin_identity,
    own_pull,
    post_and_record,
)
from odin.orchestrator.environment import check_repo_environment, render_missing_environment
from odin.orchestrator.reminders import schedule_reminders
from odin.sandbox.clone import branch_for_issue
from odin.services.budget import budget_for, task_spend
from odin.services.resume import accepted_fingerprint, latest_block, latest_qa_verdict, latest_resume_point
from odin.services.tasks import current_trigger, record_event, transition

log = structlog.get_logger()


# Output hardening for questions Odin posts publicly (ADR-0013). Validator output is derived from
# untrusted issue text, so every validator's questions pass through ``questions_for``, the only
# producer of what ``render_questions`` posts.
MAX_QUESTIONS = 5
# Per item from the validator (a question, a missing fact or a conflict), before templating.
MAX_ITEM_CHARS = 300

_WHITESPACE = re.compile(r"\s+")
# Invisible characters that could hide or reorder text are removed: every control (Unicode category
# Cc: C0/C1) and format character (Cf: zero-width characters, bidi embeddings/overrides/isolates,
# soft hyphen, Arabic letter mark, U+180E, invisible "tag" characters U+E0000-E007F, ...), plus
# characters that are not Cf but render blank: the combining grapheme joiner and Hangul fillers.
_INVISIBLE_CATEGORIES = frozenset({"Cc", "Cf"})
_INVISIBLE_EXTRA = frozenset("\u034f\u115f\u1160\u180e\u3164\uffa0")
# GitHub notifies @user and @org/team. A zero-width joiner after the @ breaks the mention but
# reads the same. Applied to every @ followed by a name character (also e-mail addresses).
_MENTION = re.compile(r"@(?=[A-Za-z0-9_-])")
# GitHub cross-references (#123, owner/repo#123, GH-123) create "mentioned this" timeline entries on
# the referenced issue or PR, in any public repository. Same technique: a zero-width joiner before
# the number. Commit SHAs are not neutralised (they only link, they notify no one).
_ISSUE_REF = re.compile(r"#(?=[0-9])")
_GH_REF = re.compile(r"\b(GH-)(?=[0-9])", re.IGNORECASE)
# GitHub autolinks ``scheme://...`` and ``www....`` (and honours closing keywords with a full issue
# URL): a zero-width joiner after the scheme's colon and inside ``www.`` keeps them plain text.
_URL_SCHEME = re.compile(r"\b([a-z][a-z0-9+.-]*:)(?=//)", re.IGNORECASE)
_WWW = re.compile(r"\b(www)(?=\.)", re.IGNORECASE)
ZWJ = "\u200d"


def _strip_invisible(text: str) -> str:
    return "".join(
        ch for ch in text if ch not in _INVISIBLE_EXTRA and unicodedata.category(ch) not in _INVISIBLE_CATEGORIES
    )


def _plain(text: str, limit: int = MAX_ITEM_CHARS) -> str:
    """One line, no invisible characters, at most ``limit`` visible characters."""
    text = _strip_invisible(_WHITESPACE.sub(" ", text))  # newlines/tabs become spaces first
    text = _WHITESPACE.sub(" ", text).strip()
    return text[: limit - 1].rstrip() + "…" if len(text) > limit else text


def _escape(text: str) -> str:
    """Make one plain line inert in a GitHub comment. Apply exactly once (not idempotent).

    ``&``/``<``/``>`` become entities: no HTML, no HTML comments (so no ``CLARIFICATION_MARKER``),
    no entity tricks such as ``&#64;`` for ``@``. ``\\`` is doubled first, then ``[``/``]`` are
    backslash-escaped: no markdown links or images (without the first step, ``\\[`` from the model
    would become ``\\\\[``, an escaped backslash followed by a live ``[``). @mentions get a
    zero-width joiner (inserted here, after ``_plain`` stripped every other invisible character), and
    so do issue/PR cross-references (``#12``, ``owner/repo#12``, ``GH-12``) and URLs (after the
    scheme's colon, ``https:`` + ZWJ + ``//``, and inside ``www.``), so no link is live: not even a
    full issue URL after a closing keyword. Deterministic, so ``questions_hash`` is stable.
    """
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    text = _ISSUE_REF.sub("#" + ZWJ, text)
    text = _GH_REF.sub(lambda m: m.group(1) + ZWJ, text)
    text = _URL_SCHEME.sub(lambda m: m.group(1) + ZWJ, text)
    text = _WWW.sub(lambda m: m.group(1) + ZWJ, text)
    return _MENTION.sub("@" + ZWJ, text)


def sanitize_question(text: str, limit: int = MAX_ITEM_CHARS) -> str:
    """A validator-supplied string as a single safe line for a public comment."""
    return _escape(_plain(text, limit))


def questions_for(verdict: ContextVerdict) -> list[str]:
    """The questions to post: conflicts first (they must never be dropped in favour of detail
    questions), then the validator's questions, or one per missing item if it asked none.
    Each item is flattened to one line and capped at ``MAX_ITEM_CHARS``; empty items are dropped;
    at most ``MAX_QUESTIONS``; finally escaped for posting (``_escape``)."""

    def plain(items: list[str]) -> list[str]:
        return [p for p in map(_plain, items) if p]

    questions = plain(verdict.questions) or [f"Could you clarify: {m.rstrip('?.')}?" for m in plain(verdict.missing)]
    conflicts = [
        f"These requirements appear to conflict: {c.rstrip('.')}. Which is intended?" for c in plain(verdict.conflicts)
    ]
    return [_escape(q) for q in (conflicts + questions)[:MAX_QUESTIONS]]


def questions_hash(questions: list[str]) -> str:
    normalized = [" ".join(q.lower().split()) for q in questions]
    return hashlib.sha256(json.dumps(normalized).encode()).hexdigest()


def render_questions(questions: list[str], follow_up: bool) -> str:
    """``questions`` must come from ``questions_for`` (already sanitized and escaped)."""
    intro = (
        "Thanks for the update. Odin still needs a little more information before it can safely implement this issue."
        if follow_up
        else "Odin needs a little more information before it can safely implement this issue."
    )
    numbered = "\n".join(f"{i}. {q}" for i, q in enumerate(questions, start=1))
    return (
        f"{CLARIFICATION_MARKER}\n{intro}\n\nCould you please clarify:\n\n{numbered}\n\n"
        "Once these details are available, Odin will re-evaluate the issue and proceed "
        "if the requirements are sufficiently clear."
    )


# The "why" Odin posts for an unsupported issue (product decision 11). Untrusted model output
# derived from issue text: same hardening as questions, tighter cap.
MAX_UNSUPPORTED_REASON_CHARS = 200
UNSUPPORTED_FALLBACK_REASON = "it does not look like a code change Odin can make in this repository"


def unsupported_reason_for(verdict: ContextVerdict) -> str:
    """The validator's reason as one safe line (``_plain`` + ``_escape``, at most
    ``MAX_UNSUPPORTED_REASON_CHARS``), without trailing sentence punctuation; the generic fallback
    if nothing visible remains."""
    # Backticks become apostrophes: a stray one would pair with the label's code span and turn the
    # retry hint into code (QA F1). Done here, not in ``_escape``, to keep ``questions_hash`` stable.
    reason = _plain(verdict.unsupported_reason, MAX_UNSUPPORTED_REASON_CHARS).replace("`", "'").rstrip(" .!?;:…")
    return _escape(reason) if reason else UNSUPPORTED_FALLBACK_REASON


def render_unsupported(reason: str, trigger_label: str) -> str:
    """``reason`` must come from ``unsupported_reason_for``. One visible line. A plain edit does not
    resume a BLOCKED task (only a re-trigger does, ADR-0010), so the retry hint names the label.
    ``/odin`` is deliberately not mentioned: Odin's comments must never look like a command."""
    # The label is shown verbatim because intake matches it exactly. Applying a label needs triage
    # access (an outside issue author can't), hence "a maintainer" (ADR-0010).
    return (
        f"{CLARIFICATION_MARKER}\nOdin can't work on this issue: {reason}. If it is a code change, edit the "
        f"issue to describe it; a maintainer can then remove and re-add the {code_span(trigger_label)} label "
        "to try again."
    )


def render_not_agent_ready(settings: Settings, trigger_label: str) -> str:
    """The agent-readiness refusal (ADR-0015): ``ODIN_AGENT_DOCS_COMMENT`` or the built-in text,
    filled with the accepted paths and the label as code spans. Operator config only, no issue or
    repository content. Like every Odin comment it starts with ``CLARIFICATION_MARKER``."""
    paths = [code_span(p) for p in settings.agent_docs_files]
    files = paths[0] if len(paths) == 1 else ", ".join(paths[:-1]) + " or " + paths[-1]
    template = settings.agent_docs_comment if settings.agent_docs_comment.strip() else DEFAULT_COMMENT_TEMPLATE
    text = render_comment_template(
        template, files=files, label=code_span(trigger_label), min_bytes=settings.agent_docs_min_bytes
    )
    return f"{CLARIFICATION_MARKER}\n{text}"


def render_budget_exhausted(settings: Settings, trigger_label: str, *, spent_usd: float, budget_usd: float) -> str:
    """The budget-exhausted notice (ADR-0016): ``ODIN_BUDGET_EXHAUSTED_COMMENT`` or the built-in
    text. Operator config and numbers only, no issue content."""
    text = render_budget_comment(
        settings.budget_comment_template(), spent_usd=spent_usd, budget_usd=budget_usd, label=code_span(trigger_label)
    )
    return f"{CLARIFICATION_MARKER}\n{text}"


def render_still_waiting(link: str) -> str:
    return (
        f"{CLARIFICATION_MARKER}\nThanks for the reply. Odin re-read the whole issue, but the questions in "
        f"[this comment]({link}) are still open. Odin will continue as soon as they are answered."
    )


def _doc_list(files: list[RepoFile]) -> list[dict[str, object]]:
    return [{"path": f.path, "size": f.size} for f in files]


def trusted_view(snapshot: IssueSnapshot, settings: Settings) -> IssueSnapshot:
    """Drop comments from untrusted users (ADR-0007). Odin's own comments stay for history.

    "Odin's own" is decided by identity only (``is_odin_identity``), never by the body marker:
    anyone can type ``CLARIFICATION_MARKER``."""
    kept = [
        c
        for c in snapshot.comments
        if is_odin_identity(settings, login=c.author, via_app_id=c.via_app_id)
        or is_trusted_commenter(
            login=c.author,
            author_association=c.author_association,
            issue_author=snapshot.author,
            trusted_associations=settings.trusted_author_associations,
        )
    ]
    return dataclasses.replace(snapshot, comments=kept)


async def run_context_validation(
    session: AsyncSession,
    task: Task,
    github: GitHubGateway,
    validator: ContextValidator,
    settings: Settings,
    now: datetime | None = None,
    spent_usd: float | None = None,
) -> None:
    """Evaluate the *complete* latest issue context and move the task on. Caller commits.

    Decision 23: when the context is sufficient but the current validation was started by an issue
    edit (not the label or ``/odin``; ``services.tasks.current_trigger``), the task does not go on
    to the developer: one comment (``ODIN_EDIT_RELABEL_COMMENT``) and BLOCKED; re-adding the label
    resumes. Replies to Odin's questions keep the trigger they answer. The comment names
    ``odin/issue-<n>`` if that branch exists on GitHub (read here: a run superseded by the edit
    still pushed its work, but its step could not record it), and the task records its head.

    ADR-0020 backstop: first of all (GitHub only), Odin's own open PR from ``odin/issue-<n>`` is
    closed (an open Odin PR exists only while its task is PR_CREATED); ``pr.closed_stale`` is
    recorded and the step's comment, if any, says so.

    ``spent_usd`` is the task's spend so far (the worker reads it before the step, ADR-0016); None
    = query it here. A task whose budget is used up gets a comment and goes to BLOCKED without a
    Claude call.

    If a trusted edit or reply lands while this runs, nothing is posted: right before the GitHub
    comment the task's committed version is re-read and ``TaskSuperseded`` raised if it moved
    (the worker records SUPERSEDED and re-runs the step against the newer context). Otherwise the
    commit fails on the Task version check. Slow work (GitHub read, validator) comes before the
    first database statement (ADR-0012 step rule).
    """
    if task.state is not TaskState.VALIDATING_CONTEXT:
        raise ValueError(f"task {task.id} is {task.state}, expected VALIDATING_CONTEXT")
    now = now or utcnow()
    # The pre-post supersession check compares the committed version with this one. A task with
    # pending changes would be autoflushed (bumping ``version`` in this very transaction) and then
    # look superseded by itself, silently skipping the post; refuse it loudly instead. The worker
    # always hands over a clean task (ADR-0012: slow work first, writes at the end).
    if session.is_modified(task):
        raise ValueError(f"task {task.id} has unflushed changes; context validation needs a clean task")
    claimed_version = task.version
    agent_docs_event: dict[str, object] | None = None

    # ADR-0020 invariant: an open Odin PR exists only while its task is PR_CREATED. A task back in
    # validation (an edit, or a re-label after BLOCKED) may have left one open (the PR step was
    # superseded or failed after GitHub created it): close it before anything else, so commits the
    # developer pushes next never show up in a ready-for-review PR. GitHub only; recorded below.
    stale = await close_own_pull_request(
        github, task.repository.full_name, head=branch_for_issue(task.issue_number),
        base=task.repository.default_branch, own=own_pull(settings),
    )  # fmt: skip
    note = stale_pr_note(stale.number) if stale is not None else ""

    def record_stale() -> None:
        if stale is not None:
            record_event(session, task, "pr.closed_stale", {"number": stale.number, "url": stale.url,
                                                            "head_sha": stale.head_sha})  # fmt: skip

    async def post(body: str, kind: str, q_hash: str | None = None) -> Posted:
        posted = await post_and_record(session, task, github, settings, claimed_version, body + note, kind,
                                       purpose=f"{kind}-r{task.context_revision}", questions_hash=q_hash)  # fmt: skip
        record_stale()
        return posted

    # Agent-readiness gate (product decision 14, ADR-0015; decision 31, ADR-0021): zero tokens, so
    # before the validator. Runs on every evaluation (re-trigger, reply, edit): a guide or a sandbox
    # file deleted later is caught too. Both parts are read first, so one comment lists everything
    # that is missing.
    docs_missing = False
    found: list[RepoFile] = []
    if settings.agent_docs_required:
        found = await github.find_agent_docs(
            task.repository.full_name, settings.agent_docs_files, min_bytes=settings.agent_docs_min_bytes
        )
        ready = ready_docs(found, settings.agent_docs_min_bytes)
        docs_missing = not ready
        if ready:
            # Chunk 6 (developer agent) reads these first. Sizes only; no content is downloaded.
            # Recorded after the validator call: even ``session.add`` begins a session transaction,
            # and none may be open during the LLM call (ADR-0012 step rule).
            agent_docs_event = {"files": _doc_list(ready), "min_bytes": settings.agent_docs_min_bytes}
    # Decision 31: ``.odin/Dockerfile`` and ``.odin/checks.toml`` on the default branch.
    env_problems = await check_repo_environment(github, task, settings)
    if docs_missing or env_problems:
        parts: list[str] = []
        if docs_missing:
            parts.append(render_not_agent_ready(settings, task.repository.trigger_label).removeprefix(
                f"{CLARIFICATION_MARKER}\n"))  # fmt: skip
        if env_problems:
            parts.append(render_missing_environment(settings, task, env_problems))
        body = f"{CLARIFICATION_MARKER}\n" + "\n\n".join(parts)
        # History only: reminders and repeat detection read kind == "question" rows.
        posted = await post(body, "not_agent_ready")
        event: dict[str, object] = {"comment_id": posted.comment_id, "environment_problems": env_problems}
        if settings.agent_docs_required:
            event |= {"found": _doc_list(found), "min_bytes": settings.agent_docs_min_bytes}
        record_event(session, task, "context.not_agent_ready_posted", event)
        reason = "repository has no agent guide" if docs_missing else "repository sandbox files missing or invalid"
        if docs_missing and env_problems:
            reason = "repository has no agent guide and no valid sandbox files"
        await transition(session, task, TaskState.BLOCKED, reason)
        return

    # Budget (product decision 15, ADR-0016): never start a paid call once the task's budget is
    # used up. Checked after the (free) readiness gate, whose refusal is the more useful message.
    if spent_usd is None:
        spent_usd = await task_spend(session, task.id, settings.price_table())
    budget = budget_for(settings, task.repository)
    if budget_exhausted(budget, spent_usd):
        body = render_budget_exhausted(settings, task.repository.trigger_label, spent_usd=spent_usd, budget_usd=budget)
        # History only: reminders and repeat detection read kind == "question" rows.
        comment_id = (await post(body, "budget_exhausted")).comment_id
        record_event(
            session,
            task,
            "budget.exhausted",
            {"comment_id": comment_id, "spent_usd": round(spent_usd, 6), "budget_usd": budget, "step": "context"},
        )
        await transition(session, task, TaskState.BLOCKED, f"task budget exhausted (${spent_usd:.2f} of ${budget:.2f})")
        return

    snapshot = trusted_view(await github.get_issue_snapshot(task.repository.full_name, task.issue_number), settings)
    verdict = await validator.evaluate(snapshot)
    if agent_docs_event is not None:
        record_event(session, task, "context.agent_docs", agent_docs_event)
    record_event(session, task, "context.verdict", verdict.model_dump())

    if verdict.issue_type == "unsupported":
        # Tell the human why and how to retry (product decision 11). Same pre-post check as below.
        body = render_unsupported(unsupported_reason_for(verdict), task.repository.trigger_label)
        # Recorded for history only: reminders and repeat detection read kind == "question" rows.
        comment_id = (await post(body, "unsupported")).comment_id
        record_event(session, task, "context.unsupported_posted", {"comment_id": comment_id})
        await transition(session, task, TaskState.BLOCKED, "issue type unsupported by Odin MVP")
        return

    if verdict.sufficient and not verdict.conflicts:
        if await current_trigger(session, task.id) == "edit":
            # Decision 23: an edit never starts Claude Code. Posted before any task field changes
            # (an autoflush would make the check see this step's own version bump).
            branch = branch_for_issue(task.issue_number)
            head = await github.branch_head(task.repository.full_name, branch)
            body = f"{CLARIFICATION_MARKER}\n" + render_edit_relabel(
                settings.edit_relabel_comment_template(),
                branch_span=code_span(branch) if head else None,
                label=code_span(task.repository.trigger_label),
            )
            comment_id = (await post(body, "edit_relabel")).comment_id
            record_event(session, task, "context.edit_relabel_posted", {"comment_id": comment_id, "head_sha": head})
            if head:
                # Review 22 M2: the superseded run's push is recorded here (its own step could not).
                task.branch_name, task.head_sha = branch, head
            _accept_requirements(session, task, verdict, issue_fingerprint(snapshot, settings))
            await transition(session, task, TaskState.BLOCKED, "issue edited: waiting for the label to continue")
            return
        fingerprint = issue_fingerprint(snapshot, settings)
        resume = await _resume_target(session, task, github, verdict, fingerprint)
        if resume is not None:
            # Decision 33 (ADR-0023): the re-trigger resumes the QA or review step whose agent failed,
            # on the same commit and requirements (same ``requirements_version``: their approvals stand).
            record_stale()
            sha = task.head_sha or ""
            await transition(session, task, TaskState.READY_TO_START, "context unchanged since the failed step")
            await transition(session, task, resume, f"re-trigger: resuming {resume.value} on {sha[:12]}")
            return
        _accept_requirements(session, task, verdict, fingerprint)
        record_stale()
        await transition(session, task, TaskState.READY_TO_START, "context sufficient")
        return

    questions = questions_for(verdict)
    prior_questions = (
        (
            await session.execute(
                select(Clarification)
                .where(Clarification.task_id == task.id, Clarification.kind == "question")
                .order_by(Clarification.id)
            )
        )
        .scalars()
        .all()
    )
    latest = prior_questions[-1] if prior_questions else None
    q_hash = questions_hash(questions)

    # A new conflict is never hidden behind "still waiting" (conflicts are never dropped).
    still_open = verdict.previous_questions_still_open and not verdict.conflicts
    if latest is not None and (still_open or latest.questions_hash == q_hash):
        # Nothing new to ask (the validator says Odin's last questions are still open, or it
        # produced exactly the same ones): don't repeat them, acknowledge the reply and point back.
        # The flag is what works with an LLM, which rewords on every sample (ADR-0013).
        body, kind, stored_hash = (
            render_still_waiting(comment_link(task, latest.github_comment_id)),
            "still_waiting",
            None,
        )
    else:
        if not questions:
            # "Not sufficient" with nothing to ask: never post an empty or generic comment. A new
            # sample usually fixes it; worker_max_attempts bounds the retries.
            raise AgentOutputError("validator found the context insufficient but gave no questions, gaps or conflicts")
        body, kind, stored_hash = render_questions(questions, follow_up=latest is not None), "question", q_hash

    # The validator call can take minutes; a trusted reply or edit may have landed meanwhile.
    # A posted comment cannot be rolled back, so drop a stale result here (G4/G8).
    comment_id = (await post(body, kind, stored_hash)).comment_id
    record_event(session, task, f"context.{kind}_posted", {"comment_id": comment_id})

    await transition(session, task, TaskState.WAITING_FOR_CONTEXT, "clarification requested")
    schedule_reminders(task, now, settings.clarification_reminder_delays_hours)


def _requirements(verdict: ContextVerdict) -> dict[str, object]:
    return {
        "issue_type": verdict.issue_type,
        "requirements": verdict.requirements,
        "acceptance_criteria": verdict.acceptance_criteria,
    }


def issue_fingerprint(snapshot: IssueSnapshot, settings: Settings) -> str:
    """What the validator read (``trusted_view``: title, body, trusted comments), without Odin's own
    comments (decision 33: Odin's failure comment must not count as a change)."""
    comments = [c.body for c in snapshot.comments if not is_odin_identity(settings, login=c.author,
                                                                           via_app_id=c.via_app_id)]  # fmt: skip
    return context_fingerprint(snapshot.title, snapshot.body, comments)


async def _resume_target(
    session: AsyncSession, task: Task, github: GitHubGateway, verdict: ContextVerdict, fingerprint: str
) -> TaskState | None:
    """Decision 33 (ADR-0023): the failed QA or review step to resume after this re-trigger, or None
    (the full flow). Database facts first; the branch's live head is read from GitHub only when
    nothing else refuses. A refusal is recorded (``loop.resume_refused``) when a resume point exists."""
    point = await latest_resume_point(session, task.id)
    if point is None:
        return None
    blocked_from, before = await latest_block(session, task.id)
    accepted = await accepted_fingerprint(session, task.id, task.requirements_version)
    unchanged = accepted == fingerprint or same_requirements(task.validated_requirements, _requirements(verdict))
    facts = ResumeFacts(
        point=point, blocked_from=blocked_from, before_block=before, head_sha=task.head_sha,
        requirements_version=task.requirements_version, live_head=point.sha, requirements_unchanged=unchanged,
        latest_qa=await latest_qa_verdict(session, task),
    )  # fmt: skip
    decision = resume_target(facts)
    live: str | None = None
    if decision.state is not None:
        live = await github.branch_head(task.repository.full_name, branch_for_issue(task.issue_number))
        decision = resume_target(dataclasses.replace(facts, live_head=live))
    event = point.as_payload() | {
        "reason": decision.reason,
        "live_head": live,
        "fingerprint_match": accepted == fingerprint,
    }
    if decision.state is None:
        log.info("context.resume_refused", task_id=task.id, reason=decision.reason)
        record_event(session, task, "loop.resume_refused", event)
        return None
    record_event(session, task, RESUMED_EVENT, event)
    return decision.state


def _accept_requirements(session: AsyncSession, task: Task, verdict: ContextVerdict, fingerprint: str) -> None:
    """Record the validated requirements (a new ``requirements_version``: approvals given before
    are void, ADR-0006/0005) and the fingerprint of the issue they were derived from (decision 33)."""
    task.validated_requirements = _requirements(verdict)
    task.requirements_version += 1
    record_event(session, task, REQUIREMENTS_ACCEPTED_EVENT,
                 {"requirements_version": task.requirements_version, "fingerprint": fingerprint})  # fmt: skip
    if task.branch_name:
        # Re-validated after a mid-run edit: the developer resumes this branch with the delta.
        record_event(session, task, "requirements.revised", {"requirements_version": task.requirements_version})
