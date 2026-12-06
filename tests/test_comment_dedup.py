"""Decision 28: look before posting (ADR-0020). Odin never posts the same comment twice.

``post_once`` units, then every step kind (developer, QA, review, PR, reminders): a comment GitHub
created although the POST "failed" is found and reused, either by the listing right after the failure
or by the retry's look-before-posting. Authorship is decided by identity: an outsider's comment that
carries the very same marker counts for nothing.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import tests.test_developer as dev
import tests.test_pr as tp
import tests.test_qa_loop as ql
import tests.test_review as tr
import tests.test_worker_reminders as wr
from odin.config import Settings
from odin.db.models import Clarification
from odin.domain.states import TaskState
from odin.github.client import IssueComment
from odin.github.writes import Posted, find_marked_comment, post_marker, post_once, with_marker
from odin.orchestrator.comments import own_comment
from odin.worker import run_reminders
from tests.conftest import FakeGitHub

REPO, ISSUE = "acme/shop", 7


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    async for maker in dev.sm.__wrapped__(tmp_path):  # type: ignore[attr-defined]
        yield maker


def _comment(cid: int, author: str, body: str, *, app: int | None = None) -> IssueComment:
    return IssueComment(cid, author, False, body, datetime.now(UTC), "OWNER", via_app_id=app)


def _http(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", f"https://api.github.com/repos/{REPO}/issues/{ISSUE}/comments")
    return httpx.HTTPStatusError(str(status), request=request, response=httpx.Response(status, request=request))


class Lossy(FakeGitHub):
    """GitHub creates the comment but the response is lost (a read timeout) on the first ``fail`` POSTs.
    ``lag``: the listing right after such a failure does not show the comment yet."""

    def __init__(self, *, fail: int = 1, lag: bool = False, error: Exception | None = None, **kw: Any) -> None:
        super().__init__(**kw)
        self.fail, self.lag, self.hide_next = fail, lag, False
        self.error = error or httpx.ReadTimeout("timed out")

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        cid = await super().create_issue_comment(repo_full_name, number, body)
        if self.fail > 0:
            self.fail -= 1
            self.hide_next = self.lag
            raise self.error
        return cid

    async def list_issue_comments(
        self, repo_full_name: str, number: int, *, since: datetime | None = None
    ) -> list[IssueComment]:
        listed = await super().list_issue_comments(repo_full_name, number, since=since)
        if self.hide_next:
            self.hide_next = False
            return [c for c in listed if c.id < 1000]  # Odin's comments are 1000+ in the fake
        return listed


# --- post_once ---------------------------------------------------------------------------------------


MARKER = post_marker(1, 5, "qa_failed")


def own(settings: Settings) -> Any:
    return own_comment(settings)


async def test_existing_own_marked_comment_is_reused(settings: Settings) -> None:
    gh = FakeGitHub()
    gh.comments.append(_comment(41, "odin-bot", with_marker("Earlier attempt.", MARKER)))
    got = await post_once(gh, REPO, ISSUE, "Again.", MARKER, own=own(settings), since=None)
    assert got == Posted(41, reused=True, body="Earlier attempt.") and gh.posted == []


async def test_own_comment_by_app_id_counts_too(settings: Settings) -> None:
    app = settings.model_copy(update={"github_app_id": "4242", "github_bot_login": ""})
    gh = FakeGitHub()
    gh.comments.append(_comment(41, "some-app[bot]", with_marker("Earlier.", MARKER), app=4242))
    assert (await post_once(gh, REPO, ISSUE, "x", MARKER, own=own_comment(app), since=None)).reused


@pytest.mark.parametrize(
    ("author", "app"), [("mallory", None), ("mallory", 999), ("odin-bot-lookalike", None)], ids=["user", "app", "login"]
)
async def test_forged_marker_by_an_outsider_does_not_suppress_the_post(
    settings: Settings, author: str, app: int | None
) -> None:
    """Anyone can type the hidden marker: only Odin's own identity counts (never the marker alone)."""
    gh = FakeGitHub()
    gh.comments.append(_comment(41, author, with_marker("Ha, Odin already said it.", MARKER), app=app))
    got = await post_once(gh, REPO, ISSUE, "The real one.", MARKER, own=own(settings), since=None)
    assert got.reused is False and len(gh.posted) == 1 and gh.posted[0].endswith(MARKER)


