"""Idempotent GitHub writes (G4, product decision 28, ADR-0020): look before posting.

A GitHub write that failed is only "not sent" when it provably never reached GitHub
(``sent_nothing``). A timeout after sending, a 5xx or an unreadable response may mean the comment or
pull request exists. So Odin never blindly repeats a write:

- **Comments** carry a hidden marker naming the task, the scope (the task's latest transition, so a
  retry of the same step instance finds it while a later round or a new trigger posts anew) and the
  purpose (``post_marker``). Before posting, and again after an ambiguous failure, the issue's
  comments are listed (``since`` the scope began, one listing per write) and the post is skipped
  when one **authored by Odin's own identity** carries the marker (``find_marked_comment``; the
  marker alone proves nothing: anyone can type it).
- **Pull requests** (``open_pull_request``): an open PR from Odin's branch **opened by Odin's own
  identity** is adopted (anyone else's: ``ForeignPullRequest``); otherwise one is created; GitHub's
  422 "a pull request already exists" or an ambiguous failure -> look again and adopt, never create
  twice. The G2 gate decision is a required argument and must allow. ``close_own_pull_request``
  closes Odin's open PR from the branch (the invariant: an open Odin PR exists only while its task
  is PR_CREATED).
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx
import structlog

from odin.domain.gates import GateDecision
from odin.github.app_auth import GitHubAppAuthError
from odin.github.client import GitHubGateway, IssueComment, PullRequest

log = structlog.get_logger()

_PURPOSE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


def sent_nothing(exc: BaseException) -> bool:
    """True if a failed GitHub write provably did not happen: the connection was never established,
    the token could not be obtained (raised before the request is sent), or GitHub answered 4xx (it
    rejected the request). Anything else (read timeout, 5xx, an unreadable response, cancellation)
    is ambiguous: the object may exist."""
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout | GitHubAppAuthError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return 400 <= exc.response.status_code < 500
    return False


def post_marker(task_id: int, scope: int, purpose: str) -> str:
    """The hidden marker of one intended Odin comment. ``purpose`` names the step's comment (plus,
    where one scope can legitimately post it twice, what tells the two apart)."""
    if not _PURPOSE.fullmatch(purpose):
        raise ValueError(f"invalid comment purpose {purpose!r}")
    return f"<!-- odin:post task={task_id} scope={scope} purpose={purpose} -->"


def with_marker(body: str, marker: str) -> str:
    """The marker goes last (hidden), so the visible text and its first line stay as rendered."""
    return f"{body}\n\n{marker}"


OwnComment = Callable[[IssueComment], bool]
OwnPull = Callable[[PullRequest], bool]


async def find_marked_comment(
    github: GitHubGateway, repo: str, number: int, marker: str, *, own: OwnComment, since: datetime | None
) -> IssueComment | None:
    """Odin's own comment carrying ``marker`` (the first one), if any. ``own`` decides authorship by
    identity (``is_odin_identity``); a comment by anyone else with the same marker is ignored."""
    for comment in await github.list_issue_comments(repo, number, since=since):
        if marker in comment.body and own(comment):
            return comment
    return None


@dataclass(frozen=True)
class Posted:
    comment_id: int
    # True: the comment already existed (an earlier attempt posted it); nothing was posted now.
    reused: bool
    # The text that is on GitHub, without the marker: ``body`` when posted now, the existing
    # comment's text when reused (an earlier attempt may have worded it differently).
    body: str


def without_marker(text: str, marker: str) -> str:
    """``text`` without the trailing ``marker`` added by ``with_marker``."""
    return text.removesuffix(marker).rstrip("\n") if text.endswith(marker) else text


async def post_once(
    github: GitHubGateway, repo: str, number: int, body: str, marker: str, *, own: OwnComment,
    since: datetime | None,
) -> Posted:  # fmt: skip
    """Post ``body`` (with ``marker`` appended) unless Odin already did. After an ambiguous failure
    the comments are listed again: found = posted; not found = the original error is raised (the
    worker retries the step, which looks again first). A failure of the listing itself is raised as
    is (nothing was sent)."""
    existing = await find_marked_comment(github, repo, number, marker, own=own, since=since)
    if existing is not None:
        log.info("github.comment_exists", repo=repo, number=number, comment_id=existing.id)
        return Posted(existing.id, reused=True, body=without_marker(existing.body, marker))
    try:
        comment_id = await github.create_issue_comment(repo, number, with_marker(body, marker))
        return Posted(comment_id, reused=False, body=body)
    except Exception as exc:
        if sent_nothing(exc):
            raise
        log.warning("github.comment_outcome_unknown", repo=repo, number=number, error=type(exc).__name__)
        try:
            found = await find_marked_comment(github, repo, number, marker, own=own, since=since)
        except Exception:
            log.warning("github.comment_lookup_failed", repo=repo, number=number, exc_info=True)
            raise exc from None
        if found is None:
            raise
        log.info("github.comment_found_after_failure", repo=repo, number=number, comment_id=found.id)
        return Posted(found.id, reused=True, body=without_marker(found.body, marker))


class PullRequestRefused(RuntimeError):
    """``open_pull_request`` was called with a gate decision that does not allow a PR (G2)."""


class ForeignPullRequest(RuntimeError):
    """An open PR from Odin's branch exists but someone other than Odin opened it: never adopted."""

    def __init__(self, pull: PullRequest) -> None:
        super().__init__(f"pull request #{pull.number} from the branch was not opened by Odin")
        self.pull = pull


