"""QA probes for the agent-readiness gate (ADR-0015).

Tests pin behaviour QA probed: sound behaviour, plus regressions for the defects QA found
(R1-R3), all fixed.
"""

import re
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.config import Settings
from odin.db.models import Repository, Task
from odin.domain.agent_docs import MAX_DOC_PATH_CHARS, MAX_DOC_PATHS, check_comment_template, render_comment_template
from odin.domain.commands import has_odin_command
from odin.domain.states import TaskState
from odin.github.client import GitHubClient, IssueSnapshot, RepoFile
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import render_not_agent_ready, run_context_validation
from tests.conftest import FakeGitHub, comment_payload, issue_payload, send_webhook
from tests.test_intake_and_context import SUFFICIENT, ScriptedValidator

ROOT = Path(__file__).resolve().parents[1]
GITHUB_COMMENT_MAX_CHARS = 65536  # GitHub rejects longer issue comments with 422


def _file(name: str, size: int = 1000, type_: str = "file") -> dict[str, Any]:
    return {"name": name, "type": type_, "size": size}


async def _task(session: AsyncSession) -> Task:
    session.expire_all()
    return (await session.execute(select(Task))).scalar_one()


class _Auth:
    async def installation_token(self, installation_id: int) -> str:
        return "ghs_test"

    def invalidate(self, installation_id: int, token: str | None = None) -> None:
        pass


def _client(handler: Any) -> GitHubClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return GitHubClient(cast(Any, _Auth()), 42, api_url="https://api.github.com", http=http)


class CountingGitHub(FakeGitHub):
    """Counts issue fetches and records whether a session transaction was open at each slow call."""

    def __init__(self, session: AsyncSession, **kw: Any) -> None:
        super().__init__(**kw)
        self._session = session
        self.snapshot_calls = 0
        self.tx_open_at: dict[str, bool] = {}

    async def find_agent_docs(self, repo_full_name: str, paths: Any, **kw: Any) -> list[RepoFile]:
        self.tx_open_at["find_agent_docs"] = self._session.in_transaction()
        return await super().find_agent_docs(repo_full_name, paths, **kw)

    async def get_issue_snapshot(self, repo_full_name: str, number: int) -> IssueSnapshot:
        self.snapshot_calls += 1
        self.tx_open_at["get_issue_snapshot"] = self._session.in_transaction()
        return await super().get_issue_snapshot(repo_full_name, number)


class TxValidator(ScriptedValidator):
    def __init__(self, session: AsyncSession, *verdicts: Any) -> None:
        super().__init__(*verdicts)
        self._session = session
        self.tx_open: list[bool] = []

    async def evaluate(self, issue: IssueSnapshot) -> Any:
        self.tx_open.append(self._session.in_transaction())
        return await super().evaluate(issue)


async def _claimed_task(client: AsyncClient, session: AsyncSession) -> Task:
    """Like the worker runner: load the task, commit (expire_on_commit=False), hand it over clean."""
    await send_webhook(client, "issues", issue_payload("labeled"), "d1")
    task = await _task(session)
    await session.commit()
    assert not session.in_transaction()
    return task


# --- zero tokens ------------------------------------------------------------------------------------


async def test_refusal_skips_issue_fetch_and_validator(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    task = await _claimed_task(client, session)
    gh = CountingGitHub(session, tree={"": [_file("README.md")]})
    v = TxValidator(session, SUFFICIENT)
    await run_context_validation(session, task, gh, v, settings)
    await session.commit()
    assert (await _task(session)).state is TaskState.BLOCKED
    assert gh.snapshot_calls == 0 and v.seen == [] and len(gh.posted) == 1
    # ADR-0012: the GitHub listing ran before any statement in this session.
    assert gh.tx_open_at == {"find_agent_docs": False}


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectTimeout("slow"),
        ValueError("bad json"),
        httpx.HTTPStatusError(
            "500",
            request=httpx.Request("GET", "https://api.github.com/x"),
            response=httpx.Response(500, request=httpx.Request("GET", "https://api.github.com/x")),
        ),
    ],
)
async def test_any_gate_error_never_reaches_validator_or_posts(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings, exc: Exception
) -> None:
    task = await _claimed_task(client, session)

    class Broken(CountingGitHub):
        async def find_agent_docs(self, repo_full_name: str, paths: Any, **kw: Any) -> list[RepoFile]:
            raise exc

    gh = Broken(session)
    v = ScriptedValidator(SUFFICIENT)
    with pytest.raises(type(exc)):
        await run_context_validation(session, task, gh, v, settings)
    assert v.seen == [] and gh.posted == [] and gh.snapshot_calls == 0


