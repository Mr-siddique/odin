"""Task budget (product decision 15, ADR-0016): settings, spend accounting, the context validator's
budget check, ``cost_usd`` on usage events, the repository override and the API."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from odin.agents.usage import AgentUsage
from odin.config import DEFAULT_MODEL_PRICES, Settings
from odin.db.models import Base, Clarification, Repository, Task, TaskEvent
from odin.domain.budget import (
    DEFAULT_BUDGET_COMMENT,
    budget_exhausted,
    check_budget_comment_template,
    remaining_budget,
    render_budget_comment,
    task_budget,
)
from odin.domain.pricing import ModelPrice, cost_usd, usage_from_api
from odin.domain.states import TaskState
from odin.orchestrator.comments import CLARIFICATION_MARKER
from odin.orchestrator.context import run_context_validation
from odin.services.budget import event_cost, price_usage, task_spend
from odin.worker import Outcome, WorkerDeps, claim_next, default_steps, run_claimed
from tests.conftest import API_TOKEN, FakeGitHub, strip_post_marker
from tests.test_claude_context import T0, FakeAnthropic, _resolver, make_validator, message, ok
from tests.test_intake_and_context import SUFFICIENT, ScriptedValidator

PRICES = {m: ModelPrice.from_mapping(p) for m, p in DEFAULT_MODEL_PRICES.items()}
OPUS_USAGE = {
    "input_tokens": 1200,
    "output_tokens": 345,
    "cache_creation_input_tokens": 0,
    "cache_read_input_tokens": 900,
}
# 1200*4 + 345*20 + 900*0.2 = 11880 -> $0.01188
OPUS_COST = 0.01188


def _settings(**kw: Any) -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        database_url="sqlite+aiosqlite://",
        github_bot_login="odin-bot",
        anthropic_api_key=SecretStr("sk-ant-test-" + "x" * 30),
        anthropic_max_retries=0,
        **({"task_budget_usd": 1.0, "context_model": "claude-opus-5-5"} | kw),
    )


# -- settings -------------------------------------------------------------------------------------


def test_budget_and_developer_defaults() -> None:
    """Decision 27: $5 per task; every step's model defaults to the cheapest, Claude Haiku 5.5."""
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.task_budget_usd == 5.0
    assert s.default_model == "claude-haiku-5-5"
    assert s.context_model == s.developer_model == s.qa_model == s.reviewer_model == "claude-haiku-5-5"
    assert s.developer_models() == ("claude-haiku-5-5",)
    assert set(s.price_table()) == {"claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"}
    assert s.budget_comment_template() == DEFAULT_BUDGET_COMMENT


@pytest.mark.parametrize(
    "kw",
    [
        {"task_budget_usd": -1},
        {"developer_model": "claude-unpriced-1"},  # every model Odin may call must be priced
        {"context_model": "claude-unpriced-1"},
        {"developer_allowed_models": ("claude-opus-5-5",)},  # developer model not among them
        {"developer_allowed_models": ("claude-sonnet-5-5", "claude-nope")},
        {"developer_model": "Claude Sonnet"},
        {"model_prices": {"claude-sonnet-5-5": {"input": 1}}},
        {"model_prices": {"BAD ID": DEFAULT_MODEL_PRICES["claude-sonnet-5-5"]}},
        {"gateway_allowed_betas": ("Bad Beta",)},
        {"gateway_allowed_betas": ("*",)},
        {"gateway_refused_tool_types": ("web search",)},
        {"budget_exhausted_comment": "spent {spent} {secret}"},
        {"budget_exhausted_comment": "spent {spent!r}"},
        {"budget_exhausted_comment": "spent {spent:>99999}"},
        {"budget_exhausted_comment": "spent {spent.__class__}"},
        {"budget_exhausted_comment": "x" * 2001},
        {"gateway_port": 80},
        {"gateway_memory": "10m"},
        {"gateway_max_concurrent_requests": 0},
        {"anthropic_base_url": "http://api.anthropic.com"},  # the key travels there: https only
    ],
)
def test_invalid_budget_settings_fail_at_startup(kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **kw)  # type: ignore[call-arg]


def test_prices_and_models_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    prices = {**DEFAULT_MODEL_PRICES, "claude-haiku-5-5": {**DEFAULT_MODEL_PRICES["claude-sonnet-5-5"], "input": 1}}
    monkeypatch.setenv("ODIN_MODEL_PRICES", json.dumps(prices))
    monkeypatch.setenv("ODIN_DEVELOPER_ALLOWED_MODELS", '["claude-sonnet-5-5","claude-haiku-5-5"]')
    monkeypatch.setenv("ODIN_TASK_BUDGET_USD", "2.5")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.developer_models() == ("claude-sonnet-5-5", "claude-haiku-5-5")
    assert s.price_table()["claude-haiku-5-5"].input == 1 and s.task_budget_usd == 2.5


