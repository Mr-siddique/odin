"""Task spend and budget (product decision 15, ADR-0016). Callers own the transaction."""

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.usage import AgentUsage
from odin.config import Settings
from odin.db.models import Repository, TaskEvent
from odin.domain.budget import task_budget
from odin.domain.pricing import ModelPrice, UnknownModelPrice, cost_usd, price_for, usage_from_api
from odin.sandbox.gateway import PROVISIONAL_BASES, SPEND_UNKNOWN, UNSETTLED

log = structlog.get_logger()

USAGE_EVENT = "agent.usage"
# Payload flag of a provisional ``agent.usage`` event (``unsettled``/``spend_unknown``) whose real
# records arrived later: kept for the audit trail, no longer counted.
REPLACED = "replaced"


def price_usage(usage: AgentUsage, prices: Mapping[str, ModelPrice]) -> AgentUsage | None:
    """``usage`` with ``cost_usd`` filled in (unchanged if already priced); None if the model has
    no configured price."""
    if usage.cost_usd is not None:
        return usage
    try:
        price = price_for(usage.model, prices)
    except UnknownModelPrice:
        return None
    return replace(usage, cost_usd=round(cost_usd(usage.tokens(), price), 8))


def event_cost(payload: Mapping[str, Any], prices: Mapping[str, ModelPrice]) -> float:
    """Dollars of one ``agent.usage`` event. Events written before ADR-0016 have no ``cost_usd`` and
    are priced on read. A model without a configured price is counted at the most expensive
    configured price (overestimating is the safe side of a budget) and logged. A provisional event
    replaced by real records costs nothing."""
    if payload.get(REPLACED) is True:
        return 0.0
    stored = payload.get("cost_usd")
    if isinstance(stored, int | float) and not isinstance(stored, bool) and stored >= 0:
        return float(stored)
    tokens = usage_from_api(payload)
    model = str(payload.get("model", ""))
    try:
        return cost_usd(tokens, price_for(model, prices))
    except UnknownModelPrice:
        log.warning("budget.unknown_model_price", model=model[:100])
        return max((cost_usd(tokens, p) for p in prices.values()), default=0.0)


async def task_spend(session: AsyncSession, task_id: int, prices: Mapping[str, ModelPrice]) -> float:
    """Dollars spent on ``task_id`` so far: the sum of its ``agent.usage`` events (every agent and
    every run of the task, including runs whose other writes rolled back)."""
    return sum((await spend_by_role(session, task_id, prices)).values())


async def spend_by_role(session: AsyncSession, task_id: int, prices: Mapping[str, ModelPrice]) -> dict[str, float]:
    """``task_spend`` per agent role (``agent.usage`` ``role``: ``context_validator``, ``developer``,
    ``qa``, ``reviewer``; ``unknown`` if missing), in first-seen order."""
    rows = await session.execute(
        select(TaskEvent.payload)
        .where(TaskEvent.task_id == task_id, TaskEvent.kind == USAGE_EVENT)
        .order_by(TaskEvent.id)
    )
    spend: dict[str, float] = {}
    for payload in rows.scalars():
        role = (payload or {}).get("role")
        key = role if isinstance(role, str) and role else "unknown"
        spend[key] = spend.get(key, 0.0) + event_cost(payload or {}, prices)
    return spend


def budget_for(settings: Settings, repository: Repository) -> float:
    return task_budget(settings.task_budget_usd, repository.budget_usd)


async def record_usage(
    session: AsyncSession,
    task_id: int,
    usage: AgentUsage,
    prices: Mapping[str, ModelPrice],
    context: Mapping[str, Any],
) -> TaskEvent | None:
    """Write ``usage`` as an ``agent.usage`` event (priced first), **idempotently** for LLM gateway
    records (review M4): a record is identified by ``(task, run_id, seq)``.

    - Already recorded (a real record for that seq, or any record for an ``unsettled`` one):
      skipped, None returned. So collecting a run's records twice never double-counts.
    - A real record replaces an earlier provisional one: the ``unsettled`` stand-in for the same
      seq and the run's ``spend_unknown`` stand-in are flagged ``replaced`` (kept, no longer
      counted, ``event_cost``) before the real one is added.
    - A ``spend_unknown`` stand-in (the run's whole LLM budget) is recorded once per run, and only
      for what the run's recorded events do not already cover (the gateway's spend can't exceed
      the run's budget, so known records + this = at most the budget).

    Usage without ``run_id``/``seq`` (direct calls such as the context validator) is always added.
    ``context`` goes into the payload (who recorded it). Does not commit."""
    usage = price_usage(usage, prices) or usage
    if usage.run_id is None or usage.seq is None:
        return _add_usage(session, task_id, usage, context)
    rows = await session.execute(
        select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.kind == USAGE_EVENT).order_by(TaskEvent.id)
    )
    same_run = [
        e
        for e in rows.scalars()
        if isinstance(e.payload, dict)
        and e.payload.get("run_id") == usage.run_id
        and e.payload.get(REPLACED) is not True
    ]
    if usage.basis == SPEND_UNKNOWN:
        if any(e.payload.get("basis") == SPEND_UNKNOWN for e in same_run):
            return None
        known = sum(event_cost(e.payload, prices) for e in same_run)
        usage = replace(usage, cost_usd=round(max(0.0, (usage.cost_usd or 0.0) - known), 8))
        return _add_usage(session, task_id, usage, context)
    same_seq = [e for e in same_run if e.payload.get("seq") == usage.seq]
    if usage.basis == UNSETTLED:
        return None if same_seq else _add_usage(session, task_id, usage, context)
    if any(e.payload.get("basis") not in PROVISIONAL_BASES for e in same_seq):
        return None
    for e in same_run:
        basis = e.payload.get("basis")
        if (basis == UNSETTLED and e.payload.get("seq") == usage.seq) or basis == SPEND_UNKNOWN:
            e.payload = {**e.payload, REPLACED: True}  # a new dict: the JSON column sees the change
            log.info("budget.usage_replaced", task_id=task_id, run_id=usage.run_id, seq=usage.seq, basis=basis)
    return _add_usage(session, task_id, usage, context)


def _add_usage(session: AsyncSession, task_id: int, usage: AgentUsage, context: Mapping[str, Any]) -> TaskEvent:
    event = TaskEvent(task_id=task_id, kind=USAGE_EVENT, payload={**context, **usage.as_payload()})
    session.add(event)
    return event