async def test_ready_path_opens_no_transaction_before_validator(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    task = await _claimed_task(client, session)
    gh = CountingGitHub(session)
    v = TxValidator(session, SUFFICIENT)
    # The worker passes the spend it read before the step (ADR-0016); without it the step would
    # query it itself, which opens a transaction (only direct callers such as tests do that).
    await run_context_validation(session, task, gh, v, settings, spent_usd=0.0)
    assert v.tx_open == [False]
    assert gh.tx_open_at == {"find_agent_docs": False, "get_issue_snapshot": False}
    await session.commit()
    assert (await _task(session)).state is TaskState.READY_TO_START


# --- misclassification ------------------------------------------------------------------------------


async def test_submodule_listed_as_file_with_size_zero_is_refused(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    # GitHub reports submodules as type "file" (size 0) in directory listings.
    task = await _claimed_task(client, session)
    gh = FakeGitHub(tree={"": [_file("CLAUDE.md", 0, "file")]})
    v = ScriptedValidator(SUFFICIENT)
    await run_context_validation(session, task, gh, v, settings.model_copy(update={"agent_docs_min_bytes": 1}))
    await session.commit()
    assert (await _task(session)).state is TaskState.BLOCKED and v.seen == []


async def test_dot_claude_directory_case_is_exact_but_root_names_are_not(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    task = await _claimed_task(client, session)
    gh = FakeGitHub(tree={"": [_file(".Claude", 0, "dir")], ".Claude": [_file("CLAUDE.md", 900)]})
    await run_context_validation(session, task, gh, ScriptedValidator(SUFFICIENT), settings)
    await session.commit()
    # Documented in ADR-0015: directories match exactly, so `.Claude/` does not count.
    assert (await _task(session)).state is TaskState.BLOCKED
    assert gh.contents_calls == ["", ".claude"]


# --- template / comment safety ----------------------------------------------------------------------


async def test_operator_template_with_odin_command_line_never_retriggers(
    client: AsyncClient, session: AsyncSession, repo: Repository, settings: Settings
) -> None:
    custom = settings.model_copy(update={"agent_docs_comment": "/odin\n@someone add {files}, then {label}"})
    task = await _claimed_task(client, session)
    gh = FakeGitHub(tree={"": []})
    await run_context_validation(session, task, gh, ScriptedValidator(), custom)
    await session.commit()
    [body] = gh.posted
    assert body.startswith(CLARIFICATION_MARKER + "\n")
    assert has_odin_command(body)  # the operator wrote a command line ...
    # ... but Odin's own comment is ignored by identity and, without the bot login, by the marker.
    for i, sender in enumerate(["odin-bot", "someone-else"]):
        payload = comment_payload(body, sender=sender, association="OWNER", comment_id=500 + i)
        await send_webhook(client, "issue_comment", payload, f"d-own-{i}")
        assert (await _task(session)).state is TaskState.BLOCKED


@pytest.mark.parametrize(
    "template",
    ["{files:}", "{min_bytes:}", "{{files}}", "{{{files}}}", "}}{{", "{label}{label}", "x\n{files}\n<!-- y -->"],
)
def test_template_accepted_by_check_always_renders(template: str) -> None:
    check_comment_template(template)
    render_comment_template(template, files="F", label="L", min_bytes=5)


@pytest.mark.parametrize(
    "template", ["{files!s}", "{files!}", "{files:{label}}", "{files.__class__}", "{label[0]}", "{0}", "{}", "{", "}"]
)
def test_template_escapes_rejected(template: str) -> None:
    with pytest.raises(ValueError):
        check_comment_template(template)


@pytest.mark.parametrize("label", ["agent", "`odin`", "a``b", "@team", "<b>x</b>", "x|y"])
def test_label_and_paths_render_as_code_spans(settings: Settings, label: str) -> None:
    body = render_not_agent_ready(settings, label)
    assert body.startswith(CLARIFICATION_MARKER + "\n")
    assert not has_odin_command(body)
    spans = re.findall(r"(`+) ?(.*?) ?\1(?!`)", body)
    assert label in [text for _, text in spans]


@pytest.mark.parametrize("path", ["docs/agent  guide.md", "docs/a\u00a0b.md", "docs/a\u2028b.md"])
def test_comment_shows_configured_path_verbatim_or_path_is_rejected(settings: Settings, path: str) -> None:
    try:
        s = Settings(**{**settings.model_dump(), "agent_docs_files": (path,)})
    except ValidationError:
        return  # rejecting such a path at load is an acceptable fix too
    body = render_not_agent_ready(s, "agent")
    assert path in body, "the comment tells the maintainer to add a different file than the gate looks for"


def test_template_whose_render_exceeds_github_limit_rejected_at_load(settings: Settings) -> None:
    long_paths = tuple(f"d{i}/" + "x" * (MAX_DOC_PATH_CHARS - 4 - len(str(i))) for i in range(MAX_DOC_PATHS))
    template = "{files}" * 500
    ok = Settings(**{**settings.model_dump(), "agent_docs_files": long_paths[:1], "agent_docs_comment": "{files}"})
    assert ok.agent_docs_comment == "{files}"
    rendered = render_not_agent_ready(
        settings.model_copy(update={"agent_docs_files": long_paths, "agent_docs_comment": template}), "agent"
    )
    assert len(rendered) > GITHUB_COMMENT_MAX_CHARS  # GitHub would answer 422: BLOCKED with no comment
    with pytest.raises(ValidationError):
        Settings(**{**settings.model_dump(), "agent_docs_files": long_paths, "agent_docs_comment": template})


# --- the real client: encoding, call count, errors --------------------------------------------------


async def test_client_encodes_hostile_directory_segments_and_stays_under_contents() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        if request.url.raw_path == b"/repos/acme/shop/contents":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "Not Found"})

    paths = ["%2e%2e/CLAUDE.md", "a?b/CLAUDE.md", "c#d/CLAUDE.md", "ü/CLAUDE.md", "e f/g/CLAUDE.md", ".../x"]
    found = await _client(handler).find_agent_docs("acme/shop", paths)
    assert found == []
    assert seen == [
        "/repos/acme/shop/contents",
        "/repos/acme/shop/contents/%252e%252e",
        "/repos/acme/shop/contents/a%3Fb",
        "/repos/acme/shop/contents/c%23d",
        "/repos/acme/shop/contents/%C3%BC",
        "/repos/acme/shop/contents/e%20f/g",
        "/repos/acme/shop/contents/...",
    ]


async def test_client_call_count_bounded_by_distinct_directories() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.raw_path.decode())
        return httpx.Response(200, json=[])

    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        agent_docs_files=[f"dir{i}/CLAUDE.md" for i in range(MAX_DOC_PATHS - 1)] + ["CLAUDE.md", "claude.md"] * 5,
    )
    with pytest.raises(ValidationError):
        Settings(_env_file=None, agent_docs_files=[f"d{i}/A.md" for i in range(MAX_DOC_PATHS + 1)])  # type: ignore[call-arg]
    await _client(handler).find_agent_docs("acme/shop", s.agent_docs_files)
    assert len(calls) == MAX_DOC_PATHS and len(set(calls)) == len(calls)  # root + 19 subdirectories