# -- pure budget rules ----------------------------------------------------------------------------


def test_budget_rules() -> None:
    assert task_budget(1.0, None) == 1.0 and task_budget(1.0, 5.0) == 5.0 and task_budget(1.0, 0.0) == 0.0
    assert budget_exhausted(1.0, 1.0) and not budget_exhausted(1.0, 0.999)
    assert budget_exhausted(0.0, 0.0)
    assert remaining_budget(1.0, 0.25) == 0.75 and remaining_budget(1.0, 3.0) == 0.0


def test_budget_comment_rendering() -> None:
    text = render_budget_comment(DEFAULT_BUDGET_COMMENT, spent_usd=1.004, budget_usd=1, label="`agent`")
    assert "$1.00 is used up" in text and "spent so far: $1.00" in text and "`agent`" in text
    assert check_budget_comment_template("{{literal}} {spent}/{budget} {label}") is not None
    assert render_budget_comment("{{x}} {spent}", spent_usd=0.5, budget_usd=1, label="l") == "{x} 0.50"


# -- spend accounting -----------------------------------------------------------------------------


def test_event_cost_stored_priced_on_read_and_unknown() -> None:
    assert event_cost({"cost_usd": 0.25, "model": "x"}, PRICES) == 0.25
    # Written before ADR-0016: no cost_usd, priced from the tokens.
    assert event_cost({"model": "claude-opus-5-5", **OPUS_USAGE}, PRICES) == pytest.approx(OPUS_COST)
    # Unknown model: the most expensive configured price (overestimate, never free).
    assert event_cost({"model": "claude-retired-1", **OPUS_USAGE}, PRICES) == pytest.approx(OPUS_COST)
    assert event_cost({"model": "claude-opus-5-5", "cost_usd": "1"}, PRICES) == 0  # bad stored value: re-priced


def test_price_usage() -> None:
    u = AgentUsage(role="r", model="claude-opus-5-5", **OPUS_USAGE)
    priced = price_usage(u, PRICES)
    assert priced is not None and priced.cost_usd == pytest.approx(OPUS_COST)
    assert price_usage(priced, {}) is priced  # already priced: unchanged
    assert price_usage(AgentUsage(role="r", model="nope", input_tokens=1, output_tokens=1), PRICES) is None


@pytest.fixture
async def sm(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'budget.db'}", poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _seed(
    sm: async_sessionmaker[AsyncSession], events: list[dict[str, Any]], *, repo_budget: float | None = None
) -> int:
    async with sm() as s:
        repo = Repository(full_name="acme/shop", trigger_label="agent", installation_id=7, budget_usd=repo_budget)
        s.add(repo)
        await s.flush()
        task = Task(repository_id=repo.id, issue_number=7, issue_title="t", state=TaskState.VALIDATING_CONTEXT)
        s.add(task)
        await s.flush()
        for payload in events:
            s.add(TaskEvent(task_id=task.id, kind="agent.usage", payload=payload))
        s.add(TaskEvent(task_id=task.id, kind="context.verdict", payload={"cost_usd": 99}))  # not usage
        await s.commit()
        return task.id


async def test_task_spend_sums_usage_events_only(sm: async_sessionmaker[AsyncSession]) -> None:
    task_id = await _seed(sm, [{"cost_usd": 0.4, "model": "m"}, {"model": "claude-opus-5-5", **OPUS_USAGE}])
    async with sm() as s:
        assert await task_spend(s, task_id, PRICES) == pytest.approx(0.4 + OPUS_COST)
        assert await task_spend(s, task_id + 1, PRICES) == 0


async def _claim(sm: async_sessionmaker[AsyncSession]) -> Any:
    async with sm() as s:
        claim = await claim_next(s, worker_id="w1", states=set(TaskState), now=T0, lease_seconds=300)
    assert claim is not None
    return claim


async def _events(sm: async_sessionmaker[AsyncSession], kind: str) -> list[TaskEvent]:
    async with sm() as s:
        return list((await s.execute(select(TaskEvent).where(TaskEvent.kind == kind))).scalars())


async def test_new_usage_events_carry_cost_usd(sm: async_sessionmaker[AsyncSession]) -> None:
    settings = _settings()
    await _seed(sm, [])
    claim = await _claim(sm)
    v = make_validator(settings, FakeAnthropic(ok(message(usage=OPUS_USAGE))))
    deps = WorkerDeps(settings=settings, github=_resolver(FakeGitHub()), context_validator=v)
    assert (await run_claimed(sm, claim, default_steps(), deps, T0)).outcome is Outcome.SUCCEEDED
    [event] = await _events(sm, "agent.usage")
    assert event.payload["cost_usd"] == pytest.approx(OPUS_COST)
    assert event.payload["cache_creation_1h_input_tokens"] == 0
    assert cost_usd(usage_from_api(event.payload), PRICES["claude-opus-5-5"]) == pytest.approx(OPUS_COST)