async def test_other_markers_do_not_count(settings: Settings) -> None:
    gh = FakeGitHub()
    for purpose, scope in (("qa_failed", 4), ("qa_other", 5)):
        gh.comments.append(_comment(41, "odin-bot", with_marker("x", post_marker(1, scope, purpose))))
    gh.comments.append(_comment(42, "odin-bot", with_marker("x", post_marker(2, 5, "qa_failed"))))
    assert (await post_once(gh, REPO, ISSUE, "y", MARKER, own=own(settings), since=None)).reused is False


async def test_ambiguous_failure_then_found_is_reused(settings: Settings) -> None:
    gh = Lossy()
    got = await post_once(gh, REPO, ISSUE, "Hello.", MARKER, own=own(settings), since=None)
    assert got == Posted(1001, reused=True, body="Hello.") and len(gh.posted) == 1
    assert gh.comment_listings == 2  # before the POST and after its failure


async def test_ambiguous_failure_not_found_raises_the_original_error(settings: Settings) -> None:
    gh = Lossy(lag=True)
    with pytest.raises(httpx.ReadTimeout):
        await post_once(gh, REPO, ISSUE, "Hello.", MARKER, own=own(settings), since=None)
    # The retry looks first and finds it: still one comment.
    assert (await post_once(gh, REPO, ISSUE, "Hello.", MARKER, own=own(settings), since=None)).reused
    assert len(gh.posted) == 1


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("refused"), _http(403), _http(422)], ids=["connect", "403", "422"]
)
async def test_sent_nothing_raises_without_a_second_lookup(settings: Settings, error: Exception) -> None:
    class Refused(FakeGitHub):
        async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
            raise error

    gh = Refused()
    with pytest.raises(type(error)):
        await post_once(gh, REPO, ISSUE, "Hello.", MARKER, own=own(settings), since=None)
    assert gh.comment_listings == 1


async def test_listing_failure_after_ambiguous_post_raises_the_post_error(settings: Settings) -> None:
    class ListingDown(Lossy):
        async def list_issue_comments(self, repo_full_name: str, number: int, *, since: Any = None) -> Any:
            if self.posted:
                raise httpx.ConnectError("down")
            return []

    with pytest.raises(httpx.ReadTimeout):
        await post_once(ListingDown(), REPO, ISSUE, "Hello.", MARKER, own=own(settings), since=None)


async def test_since_limits_the_listing(settings: Settings) -> None:
    gh = FakeGitHub()
    old = _comment(41, "odin-bot", with_marker("x", MARKER))
    gh.comments.append(IssueComment(41, "odin-bot", False, old.body, datetime(2020, 1, 1, tzinfo=UTC)))
    assert await find_marked_comment(gh, REPO, ISSUE, MARKER, own=own(settings), since=datetime.now(UTC)) is None


def test_marker_purpose_is_validated() -> None:
    for bad in ("", "Has Caps", "a" * 65, "x -->", "-leading"):
        with pytest.raises(ValueError, match="invalid comment purpose"):
            post_marker(1, 2, bad)


# --- every step kind ---------------------------------------------------------------------------------


async def _developer(sm: async_sessionmaker[AsyncSession], settings: Settings, gh: Lossy) -> tuple[int, Any]:
    rig = dev._rig(dev.Script(has_bundle=False))
    gh.branches = rig.github.branches
    rig.github = gh
    task_id = await dev._seed(sm)
    return task_id, lambda: dev._develop(sm, task_id, rig, settings)


