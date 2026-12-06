"""Decision 32 (ADR-0022): a repository registers itself on its first trigger-label webhook.

The GitHub App's installation is the allowlist: a signed ``issues.labeled`` delivery with
ODIN_DEFAULT_TRIGGER_LABEL and an ``installation.id`` from a repository Odin has no row for creates
the row with the defaults, then the label is handled as usual in the same delivery.
"""

import asyncio
import os
import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from odin.config import Settings
from odin.db.models import Base, Repository, Task, TaskEvent
from odin.domain.repos import is_plain_full_name, is_valid_branch_name, normalize_owners, owner_allowed
from odin.domain.states import TaskState
from odin.main import create_app
from odin.orchestrator.context import run_context_validation
from odin.services import intake
from tests.conftest import API_TOKEN, ISSUE_AUTHOR, FakeGitHub, comment_payload, issue_payload, send_webhook
from tests.test_intake_and_context import SUFFICIENT, ScriptedValidator

NEW_REPO = "acme/fresh"
INSTALLATION = 4242
GITHUB_REPO_ID = 987654
PG_URL = os.environ.get("ODIN_TEST_POSTGRES_URL", "")


def first_trigger(
    *,
    action: str = "labeled",
    label: str | None = "agent",
    installation: Any = INSTALLATION,
    full_name: str = NEW_REPO,
    default_branch: Any = "develop",
    number: int = 7,
    repo_id: Any = GITHUB_REPO_ID,
) -> dict[str, Any]:
    """A delivery from a repository the App is installed on but Odin has no row for."""
    payload = issue_payload(action, number=number, label=label)
    payload["repository"] = {"full_name": full_name, "default_branch": default_branch}
    if repo_id is not None:
        payload["repository"]["id"] = repo_id
    if installation is not None:
        payload["installation"] = {"id": installation}
    return payload


async def _repos(session: AsyncSession) -> list[Repository]:
    session.expire_all()
    return list((await session.execute(select(Repository).order_by(Repository.id))).scalars())


async def _count(session: AsyncSession, model: type[Any]) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def _event_payloads(session: AsyncSession, kind: str) -> list[dict[str, Any]]:
    rows = (await session.execute(select(TaskEvent).where(TaskEvent.kind == kind).order_by(TaskEvent.id))).scalars()
    return [e.payload for e in rows]