async def test_exhausted_budget_blocks_without_calling_claude(sm: async_sessionmaker[AsyncSession]) -> None:
    """Spend so far (one priced event and one old event priced on read) reaches the $1 default."""
    settings = _settings()
    old_event = {"model": "claude-opus-5-5", **OPUS_USAGE}
    task_id = await _seed(sm, [{"cost_usd": 1.0 - OPUS_COST, "model": "claude-opus-5-5"}, old_event])
    claim = await _claim(sm)
    fake = FakeAnthropic(ok(message()))
    gh = FakeGitHub()
    deps = WorkerDeps(settings=settings, github=_resolver(gh), context_validator=make_validator(settings, fake))
    assert (await run_claimed(sm, claim, default_steps(), deps, T0)).outcome is Outcome.SUCCEEDED
    assert fake.requests == []  # no paid call
    (posted,) = gh.posted
    assert posted.startswith(CLARIFICATION_MARKER) and "budget of $1.00 is used up" in posted and "`agent`" in posted
    async with sm() as s:
        task = await s.get(Task, task_id)
        clar = list((await s.execute(select(Clarification))).scalars())
    assert task is not None and task.state is TaskState.BLOCKED
    assert [c.kind for c in clar] == ["budget_exhausted"]
    [ev] = await _events(sm, "budget.exhausted")
    assert ev.payload["budget_usd"] == 1.0 and ev.payload["spent_usd"] == pytest.approx(1.0)


async def test_repository_budget_overrides_the_default(sm: async_sessionmaker[AsyncSession]) -> None:
    settings = _settings()
    await _seed(sm, [{"cost_usd": 2.0, "model": "claude-opus-5-5"}], repo_budget=5.0)
    claim = await _claim(sm)
    fake = FakeAnthropic(ok(message()))
    deps = WorkerDeps(
        settings=settings, github=_resolver(FakeGitHub()), context_validator=make_validator(settings, fake)
    )
    assert (await run_claimed(sm, claim, default_steps(), deps, T0)).outcome is Outcome.SUCCEEDED
    assert len(fake.requests) == 1


async def test_zero_repository_budget_blocks(sm: async_sessionmaker[AsyncSession]) -> None:
    settings = _settings(budget_exhausted_comment="No budget left: {spent} of {budget}, label {label}.")
    task_id = await _seed(sm, [], repo_budget=0.0)
    claim = await _claim(sm)
    fake = FakeAnthropic(ok(message()))
    gh = FakeGitHub()
    deps = WorkerDeps(settings=settings, github=_resolver(gh), context_validator=make_validator(settings, fake))
    await run_claimed(sm, claim, default_steps(), deps, T0)
    assert fake.requests == []
    assert [strip_post_marker(p) for p in gh.posted] == [
        f"{CLARIFICATION_MARKER}\nNo budget left: 0.00 of 0.00, label `agent`."
    ]
    async with sm() as s:
        assert (await s.get(Task, task_id)).state is TaskState.BLOCKED  # type: ignore[union-attr]


async def test_direct_call_queries_spend_itself(session: AsyncSession, repo: Repository, settings: Settings) -> None:
    repo.budget_usd = 0.5
    task = Task(repository_id=repo.id, issue_number=3, issue_title="t", state=TaskState.VALIDATING_CONTEXT)
    session.add(task)
    await session.flush()
    session.add(TaskEvent(task_id=task.id, kind="agent.usage", payload={"cost_usd": 0.6, "model": "m"}))
    await session.commit()
    v = ScriptedValidator(SUFFICIENT)
    await run_context_validation(session, task, FakeGitHub(), v, settings)
    assert v.seen == [] and task.state is TaskState.BLOCKED
    # An explicit spend (the worker's) is trusted as given.
    task2 = Task(repository_id=repo.id, issue_number=4, issue_title="t", state=TaskState.VALIDATING_CONTEXT)
    session.add(task2)
    await session.commit()
    await run_context_validation(session, task2, FakeGitHub(), v, settings, spent_usd=0.1)
    assert len(v.seen) == 1 and task2.state is TaskState.READY_TO_START


# -- API --------------------------------------------------------------------------------------------


async def test_repository_api_accepts_budget(client: AsyncClient) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    r = await client.post("/api/repositories", json={"full_name": "acme/a", "budget_usd": 2.5}, headers=auth)
    assert r.status_code == 201 and r.json()["budget_usd"] == 2.5
    r = await client.post("/api/repositories", json={"full_name": "acme/b"}, headers=auth)
    assert r.status_code == 201 and r.json()["budget_usd"] is None
    r = await client.post("/api/repositories", json={"full_name": "acme/c", "budget_usd": -1}, headers=auth)
    assert r.status_code == 422