@pytest.mark.parametrize("status", [403, 500])
async def test_client_ready_root_is_not_failed_by_subdirectory_error(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.raw_path == b"/repos/acme/shop/contents":
            return httpx.Response(200, json=[_file("CLAUDE.md", 4096)])
        return httpx.Response(status, json={"message": "nope"})

    # A repo with a valid root guide should not be BLOCKED (403) or retried (5xx) because of `.claude/`.
    found = await _client(handler).find_agent_docs("acme/shop", ["CLAUDE.md", ".claude/CLAUDE.md"])
    assert [f.path for f in found] == ["CLAUDE.md"]


# --- settings ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"ODIN_AGENT_DOCS_REQUIRED": "false"}, ("agent_docs_required", False)),
        ({"ODIN_AGENT_DOCS_REQUIRED": "0"}, ("agent_docs_required", False)),
        ({"ODIN_AGENT_DOCS_FILES": '["docs/AI.md"]'}, ("agent_docs_files", ("docs/AI.md",))),
        ({"ODIN_AGENT_DOCS_MIN_BYTES": "1"}, ("agent_docs_min_bytes", 1)),
        ({"ODIN_AGENT_DOCS_COMMENT": "Add {files}"}, ("agent_docs_comment", "Add {files}")),
    ],
)
def test_env_vars_parse(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: tuple[str, Any]) -> None:
    for k, val in env.items():
        monkeypatch.setenv(k, val)
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert getattr(s, expected[0]) == expected[1]


@pytest.mark.parametrize(
    "env",
    [
        {"ODIN_AGENT_DOCS_REQUIRED": "maybe"},
        {"ODIN_AGENT_DOCS_FILES": "CLAUDE.md,AGENTS.md"},
        {"ODIN_AGENT_DOCS_FILES": '"CLAUDE.md"'},
        {"ODIN_AGENT_DOCS_FILES": "[1]"},
        {"ODIN_AGENT_DOCS_FILES": "[]"},
        {"ODIN_AGENT_DOCS_FILES": '["../CLAUDE.md"]'},
        {"ODIN_AGENT_DOCS_MIN_BYTES": "1e3"},
        {"ODIN_AGENT_DOCS_COMMENT": "{files"},
    ],
)
def test_invalid_env_rejected_at_load(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for k, val in env.items():
        monkeypatch.setenv(k, val)
    with pytest.raises(Exception, match=r"agent_docs|ODIN_AGENT_DOCS"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_env_example_documents_every_setting_with_the_code_default() -> None:
    text = (ROOT / ".env.example").read_text()
    documented = dict(re.findall(r"^# (ODIN_AGENT_DOCS_[A-Z_]+)=(.*)$", text, re.MULTILINE))
    defaults = Settings.model_fields
    assert set(documented) == {f"ODIN_{name.upper()}" for name in defaults if name.startswith("agent_docs_")}
    assert documented["ODIN_AGENT_DOCS_REQUIRED"] == str(defaults["agent_docs_required"].default).lower()
    assert documented["ODIN_AGENT_DOCS_MIN_BYTES"] == str(defaults["agent_docs_min_bytes"].default)
    assert documented["ODIN_AGENT_DOCS_COMMENT"] == defaults["agent_docs_comment"].default
    files = cast(tuple[str, ...], defaults["agent_docs_files"].default)
    assert documented["ODIN_AGENT_DOCS_FILES"] == "[" + ",".join(f'"{p}"' for p in files) + "]"
