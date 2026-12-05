"""Agent-readiness gate (product decision 14, ADR-0015): a target repo without a non-empty agent
guide is refused with a comment and BLOCKED, before any LLM token is spent."""

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from odin.config import Settings
from odin.db.models import Clarification, Repository, Task, TaskEvent
from odin.domain.agent_docs import DEFAULT_COMMENT_TEMPLATE, check_comment_template, check_doc_path
from odin.domain.commands import has_odin_command
from odin.domain.states import TaskState
from odin.github.client import GitHubClient, RepoFile
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import render_not_agent_ready, run_context_validation
from odin.services.tasks import TaskSuperseded
from odin.worker import WorkerDeps, classify_failure, run_reminders
from tests.conftest import FakeGitHub, comment_payload, issue_payload, send_webhook, strip_post_marker
from tests.test_intake_and_context import INSUFFICIENT, SUFFICIENT, ScriptedValidator


def _file(name: str, size: int = 1000, type_: str = "file") -> dict[str, Any]:
    return {"name": name, "type": type_, "size": size}


async def _task(session: AsyncSession) -> Task:
    session.expire_all()
    return (await session.execute(select(Task))).scalar_one()


async def _events(session: AsyncSession, kind: str) -> list[dict[str, Any]]:
    rows = (await session.execute(select(TaskEvent).where(TaskEvent.kind == kind).order_by(TaskEvent.id))).scalars()
    return [e.payload for e in rows]


async def _kinds(session: AsyncSession) -> list[str]:
    return list((await session.execute(select(Clarification.kind).order_by(Clarification.id))).scalars())


async def _labeled_and_validate(
    client: AsyncClient, session: AsyncSession, gh: FakeGitHub, v: ScriptedValidator, settings: Settings
) -> Task:
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    task = await _task(session)
    await run_context_validation(session, task, gh, v, settings)
    await session.commit()
    return task


def _visible(body: str) -> str:
    assert body.startswith(CLARIFICATION_MARKER + "\n")
    return strip_post_marker(body).removeprefix(CLARIFICATION_MARKER + "\n")


# --- the gate in run_context_validation -----------------------------------------------------------