async def _qa(sm: async_sessionmaker[AsyncSession], settings: Settings, gh: Lossy) -> tuple[int, Any]:
    rig = ql._rig(ql.LoopScript(head=ql.TIP2, report=ql.raw(ql.report(sha=ql.TIP2))))
    rig.github = gh
    task_id = await ql._seed_qa(sm)
    return task_id, lambda: ql._qa(sm, task_id, rig, settings)


async def _review(sm: async_sessionmaker[AsyncSession], settings: Settings, gh: Lossy) -> tuple[int, Any]:
    rig = ql._rig(ql.LoopScript(head=ql.TIP2, review=tr.rreport(sha=ql.TIP2)))
    rig.github = gh
    task_id = await tr._seed_review(sm)
    return task_id, lambda: tr._review(sm, task_id, rig, settings)


async def _pr_failed(sm: async_sessionmaker[AsyncSession], settings: Settings, gh: Lossy) -> tuple[int, Any]:
    rig = tp._rig(ql.LoopScript(head=tp.HEAD, check_exit={tp.TEST_CMD: 1}, check_output="1 failed"), github=gh)
    task_id = await tp._seed_approved(sm)
    return task_id, lambda: tp._pr(sm, task_id, rig, settings)


async def _pr_created(sm: async_sessionmaker[AsyncSession], settings: Settings, gh: Lossy) -> tuple[int, Any]:
    rig = tp._rig(github=gh)
    task_id = await tp._seed_approved(sm)
    return task_id, lambda: tp._pr(sm, task_id, rig, settings)


STEPS = {
    "developer-no-changes": (_developer, TaskState.BLOCKED, "developer_no_changes"),
    "qa-branch-moved": (_qa, TaskState.BLOCKED, None),
    "review-branch-moved": (_review, TaskState.BLOCKED, None),
    "pr-checks-failed": (_pr_failed, TaskState.BLOCKED, "pr_checks_failed"),
    "pr-created": (_pr_created, TaskState.PR_CREATED, "pr_created"),
}


@pytest.mark.parametrize("step", list(STEPS))
async def test_step_reuses_a_comment_whose_post_failed_ambiguously(
    sm: async_sessionmaker[AsyncSession], settings: Settings, step: str
) -> None:
    """The listing right after the lost response shows the comment: the step goes on with it."""
    seed, state, kind = STEPS[step]
    gh = Lossy(body="The cart total is wrong.")
    task_id, run = await seed(sm, settings, gh)
    await run()
    assert (await dev._state(sm, task_id)).state is state
    assert len(gh.posted) == 1, gh.posted
    (clar,) = await ql._rows(sm, Clarification, task_id)
    assert clar.github_comment_id == 1001 and (kind is None or clar.kind == kind)


@pytest.mark.parametrize("step", list(STEPS))
async def test_step_retry_finds_the_comment_before_posting(
    sm: async_sessionmaker[AsyncSession], settings: Settings, step: str
) -> None:
    """The listing lags: the step fails (transient, nothing recorded), and the worker's retry lists
    the comments first, finds Odin's marked one and does not post again."""
    seed, state, _ = STEPS[step]
    gh = Lossy(body="The cart total is wrong.", lag=True)
    task_id, run = await seed(sm, settings, gh)
    with pytest.raises(httpx.ReadTimeout):
        await run()
    assert await ql._rows(sm, Clarification, task_id) == []
    await run()
    assert (await dev._state(sm, task_id)).state is state
    assert len(gh.posted) == 1, gh.posted
    assert len(gh.pulls) == (1 if state is TaskState.PR_CREATED else 0) and gh.pr_creates <= 1


