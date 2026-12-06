"""Token usage reporting for agent calls (ADR-0013, memory.md: cost tracking).

Agent Protocols return only their domain result (``ContextVerdict``, ...), so usage travels on a
side channel: the worker installs a *sink* for the duration of one step (a ``ContextVar``, so
concurrent steps never mix), and an agent calls ``await report_usage(...)`` after every billed
model call. The worker's sink writes a ``TaskEvent(kind="agent.usage")`` in its own short
transaction, so tokens are recorded even if the step later fails, is superseded or is cancelled
after the write: they were billed either way. (A cancellation landing during the write itself can
still lose that one row; usage recording is best-effort, never a reason to fail a step.)

Fakes need do nothing. Without a sink (tests calling an orchestrator step directly), usage is
only logged.
"""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any

import structlog

from odin.domain.pricing import TokenUsage

log = structlog.get_logger()


@dataclass(frozen=True)
class AgentUsage:
    role: str  # "context_validator", later "developer", "qa", "reviewer"
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # The 1-hour-TTL part of ``cache_creation_input_tokens`` (priced higher), when known.
    cache_creation_1h_input_tokens: int = 0
    stop_reason: str | None = None
    request_id: str | None = None
    # Dollars (ADR-0016). None = not priced yet: the worker's sink prices it from ODIN_MODEL_PRICES
    # before writing the event, so every new ``agent.usage`` event carries ``cost_usd``.
    cost_usd: float | None = None
    # The cost is a conservative estimate, not the API's usage (ADR-0016): a stream cut before its
    # usage arrived (``conservative``), a stream that ended in an error event (``stream_error``), a
    # gateway that died mid-request (``unsettled``), unreadable records (``spend_unknown``: the
    # run's whole budget).
    estimated: bool = False
    estimate_basis: str | None = None
    # LLM gateway records (ADR-0016): the run and the gateway's sequence number identify a record,
    # so reporting it twice is harmless (``services.budget.record_usage`` skips what it has);
    # ``basis`` is how its cost was established (``odin.sandbox.gateway`` constants). None for
    # direct calls (the context validator).
    run_id: str | None = None
    seq: int | None = None
    basis: str | None = None

    def as_payload(self) -> dict[str, Any]:
        return asdict(self)

    def tokens(self) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens,
            cache_creation_1h_input_tokens=self.cache_creation_1h_input_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens,
        )


UsageSink = Callable[[AgentUsage], Awaitable[None]]

_sink: ContextVar[UsageSink | None] = ContextVar("odin_usage_sink", default=None)


@contextmanager
def usage_sink(sink: UsageSink) -> Iterator[None]:
    """Route ``report_usage`` calls made in this context (and tasks it spawns) to ``sink``."""
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


async def report_usage(usage: AgentUsage) -> None:
    """Log the usage and hand it to the current sink. Never raises: losing a usage record must not
    fail (and re-bill) the step."""
    log.info("agent.usage", **usage.as_payload())
    sink = _sink.get()
    if sink is None:
        return
    try:
        await sink(usage)
    except Exception:
        log.warning("agent.usage_not_recorded", role=usage.role, model=usage.model, exc_info=True)