@dataclass(frozen=True)
class OpenedPullRequest:
    pull: PullRequest
    # True: Odin's open PR from the branch already existed (an earlier attempt, or 422 / an ambiguous
    # failure found it); Odin did not create one now.
    adopted: bool


def already_exists(exc: BaseException) -> bool:
    """GitHub's 422 for a second PR from the same head into the same base."""
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code != 422:
        return False
    try:
        text = exc.response.text
    except (httpx.ResponseNotRead, UnicodeDecodeError):
        return False
    return "already exists" in text.lower()


def _adopt(pull: PullRequest, own: OwnPull) -> OpenedPullRequest:
    if not own(pull):
        raise ForeignPullRequest(pull)
    return OpenedPullRequest(pull, adopted=True)


async def open_pull_request(
    github: GitHubGateway, repo: str, *, head: str, base: str, title: str, body: str, gate: GateDecision,
    own: OwnPull,
) -> OpenedPullRequest:  # fmt: skip
    """Adopt Odin's open PR from ``head`` into ``base``, else create it (ready for review). Refuses
    unless ``gate.allowed`` (G2: the caller evaluated ``evaluate_pr_gate`` on the live head right
    before). An open PR from the branch that ``own`` does not recognise raises ``ForeignPullRequest``.
    Never creates twice: 422 "already exists" and ambiguous failures look the PR up again; found =
    adopted, not found = the original error is raised (the next attempt looks first)."""
    if not gate.allowed:
        raise PullRequestRefused("; ".join(gate.reasons) or "the PR gate did not allow a pull request")
    existing = await github.find_open_pull_request(repo, head=head, base=base)
    if existing is not None:
        log.info("github.pull_request_exists", repo=repo, number=existing.number)
        return _adopt(existing, own)
    try:
        return OpenedPullRequest(
            await github.create_pull_request(repo, head=head, base=base, title=title, body=body), adopted=False
        )
    except Exception as exc:
        exists = already_exists(exc)
        if not exists and sent_nothing(exc):
            raise
        log.warning("github.pull_request_outcome_unknown", repo=repo, already_exists=exists,
                    error=type(exc).__name__)  # fmt: skip
        try:
            found = await github.find_open_pull_request(repo, head=head, base=base)
        except Exception:
            log.warning("github.pull_request_lookup_failed", repo=repo, exc_info=True)
            raise exc from None
        if found is None:
            raise
        return _adopt(found, own)


async def close_own_pull_request(
    github: GitHubGateway, repo: str, *, head: str, base: str, own: OwnPull
) -> PullRequest | None:
    """Close Odin's open PR from ``head`` into ``base`` and return it; None if there is none (or the
    open one is someone else's: left alone). Idempotent: a closed PR is no longer listed. Errors are
    raised (the caller's step is retried; the next attempt looks again)."""
    pull = await github.find_open_pull_request(repo, head=head, base=base)
    if pull is None or not own(pull):
        return None
    await github.close_pull_request(repo, pull.number)
    log.warning("github.pull_request_closed", repo=repo, number=pull.number)
    return pull