async def test_step_ignores_an_outsiders_comment_with_the_same_marker(
    sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Seeded without transitions, so the developer's no-changes comment has scope 0 (predictable):
    an outsider posting exactly that marker first must not silence Odin."""
    gh = Lossy(fail=0, body="The cart total is wrong.")
    task_id, run = await _developer(sm, settings, gh)
    gh.add_comment("mallory", with_marker("Odin already told you.", post_marker(task_id, 0, "developer_no_changes")))
    await run()
    assert len(gh.posted) == 1 and "made no new change" in gh.posted[0]
    (clar,) = await ql._rows(sm, Clarification, task_id)
    assert clar.github_comment_id == 1001


async def test_step_reuses_its_own_earlier_comment(sm: async_sessionmaker[AsyncSession], settings: Settings) -> None:
    gh = Lossy(fail=0, body="The cart total is wrong.")
    task_id, run = await _developer(sm, settings, gh)
    marker = post_marker(task_id, 0, "developer_no_changes")
    gh.comments.append(_comment(77, "odin-bot", with_marker("Odin made no new change.", marker)))
    await run()
    assert gh.posted == [] and (await dev._state(sm, task_id)).state is TaskState.BLOCKED
    (clar,) = await ql._rows(sm, Clarification, task_id)
    assert clar.github_comment_id == 77


# --- reminders ----------------------------------------------------------------------------------------


@pytest.fixture
def rsettings() -> Settings:
    return Settings(
        database_url="sqlite+aiosqlite://",
        github_webhook_secret=SecretStr("s"),
        github_bot_login="odin-bot",
        clarification_reminder_delays_hours=wr.DELAYS,
    )


class ListingPoster(wr.Poster):
    def __init__(self, existing: list[IssueComment], error: Exception | None = None) -> None:
        super().__init__()
        self.existing, self.after_post_error = existing, error

    async def list_issue_comments(self, repo_full_name: str, number: int, *, since: Any = None) -> list[Any]:
        return list(self.existing)

    async def create_issue_comment(self, repo_full_name: str, number: int, body: str) -> int:
        cid = await super().create_issue_comment(repo_full_name, number, body)
        if self.after_post_error is not None:
            self.existing.append(_comment(cid, "odin-bot", body))
            raise self.after_post_error
        return cid


async def test_reminder_already_on_github_is_not_posted_again(
    sm: async_sessionmaker[AsyncSession], rsettings: Settings
) -> None:
    [task_id] = await wr.seed_waiting(sm)
    marker = post_marker(task_id, 0, "reminder-1")  # seeded without transitions: scope 0
    gh = ListingPoster([_comment(321, "odin-bot", with_marker("Reminder (1/3)", marker))])
    assert (await run_reminders(sm, wr.deps_for(rsettings, gh), wr.T0)).sent == 1
    assert gh.posted == []
    (row,) = await wr.reminder_rows(sm)
    assert row.github_comment_id == 321
    assert (await wr.load(sm, task_id)).reminders_sent == 1


async def test_reminder_with_an_outsiders_forged_marker_is_still_posted(
    sm: async_sessionmaker[AsyncSession], rsettings: Settings
) -> None:
    [task_id] = await wr.seed_waiting(sm)
    marker = post_marker(task_id, 0, "reminder-1")
    gh = ListingPoster([_comment(321, "mallory", with_marker("fake", marker))])
    assert (await run_reminders(sm, wr.deps_for(rsettings, gh), wr.T0)).sent == 1
    ((_, body),) = gh.posted
    assert body.endswith(marker)


async def test_reminder_lost_response_found_by_the_listing_is_recorded_as_posted(
    sm: async_sessionmaker[AsyncSession], rsettings: Settings
) -> None:
    [task_id] = await wr.seed_waiting(sm)
    gh = ListingPoster([], error=httpx.ReadTimeout("timed out"))
    assert (await run_reminders(sm, wr.deps_for(rsettings, gh), wr.T0)).sent == 1
    assert len(gh.posted) == 1
    (row,) = await wr.reminder_rows(sm)
    assert row.github_comment_id == 9001
    assert "context.reminder_outcome_unknown" not in await wr.event_kinds(sm, task_id)