@pytest.fixture
async def client_for(
    sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[Any]:
    """Build a webhook client with custom settings (one app per call)."""
    stack: list[Any] = []

    async def make(settings: Settings) -> AsyncClient:
        app = create_app(settings=settings, sessionmaker=sessionmaker)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        c = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        stack.append((lifespan, c))
        return c

    yield make
    for lifespan, c in reversed(stack):
        await c.aclose()
        await lifespan.__aexit__(None, None, None)


# --- registers and continues -----------------------------------------------------------------------


async def test_decision_32_first_labeled_webhook_registers_repo_and_creates_task(
    client: AsyncClient, session: AsyncSession, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    resp = await send_webhook(client, "issues", first_trigger(), "d1")

    assert resp.json()["status"] == "accepted" and resp.json()["task_id"] is not None
    [repo] = await _repos(session)
    assert repo.full_name == NEW_REPO
    assert repo.installation_id == INSTALLATION
    assert repo.enabled is True
    assert repo.trigger_label == settings.default_trigger_label == "agent"
    assert repo.max_fix_iterations == settings.default_max_fix_iterations
    assert repo.budget_usd is None and repo.checks == {}
    assert repo.github_repo_id == GITHUB_REPO_ID
    task = (await session.execute(select(Task))).scalar_one()
    assert task.repository_id == repo.id and task.state is TaskState.VALIDATING_CONTEXT
    assert await _event_payloads(session, "intake.repo_auto_registered") == [
        {
            "repo": NEW_REPO,
            "installation_id": INSTALLATION,
            "github_repo_id": GITHUB_REPO_ID,
            "trigger_label": "agent",
            "trigger": "label",
        }
    ]

    # A redelivery and a later label use the row: no second row, no second registration event.
    await send_webhook(client, "issues", first_trigger(), "d1")
    await send_webhook(client, "issues", first_trigger(number=8), "d2")
    assert len(await _repos(session)) == 1
    assert await _count(session, Task) == 2
    assert len(await _event_payloads(session, "intake.repo_auto_registered")) == 1


async def test_decision_32_default_branch_taken_from_the_payload(client: AsyncClient, session: AsyncSession) -> None:
    await send_webhook(client, "issues", first_trigger(default_branch="release/2.x"), "d1")
    [repo] = await _repos(session)
    assert repo.default_branch == "release/2.x"


@pytest.mark.parametrize("branch", [None, "", "-x", "a..b", "has space", 42, "x" * 201, "main;rm -rf /"])
async def test_decision_32_invalid_or_missing_default_branch_falls_back_to_model_default(
    client: AsyncClient, session: AsyncSession, branch: Any
) -> None:
    await send_webhook(client, "issues", first_trigger(default_branch=branch), "d1")
    [repo] = await _repos(session)
    assert repo.default_branch == Repository.__table__.c.default_branch.default.arg == "main"  # type: ignore[union-attr]


async def test_decision_32_missing_agent_files_block_with_readiness_comment(
    client: AsyncClient, session: AsyncSession, settings: Settings
) -> None:
    """A freshly registered repo goes through the readiness gate like any other (ADR-0015, decision 31)."""
    await send_webhook(client, "issues", first_trigger(), "d1")
    task = (await session.execute(select(Task))).scalar_one()
    gh = FakeGitHub(tree={"": []}, files={})
    v = ScriptedValidator(SUFFICIENT)

    await run_context_validation(session, task, gh, v, settings)
    await session.commit()

    assert task.state is TaskState.BLOCKED
    assert v.seen == []  # no tokens spent
    [body] = gh.posted
    assert "it has no agent guide" in body and "`.odin/Dockerfile` is missing" in body


async def test_decision_32_custom_default_label_used_for_registration(
    client_for: Any, session: AsyncSession, settings: Settings
) -> None:
    custom = settings.model_copy(update={"default_trigger_label": "odin-go"})
    c = await client_for(custom)
    await send_webhook(c, "issues", first_trigger(label="agent"), "d1")
    assert await _repos(session) == []
    await send_webhook(c, "issues", first_trigger(label="odin-go"), "d2")
    [repo] = await _repos(session)
    assert repo.trigger_label == "odin-go"
    assert await _count(session, Task) == 1


# --- does not register -----------------------------------------------------------------------------


async def test_decision_32_disabled_setting_ignores_unknown_repo(
    client_for: Any, session: AsyncSession, settings: Settings
) -> None:
    c = await client_for(settings.model_copy(update={"auto_register_repos": False}))
    resp = await send_webhook(c, "issues", first_trigger(), "d1")
    assert resp.json() == {"status": "accepted", "task_id": None}
    assert await _repos(session) == []
    assert await _count(session, Task) == 0


async def test_decision_32_existing_disabled_repo_stays_ignored_and_unchanged(
    client: AsyncClient, session: AsyncSession
) -> None:
    session.add(
        Repository(full_name=NEW_REPO, enabled=False, trigger_label="agent", default_branch="main", installation_id=1)
    )
    await session.commit()

    resp = await send_webhook(client, "issues", first_trigger(), "d1")

    assert resp.json()["task_id"] is None
    [repo] = await _repos(session)
    assert (repo.enabled, repo.default_branch, repo.installation_id) == (False, "main", 1)
    assert await _count(session, Task) == 0


async def test_decision_32_other_label_creates_nothing(client: AsyncClient, session: AsyncSession) -> None:
    await send_webhook(client, "issues", first_trigger(label="bug"), "d1")
    await send_webhook(client, "issues", first_trigger(label=None), "d2")
    assert await _repos(session) == []
    assert await _count(session, Task) == 0


def odin_comment(
    body: str = "/odin please", *, association: str = "OWNER", sender: str = "maintainer", **repo: Any
) -> dict[str, Any]:
    """An ``issue_comment.created`` from a repository the App is installed on (``first_trigger``'s repo)."""
    payload = comment_payload(body, sender=sender, association=association)
    base = first_trigger(**repo)
    payload["repository"], payload["installation"] = base["repository"], base.get("installation")
    if payload["installation"] is None:
        del payload["installation"]
    return payload


async def test_decision_32_edit_and_non_command_events_from_unknown_repo_create_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    await send_webhook(client, "issues", first_trigger(action="edited"), "d1")
    await send_webhook(client, "issues", first_trigger(action="opened"), "d2")
    await send_webhook(client, "issue_comment", odin_comment("thanks, looks good"), "d3")  # insider, no /odin
    await send_webhook(client, "issue_comment", odin_comment("/odin go", association="NONE", sender="rando"), "d4")
    assert await _repos(session) == []
    assert await _count(session, Task) == 0


async def test_decision_32_insider_odin_command_registers_repo_and_creates_task(
    client: AsyncClient, session: AsyncSession
) -> None:
    resp = await send_webhook(client, "issue_comment", odin_comment(), "d1")
    assert resp.json()["task_id"] is not None
    [repo] = await _repos(session)
    assert (repo.full_name, repo.github_repo_id, repo.installation_id) == (NEW_REPO, GITHUB_REPO_ID, INSTALLATION)
    assert await _event_payloads(session, "intake.repo_auto_registered") == [
        {
            "repo": NEW_REPO,
            "installation_id": INSTALLATION,
            "github_repo_id": GITHUB_REPO_ID,
            "trigger_label": "agent",
            "trigger": "command",
        }
    ]
    assert len(await _event_payloads(session, "intake.command")) == 1
    # A second /odin is a reply on the active task, not a second row or task.
    await send_webhook(client, "issue_comment", odin_comment("/odin also this"), "d2")
    assert len(await _repos(session)) == 1 and await _count(session, Task) == 1


async def test_decision_32_odin_command_gated_like_the_label(
    client_for: Any, session: AsyncSession, settings: Settings
) -> None:
    off = await client_for(settings.model_copy(update={"auto_register_repos": False}))
    await send_webhook(off, "issue_comment", odin_comment(), "d1")
    owners = await client_for(settings.model_copy(update={"auto_register_owners": frozenset({"other"})}))
    await send_webhook(owners, "issue_comment", odin_comment(), "d2")
    await send_webhook(owners, "issue_comment", odin_comment(installation=None), "d3")
    on = await client_for(settings)
    closed = odin_comment()
    closed["issue"]["state"] = "closed"
    await send_webhook(on, "issue_comment", closed, "d4")
    assert await _repos(session) == []

    session.add(Repository(full_name=NEW_REPO, enabled=False))
    await session.commit()
    await send_webhook(on, "issue_comment", odin_comment(), "d5")
    [repo] = await _repos(session)
    assert repo.enabled is False and await _count(session, Task) == 0


@pytest.mark.parametrize("installation", [None, 0, -5, "4242", True, 1.5, {"id": 1}])
async def test_decision_32_missing_or_invalid_installation_creates_nothing(
    client: AsyncClient, session: AsyncSession, installation: Any
) -> None:
    await send_webhook(client, "issues", first_trigger(installation=installation), "d1")
    assert await _repos(session) == []


@pytest.mark.parametrize("full_name", ["", "noslash", "a/b/c", "../etc", "acme/..", "acme/.", "-acme/x", "a b/c"])
async def test_decision_32_non_plain_full_name_creates_nothing(
    client: AsyncClient, session: AsyncSession, full_name: str
) -> None:
    await send_webhook(client, "issues", first_trigger(full_name=full_name), "d1")
    assert await _repos(session) == []


async def test_decision_32_untrusted_template_label_registers_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Registration happens only when the label would start a task: an outsider's issue labelled by
    a template (sender == author, not an insider) is ignored and leaves no row (ADR-0022)."""
    payload = first_trigger()
    payload["issue"]["author_association"] = "NONE"
    await send_webhook(client, "issues", payload, "d1")
    closed = first_trigger()
    closed["issue"]["state"] = "closed"
    await send_webhook(client, "issues", closed, "d2")
    assert await _repos(session) == []


async def test_decision_32_maintainer_labelling_outsiders_issue_registers(
    client: AsyncClient, session: AsyncSession
) -> None:
    payload = first_trigger()
    payload["issue"]["author_association"] = "NONE"
    payload["sender"] = {"login": "maintainer", "type": "User"}
    assert ISSUE_AUTHOR != "maintainer"
    await send_webhook(client, "issues", payload, "d1")
    assert len(await _repos(session)) == 1
    assert await _count(session, Task) == 1


# --- renames, transfers, case (F2, F3) ---------------------------------------------------------------


async def _events_of(session: AsyncSession, kind: str) -> int:
    return len(await _event_payloads(session, kind))


async def test_decision_32_renamed_repo_with_active_task_keeps_its_row_and_task(
    client: AsyncClient, session: AsyncSession
) -> None:
    await send_webhook(client, "issues", first_trigger(), "d1")
    [task_id] = (await session.execute(select(Task.id))).scalars().all()

    # GitHub renamed (or transferred) the repository: same id, new name.
    renamed = "acme-labs/fresh-2"
    resp = await send_webhook(client, "issues", first_trigger(full_name=renamed), "d2")
    assert resp.json()["task_id"] == task_id  # the active task, not a second one
    [repo] = await _repos(session)
    assert repo.full_name == renamed and repo.github_repo_id == GITHUB_REPO_ID
    assert await _count(session, Task) == 1

    # Edits and comments under the new name still reach the task.
    await send_webhook(client, "issues", first_trigger(action="edited", full_name=renamed), "d3")
    await send_webhook(client, "issue_comment", odin_comment("more context", full_name=renamed), "d4")
    assert await _events_of(session, "intake.edited") == 1
    assert await _events_of(session, "intake.comment") == 1
    assert len(await _repos(session)) == 1


async def test_decision_32_renamed_disabled_repo_stays_disabled_and_ignored(
    client: AsyncClient, session: AsyncSession
) -> None:
    session.add(Repository(full_name="acme/old-name", enabled=False, github_repo_id=GITHUB_REPO_ID))
    await session.commit()

    await send_webhook(client, "issues", first_trigger(full_name="acme/new-name"), "d1")
    await send_webhook(client, "issue_comment", odin_comment(full_name="acme/new-name"), "d2")

    [repo] = await _repos(session)
    assert (repo.full_name, repo.enabled) == ("acme/new-name", False)
    assert await _count(session, Task) == 0


async def test_decision_32_rename_onto_a_name_another_row_holds_is_ignored(
    client: AsyncClient, session: AsyncSession
) -> None:
    session.add(Repository(full_name="acme/old", github_repo_id=GITHUB_REPO_ID))
    session.add(Repository(full_name="acme/new"))  # e.g. pre-registered through the API
    await session.commit()

    resp = await send_webhook(client, "issues", first_trigger(full_name="acme/new"), "d1")

    assert resp.json()["task_id"] is None
    repos = await _repos(session)
    assert [(r.full_name, r.github_repo_id) for r in repos] == [("acme/old", GITHUB_REPO_ID), ("acme/new", None)]
    assert await _count(session, Task) == 0


async def test_decision_32_name_held_by_another_github_repo_is_ignored(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The row's repository was renamed away unseen and a new repository took the name."""
    session.add(Repository(full_name=NEW_REPO, github_repo_id=111))
    await session.commit()
    resp = await send_webhook(client, "issues", first_trigger(repo_id=222), "d1")
    assert resp.json()["task_id"] is None
    [repo] = await _repos(session)
    assert repo.github_repo_id == 111 and await _count(session, Task) == 0


@pytest.mark.parametrize("enabled", [True, False])
async def test_decision_32_legacy_row_without_id_is_backfilled(
    client: AsyncClient, session: AsyncSession, enabled: bool
) -> None:
    session.add(Repository(full_name=NEW_REPO, enabled=enabled, trigger_label="agent"))
    await session.commit()

    await send_webhook(client, "issues", first_trigger(label="bug"), "d1")  # any event
    [repo] = await _repos(session)
    assert repo.github_repo_id == GITHUB_REPO_ID and repo.enabled is enabled

    # Once backfilled, a rename keeps the row (and a disabled one stays off).
    await send_webhook(client, "issues", first_trigger(full_name="acme/renamed"), "d2")
    [repo] = await _repos(session)
    assert repo.full_name == "acme/renamed" and repo.enabled is enabled
    assert await _count(session, Task) == (1 if enabled else 0)


@pytest.mark.parametrize("repo_id", ["987654", True, 0, -1, 1.5])
async def test_decision_32_invalid_repository_id_is_never_stored(
    client: AsyncClient, session: AsyncSession, repo_id: Any
) -> None:
    await send_webhook(client, "issues", first_trigger(repo_id=repo_id), "d1")
    [repo] = await _repos(session)
    assert repo.github_repo_id is None


async def test_decision_32_case_variant_of_disabled_row_does_not_register(
    client: AsyncClient, session: AsyncSession
) -> None:
    session.add(Repository(full_name="Acme/Fresh", enabled=False))
    await session.commit()
    await send_webhook(client, "issues", first_trigger(repo_id=None), "d1")
    await send_webhook(client, "issue_comment", odin_comment(repo_id=None), "d2")
    [repo] = await _repos(session)
    assert (repo.full_name, repo.enabled) == ("Acme/Fresh", False)
    assert await _count(session, Task) == 0


async def test_decision_32_case_variant_of_enabled_row_reuses_it(client: AsyncClient, session: AsyncSession) -> None:
    session.add(Repository(full_name="ACME/fresh", trigger_label="agent"))
    await session.commit()
    resp = await send_webhook(client, "issues", first_trigger(repo_id=None), "d1")
    assert resp.json()["task_id"] is not None
    [repo] = await _repos(session)
    assert repo.full_name == "ACME/fresh"
    task = (await session.execute(select(Task))).scalar_one()
    assert task.repository_id == repo.id
    assert await _events_of(session, "intake.repo_auto_registered") == 0


# --- owner allowlist (F1) ----------------------------------------------------------------------------


async def test_decision_32_owner_allowlist(client_for: Any, session: AsyncSession, settings: Settings) -> None:
    c = await client_for(settings.model_copy(update={"auto_register_owners": frozenset({"acme"})}))
    await send_webhook(c, "issues", first_trigger(full_name="stranger/repo", repo_id=1), "d1")
    assert await _repos(session) == []
    await send_webhook(c, "issues", first_trigger(full_name="ACME/repo", repo_id=2), "d2")
    assert [r.full_name for r in await _repos(session)] == ["ACME/repo"]


def test_decision_32_owner_allowlist_setting_and_pure_check() -> None:
    s = Settings(_env_file=None, auto_register_owners=[" Acme ", "acme-Labs"])  # type: ignore[call-arg]
    assert s.auto_register_owners == frozenset({"acme", "acme-labs"})
    assert Settings(_env_file=None).auto_register_owners == frozenset()  # type: ignore[call-arg]
    for bad in (["acme/shop"], ["-acme"], [""], "acme", [3]):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, auto_register_owners=bad)  # type: ignore[call-arg]
    assert owner_allowed("Acme/x", frozenset({"acme"})) and owner_allowed("any/x", frozenset())
    assert not owner_allowed("other/x", frozenset({"acme"}))
    assert normalize_owners(frozenset({"A"})) == frozenset({"a"})


def test_decision_32_owner_allowlist_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODIN_AUTO_REGISTER_OWNERS", '["Acme", "beta"]')
    assert Settings(_env_file=None).auto_register_owners == frozenset({"acme", "beta"})  # type: ignore[call-arg]


# --- concurrency -----------------------------------------------------------------------------------


async def test_decision_32_row_committed_by_concurrent_delivery_is_reused(
    sessionmaker: async_sessionmaker[AsyncSession], session: AsyncSession, settings: Settings
) -> None:
    """The route's lookup missed the row (``repo=None``), then a concurrent first delivery committed
    it: the insert is a no-op (ON CONFLICT DO NOTHING), no error, and this delivery uses that row."""
    async with sessionmaker() as other:
        other.add(Repository(full_name=NEW_REPO, trigger_label="agent", installation_id=INSTALLATION))
        await other.commit()

    task = await intake.handle_issue_labeled(session, first_trigger(), repo=None, settings=settings)
    await session.commit()

    assert task is not None
    repository_id = task.repository_id
    [repo] = await _repos(session)
    assert repository_id == repo.id
    assert await _event_payloads(session, "intake.repo_auto_registered") == []  # this delivery didn't insert


async def test_decision_32_row_registered_concurrently_with_another_label_is_not_triggered(
    sessionmaker: async_sessionmaker[AsyncSession], session: AsyncSession, settings: Settings
) -> None:
    async with sessionmaker() as other:
        other.add(Repository(full_name=NEW_REPO, trigger_label="custom"))
        await other.commit()

    assert await intake.handle_issue_labeled(session, first_trigger(), repo=None, settings=settings) is None
    await session.commit()
    [repo] = await _repos(session)
    assert repo.trigger_label == "custom" and repo.installation_id is None
    assert await _count(session, Task) == 0


@pytest.fixture
async def pg_sm() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    if not PG_URL:
        pytest.skip("set ODIN_TEST_POSTGRES_URL")
    schema = f"odin_autoreg_{uuid.uuid4().hex[:8]}"
    admin = create_async_engine(PG_URL)
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(PG_URL, connect_args={"server_settings": {"search_path": schema}})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def test_decision_32_pg_overlapping_first_deliveries_one_row_no_error(
    pg_sm: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    """Postgres: B's insert waits on A's uncommitted row, then does nothing and continues with it."""
    async with pg_sm() as a, pg_sm() as b:
        task_a = await intake.handle_issue_labeled(a, first_trigger(), repo=None, settings=settings)
        b_run = asyncio.create_task(intake.handle_issue_labeled(b, first_trigger(), repo=None, settings=settings))
        await asyncio.sleep(0.3)
        assert not b_run.done()  # blocked on A's uncommitted unique key
        await a.commit()
        task_b = await b_run
        await b.commit()
        assert task_a is not None and task_b is not None and task_a.id == task_b.id

    async with pg_sm() as s:
        assert len(await _repos(s)) == 1
        assert await _count(s, Task) == 1
        assert len(await _event_payloads(s, "intake.repo_auto_registered")) == 1


# --- API and settings ------------------------------------------------------------------------------


async def test_decision_32_api_default_trigger_label_follows_setting(
    client_for: Any, session: AsyncSession, settings: Settings
) -> None:
    c = await client_for(settings.model_copy(update={"default_trigger_label": "odin-go"}))
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    resp = await c.post("/api/repositories", json={"full_name": "acme/one"}, headers=headers)
    assert resp.status_code == 201 and resp.json()["trigger_label"] == "odin-go"
    resp = await c.post("/api/repositories", json={"full_name": "acme/two", "trigger_label": " ai "}, headers=headers)
    assert resp.status_code == 201 and resp.json()["trigger_label"] == "ai"
    resp = await c.post("/api/repositories", json={"full_name": "acme/three", "trigger_label": ""}, headers=headers)
    assert resp.status_code == 422


async def test_decision_32_api_switches_an_auto_registered_repo_off(client: AsyncClient, session: AsyncSession) -> None:
    await send_webhook(client, "issues", first_trigger(), "d1")
    [repo] = await _repos(session)
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    listed = (await client.get("/api/repositories", headers=headers)).json()
    assert [(r["full_name"], r["enabled"]) for r in listed] == [(NEW_REPO, True)]

    resp = await client.patch(f"/api/repositories/{repo.id}", json={"enabled": False}, headers=headers)
    assert resp.status_code == 200 and resp.json()["enabled"] is False
    assert (
        await client.patch(f"/api/repositories/{repo.id}", json={"enabled": None}, headers=headers)
    ).status_code == 422

    # Switched off: a new label starts nothing and does not re-enable the row.
    await send_webhook(client, "issues", first_trigger(number=8), "d2")
    [repo] = await _repos(session)
    assert repo.enabled is False
    assert await _count(session, Task) == 1


async def test_decision_32_api_pre_registers_a_repo_disabled(client: AsyncClient, session: AsyncSession) -> None:
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    resp = await client.post("/api/repositories", json={"full_name": NEW_REPO, "enabled": False}, headers=headers)
    assert resp.status_code == 201 and resp.json()["enabled"] is False
    await send_webhook(client, "issues", first_trigger(), "d1")
    assert await _count(session, Task) == 0


def test_decision_32_settings_defaults_and_label_validation() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.auto_register_repos is True and s.default_trigger_label == "agent"
    assert Settings(_env_file=None, default_trigger_label="  odin ").default_trigger_label == "odin"  # type: ignore[call-arg]
    for bad in ("", "   ", "x" * 51, "a\nb"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, default_trigger_label=bad)  # type: ignore[call-arg]


def test_decision_32_env_example_documents_the_settings_with_defaults() -> None:
    text_ = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    documented = dict(re.findall(r"^#? ?(ODIN_[A-Z_]+)=(.*)$", text_, re.MULTILINE))
    assert documented["ODIN_AUTO_REGISTER_REPOS"] == "true"
    assert documented["ODIN_DEFAULT_TRIGGER_LABEL"] == "agent"
    assert documented["ODIN_AUTO_REGISTER_OWNERS"] == "[]"


def test_domain_repo_name_and_branch_checks() -> None:
    assert is_plain_full_name("acme/shop") and is_plain_full_name("a-b/c.d_e")
    assert not any(is_plain_full_name(v) for v in ("acme", "acme/shop/x", "acme/..", "acme/.", None, 3, "a/b?c"))
    assert is_valid_branch_name("main") and is_valid_branch_name("release/2.x")
    assert not any(is_valid_branch_name(v) for v in ("", "-x", ".x", "a..b", "a b", None, "x" * 201))


# --- API (F3, F4) ------------------------------------------------------------------------------------


async def test_decision_32_api_post_existing_repo_returns_409(client: AsyncClient, session: AsyncSession) -> None:
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    first = await client.post("/api/repositories", json={"full_name": NEW_REPO}, headers=headers)
    assert first.status_code == 201
    rid = first.json()["id"]
    for name in (NEW_REPO, "ACME/Fresh"):
        resp = await client.post("/api/repositories", json={"full_name": name}, headers=headers)
        assert resp.status_code == 409
        assert resp.json()["detail"] == f"repository already registered (id {rid}); use PATCH /api/repositories/{rid}"
    assert len(await _repos(session)) == 1


async def test_decision_32_api_post_conflict_at_commit_returns_409(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent registration committed between the pre-check and the insert: 409, not 500."""
    from odin.api import tasks as api_tasks

    session.add(Repository(full_name=NEW_REPO))
    await session.commit()
    real = api_tasks._repository_named
    calls = 0

    async def miss_first(s: AsyncSession, name: str) -> Repository | None:
        nonlocal calls
        calls += 1
        return None if calls == 1 else await real(s, name)

    monkeypatch.setattr(api_tasks, "_repository_named", miss_first)
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    resp = await client.post("/api/repositories", json={"full_name": NEW_REPO}, headers=headers)
    assert resp.status_code == 409 and "use PATCH /api/repositories/" in resp.json()["detail"]


@pytest.mark.parametrize(
    "body",
    [
        {"full_name": "noslash"},
        {"full_name": "a/b/c"},
        {"full_name": "acme/.."},
        {"full_name": "acme/x", "default_branch": "-x"},
        {"full_name": "acme/x", "default_branch": "a..b"},
        {"full_name": "acme/x", "default_branch": "has space"},
    ],
)
async def test_decision_32_api_post_validates_name_and_branch(client: AsyncClient, body: dict[str, Any]) -> None:
    headers = {"Authorization": f"Bearer {API_TOKEN}"}
    assert (await client.post("/api/repositories", json=body, headers=headers)).status_code == 422