async def test_ready_repo_runs_validator_and_records_docs(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub(tree={"": [_file("CLAUDE.md", 900), _file("AGENTS.md", 10), _file("README.md")]})
    v = ScriptedValidator(SUFFICIENT)
    task = await _labeled_and_validate(client, session, gh, v, settings)

    assert task.state is TaskState.READY_TO_START
    assert len(v.seen) == 1 and gh.posted == []
    # Only docs that count are recorded (AGENTS.md is below the minimum).
    assert await _events(session, "context.agent_docs") == [
        {"files": [{"path": "CLAUDE.md", "size": 900}], "min_bytes": 200}
    ]
    # The root already has a guide that counts, so `.claude/` is not listed (QA-R2): one API call.
    assert gh.contents_calls == [""]


async def test_missing_docs_comment_blocks_and_spends_no_tokens(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub(tree={"": [_file("README.md"), _file("src", 0, "dir")]})
    v = ScriptedValidator(SUFFICIENT)
    task = await _labeled_and_validate(client, session, gh, v, settings)

    assert task.state is TaskState.BLOCKED
    assert v.seen == []  # the validator (Claude) was never called: zero tokens
    assert len(gh.posted) == 1
    visible = _visible(gh.posted[0])
    assert visible == (
        "Odin can't work on this repository yet: it has no agent guide of at least 200 bytes. Add `CLAUDE.md`, "
        "`AGENTS.md`, `AGENT.md` or `.claude/CLAUDE.md` to the default branch (paths are relative to the "
        "repository root) describing the project for coding agents: what it is, how to install, test and run it, "
        "where the code lives, and its conventions (it can link to more docs). A coding agent can write it with "
        "Odin's `prompts/setup-target-repo.sh`. Then a maintainer can remove and re-add the `agent` label to "
        "try again."
    )
    assert not has_odin_command(gh.posted[0])
    assert await _kinds(session) == ["not_agent_ready"]
    [posted] = await _events(session, "context.not_agent_ready_posted")
    assert posted == {"comment_id": 1001, "found": [], "min_bytes": 200, "environment_problems": []}
    assert await _events(session, "context.agent_docs") == []
    assert await _events(session, "context.verdict") == []

    # Odin's own comment must not re-trigger anything.
    await send_webhook(client, "issue_comment", comment_payload(gh.posted[0], sender="odin-bot"), "d2")
    assert (await _task(session)).state is TaskState.BLOCKED


@pytest.mark.parametrize("name", ["claude.md", "Agents.md", "agent.MD", "CLAUDE.MD"])
async def test_root_names_match_case_insensitively(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings, name: str
) -> None:
    gh = FakeGitHub(tree={"": [_file(name, 500)]})
    task = await _labeled_and_validate(client, session, gh, ScriptedValidator(SUFFICIENT), settings)
    assert task.state is TaskState.READY_TO_START
    # The path is recorded with the repository's real case.
    assert (await _events(session, "context.agent_docs"))[0]["files"] == [{"path": name, "size": 500}]


@pytest.mark.parametrize("size", [0, 1, 199])
async def test_doc_below_minimum_is_refused(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings, size: int
) -> None:
    gh = FakeGitHub(tree={"": [_file("CLAUDE.md", size)]})
    v = ScriptedValidator(SUFFICIENT)
    task = await _labeled_and_validate(client, session, gh, v, settings)
    assert task.state is TaskState.BLOCKED and v.seen == []
    [posted] = await _events(session, "context.not_agent_ready_posted")
    assert posted["found"] == [{"path": "CLAUDE.md", "size": size}]


async def test_doc_exactly_at_minimum_counts(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub(tree={"": [_file("AGENTS.md", 200)]})
    task = await _labeled_and_validate(client, session, gh, ScriptedValidator(SUFFICIENT), settings)
    assert task.state is TaskState.READY_TO_START


@pytest.mark.parametrize("type_", ["dir", "symlink", "submodule"])
async def test_non_regular_file_named_like_a_doc_is_refused(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings, type_: str
) -> None:
    gh = FakeGitHub(tree={"": [_file("CLAUDE.md", 4096, type_)]})
    v = ScriptedValidator(SUFFICIENT)
    task = await _labeled_and_validate(client, session, gh, v, settings)
    assert task.state is TaskState.BLOCKED and v.seen == []


async def test_nested_claude_md_only_is_ready(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub(tree={"": [_file(".claude", 0, "dir")], ".claude": [_file("claude.md", 300)]})
    task = await _labeled_and_validate(client, session, gh, ScriptedValidator(SUFFICIENT), settings)
    assert task.state is TaskState.READY_TO_START
    assert (await _events(session, "context.agent_docs"))[0]["files"] == [{"path": ".claude/claude.md", "size": 300}]


async def test_nested_directory_is_matched_exactly(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    # Directories are case-sensitive (as in git): `.Claude/CLAUDE.md` is not `.claude/CLAUDE.md`.
    gh = FakeGitHub(tree={"": [], ".Claude": [_file("CLAUDE.md", 300)]})
    task = await _labeled_and_validate(client, session, gh, ScriptedValidator(SUFFICIENT), settings)
    assert task.state is TaskState.BLOCKED


async def test_missing_dot_claude_directory_is_just_absent(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub(tree={"": [_file("README.md")]})  # no `.claude` -> the fake 404s it
    task = await _labeled_and_validate(client, session, gh, ScriptedValidator(SUFFICIENT), settings)
    assert task.state is TaskState.BLOCKED
    assert gh.contents_calls == ["", ".claude"]


@pytest.mark.parametrize(("status", "kind"), [(404, "permanent"), (403, "permanent"), (503, "transient")])
async def test_repo_level_github_error_propagates_and_is_classified(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings, status: int, kind: str
) -> None:
    class Failing(FakeGitHub):
        async def find_agent_docs(self, repo_full_name: str, paths: Any, **kw: Any) -> list[RepoFile]:
            req = httpx.Request("GET", f"https://api.github.com/repos/{repo_full_name}/contents")
            raise httpx.HTTPStatusError(str(status), request=req, response=httpx.Response(status, request=req))

    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    task = await _task(session)
    gh, v = Failing(), ScriptedValidator(SUFFICIENT)
    with pytest.raises(httpx.HTTPStatusError) as err:
        await run_context_validation(session, task, gh, v, settings)
    assert classify_failure(err.value, phase="step", now=0).kind == kind
    assert gh.posted == [] and v.seen == []
    await session.rollback()
    assert await _kinds(session) == []


async def test_missing_root_in_fake_raises_not_refuses(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    gh = FakeGitHub(tree={})
    with pytest.raises(httpx.HTTPStatusError):
        await run_context_validation(session, await _task(session), gh, ScriptedValidator(SUFFICIENT), settings)
    assert gh.posted == []


async def test_superseded_before_post_posts_nothing(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    task = await _task(session)

    class EditLandsDuringCheck(FakeGitHub):
        async def find_agent_docs(self, repo_full_name: str, paths: Any, **kw: Any) -> list[RepoFile]:
            await session.execute(update(Task).where(Task.id == task.id).values(version=Task.version + 1))
            return await super().find_agent_docs(repo_full_name, paths, **kw)

    gh = EditLandsDuringCheck(tree={"": []})
    with pytest.raises(TaskSuperseded):
        await run_context_validation(session, task, gh, ScriptedValidator(SUFFICIENT), settings)
    assert gh.posted == []
    await session.rollback()
    assert (await _task(session)).state is TaskState.VALIDATING_CONTEXT
    assert await _kinds(session) == []


async def test_gate_disabled_runs_validator_without_github_call(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    off = settings.model_copy(update={"agent_docs_required": False})
    gh = FakeGitHub(tree={"": []})
    v = ScriptedValidator(SUFFICIENT)
    task = await _labeled_and_validate(client, session, gh, v, off)
    assert task.state is TaskState.READY_TO_START and len(v.seen) == 1
    assert gh.contents_calls == []
    assert await _events(session, "context.agent_docs") == []


async def test_retrigger_after_adding_doc_proceeds(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub(tree={"": []})
    v = ScriptedValidator(SUFFICIENT)
    task = await _labeled_and_validate(client, session, gh, v, settings)
    assert task.state is TaskState.BLOCKED

    gh.tree[""] = [_file("AGENTS.md", 2000)]  # the maintainer adds a guide ...
    resp = await send_webhook(client, "issues", issue_payload("labeled"), "d-again")  # ... and re-adds the label
    assert resp.status_code == 202
    task = await _task(session)
    assert task.state is TaskState.VALIDATING_CONTEXT
    await run_context_validation(session, task, gh, v, settings)
    await session.commit()
    assert (await _task(session)).state is TaskState.READY_TO_START
    assert len(v.seen) == 1 and len(gh.posted) == 1


async def test_doc_deleted_later_is_caught_on_reevaluation(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    gh = FakeGitHub()
    v = ScriptedValidator(INSUFFICIENT, SUFFICIENT)
    task = await _labeled_and_validate(client, session, gh, v, settings)
    assert task.state is TaskState.WAITING_FOR_CONTEXT

    gh.tree[""] = []
    await send_webhook(client, "issue_comment", comment_payload("expected: show the count"), "d2")
    task = await _task(session)
    assert task.state is TaskState.VALIDATING_CONTEXT
    await run_context_validation(session, task, gh, v, settings)
    await session.commit()
    assert (await _task(session)).state is TaskState.BLOCKED
    assert len(v.seen) == 1  # the reply was not evaluated
    assert await _kinds(session) == ["question", "not_agent_ready"]

    # Guide restored, label re-added: the still-waiting note points at the open questions (comment
    # 1001), never at the refusal (1002): repeat detection reads only kind == "question" rows.
    gh.tree[""] = [_file("CLAUDE.md", 1000)]
    await send_webhook(client, "issues", issue_payload("labeled"), "d3")
    still_open = INSUFFICIENT.model_copy(update={"previous_questions_still_open": True})
    await run_context_validation(session, await _task(session), gh, ScriptedValidator(still_open), settings)
    await session.commit()
    assert (await _task(session)).state is TaskState.WAITING_FOR_CONTEXT
    assert "issuecomment-1001" in gh.posted[-1] and "issuecomment-1002" not in gh.posted[-1]


async def test_reminders_ignore_not_agent_ready(
    client: AsyncClient,
    session: AsyncSession,
    sessionmaker: async_sessionmaker[AsyncSession],
    repo: Repository,
    settings: Settings,
) -> None:
    gh = FakeGitHub(tree={"": []})
    task = await _labeled_and_validate(client, session, gh, ScriptedValidator(), settings)
    assert task.state is TaskState.BLOCKED and task.next_reminder_at is None

    async def resolver(_s: AsyncSession, _r: Repository) -> Any:
        return gh

    await session.commit()
    result = await run_reminders(
        sessionmaker, WorkerDeps(settings=settings, github=resolver), datetime.now(UTC) + timedelta(days=30)
    )
    assert result.sent == 0 and len(gh.posted) == 1


# --- rendering and settings -----------------------------------------------------------------------


def test_custom_files_and_template_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODIN_AGENT_DOCS_FILES", '["docs/AI.md", "CLAUDE.md", "claude.md"]')
    monkeypatch.setenv("ODIN_AGENT_DOCS_MIN_BYTES", "50")
    monkeypatch.setenv("ODIN_AGENT_DOCS_COMMENT", "No guide. Add {files} ({min_bytes}+ bytes), re-add {label}. {{ok}}")
    s = Settings(_env_file=None)
    assert s.agent_docs_files == ("docs/AI.md", "CLAUDE.md")  # case-insensitive duplicate dropped
    assert s.agent_docs_min_bytes == 50
    assert _visible(render_not_agent_ready(s, "odin go")) == (
        "No guide. Add `docs/AI.md` or `CLAUDE.md` (50+ bytes), re-add `odin go`. {ok}"
    )


def test_single_file_and_backtick_label_rendering(settings: Settings) -> None:
    s = settings.model_copy(update={"agent_docs_files": ("AGENTS.md",)})
    visible = _visible(render_not_agent_ready(s, "a`b"))
    assert "Add `AGENTS.md` to the default branch" in visible
    assert "re-add the `` a`b `` label" in visible
    assert "\n" not in visible


def test_whitespace_template_uses_default(settings: Settings) -> None:
    s = settings.model_copy(update={"agent_docs_comment": "   "})
    assert _visible(render_not_agent_ready(s, "agent")).startswith("Odin can't work on this repository yet")


@pytest.mark.parametrize(
    "template",
    ["{}", "{0}", "{files.__class__}", "{label[0]}", "{token}", "{files!r}", "{files:>10}", "{files", "x}", "{"],
)
def test_invalid_template_rejected_at_load(monkeypatch: pytest.MonkeyPatch, template: str) -> None:
    monkeypatch.setenv("ODIN_AGENT_DOCS_COMMENT", template)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "files",
    [
        '["/CLAUDE.md"]',
        '["../CLAUDE.md"]',
        '["a/../CLAUDE.md"]',
        '["./CLAUDE.md"]',
        '["a//CLAUDE.md"]',
        '["docs/"]',
        '[""]',
        '[" CLAUDE.md"]',
        '["CLAUDE\\u0000.md"]',
        '["CLAUDE\\u200b.md"]',
        '["a\\\\CLAUDE.md"]',
        '["' + "x" * 256 + '"]',
        "[]",
        "[" + ",".join(f'"f{i}.md"' for i in range(21)) + "]",
    ],
)
def test_invalid_paths_rejected_at_load(monkeypatch: pytest.MonkeyPatch, files: str) -> None:
    monkeypatch.setenv("ODIN_AGENT_DOCS_FILES", files)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_empty_file_list_allowed_when_gate_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODIN_AGENT_DOCS_FILES", "[]")
    monkeypatch.setenv("ODIN_AGENT_DOCS_REQUIRED", "false")
    assert Settings(_env_file=None).agent_docs_files == ()


@pytest.mark.parametrize("value", ["0", "-1", "1000001"])
def test_min_bytes_bounds(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("ODIN_AGENT_DOCS_MIN_BYTES", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_default_template_and_paths_are_valid() -> None:
    assert check_comment_template(DEFAULT_COMMENT_TEMPLATE) == DEFAULT_COMMENT_TEMPLATE
    for p in Settings(_env_file=None).agent_docs_files:
        assert check_doc_path(p) == p


# --- the real GitHubClient (httpx.MockTransport) --------------------------------------------------


class _Auth:
    async def installation_token(self, installation_id: int) -> str:
        return "ghs_test"

    def invalidate(self, installation_id: int, token: str | None = None) -> None:
        pass


def _client(handler: Any) -> GitHubClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GitHubClient(cast(Any, _Auth()), 42, api_url="https://api.github.com", http=http)


async def test_client_lists_root_and_subdirs_on_default_branch() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        assert request.method == "GET"
        path = request.url.raw_path.decode()
        if path == "/repos/acme/shop/contents":
            return httpx.Response(
                200,
                json=[
                    {"name": "claude.md", "path": "claude.md", "type": "file", "size": 812},
                    {"name": "AGENTS.md", "path": "AGENTS.md", "type": "symlink", "size": 9},
                    {"name": "AGENT.md", "path": "AGENT.md", "type": "dir", "size": 0},
                    {"name": "src", "path": "src", "type": "dir", "size": 0},
                ],
            )
        if path == "/repos/acme/shop/contents/.claude":
            return httpx.Response(200, json=[{"name": "CLAUDE.md", "type": "file", "size": 77}])
        if path == "/repos/acme/shop/contents/docs/agent%20guides":
            return httpx.Response(404, json={"message": "Not Found"})
        if path == "/repos/acme/shop/contents/single%23file":
            # The path is a file, not a directory: GitHub returns an object, not a list.
            return httpx.Response(200, json={"name": "single#file", "type": "file", "size": 5})
        return httpx.Response(500)

    client = _client(handler)
    found = await client.find_agent_docs(
        "acme/shop",
        ["CLAUDE.md", "AGENTS.md", "AGENT.md", ".claude/CLAUDE.md", "docs/agent guides/X.md", "single#file/Y.md"],
        min_bytes=10_000,  # the root's 812-byte file doesn't count, so every subdirectory is listed
    )
    assert found == [
        RepoFile("claude.md", "CLAUDE.md", 812),
        RepoFile(".claude/CLAUDE.md", ".claude/CLAUDE.md", 77),
    ]
    # One call per directory, root first; segments percent-encoded; no ``ref`` (default branch).
    assert [u.raw_path.decode() for u in seen] == [
        "/repos/acme/shop/contents",
        "/repos/acme/shop/contents/.claude",
        "/repos/acme/shop/contents/docs/agent%20guides",
        "/repos/acme/shop/contents/single%23file",
    ]
    assert all(not u.query for u in seen)


async def test_client_root_listed_even_without_root_paths() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.raw_path == b"/repos/acme/shop/contents":
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(200, json=[{"name": "CLAUDE.md", "type": "file", "size": 900}])

    with pytest.raises(httpx.HTTPStatusError) as err:
        await _client(handler).find_agent_docs("acme/shop", [".claude/CLAUDE.md"])
    assert err.value.response.status_code == 404  # a missing repository is an error, not "no docs"


@pytest.mark.parametrize("status", [403, 500])
async def test_client_subdirectory_errors_other_than_404_propagate(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.raw_path == b"/repos/acme/shop/contents":
            return httpx.Response(200, json=[])
        return httpx.Response(status, json={"message": "nope"})

    with pytest.raises(httpx.HTTPStatusError) as err:
        await _client(handler).find_agent_docs("acme/shop", ["CLAUDE.md", ".claude/CLAUDE.md"])
    assert err.value.response.status_code == status


def test_backtick_in_doc_path_rejected_and_length_bound_holds_for_hostile_label() -> None:
    """Review L1: paths can't contain backticks, and the load-time bound covers a backtick-heavy label."""
    from odin.domain.agent_docs import DEFAULT_COMMENT_TEMPLATE, worst_case_comment_length
    from odin.orchestrator.context import render_not_agent_ready

    with pytest.raises(ValidationError):
        Settings(agent_docs_files=("d/``x.md",))
    s = Settings()
    bound = worst_case_comment_length(DEFAULT_COMMENT_TEMPLATE, s.agent_docs_files)
    assert len(render_not_agent_ready(s, "`" * 100)) <= bound + len("<!-- odin:clarification -->\n")
