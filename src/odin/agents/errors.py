"""Provider-neutral agent errors (ADR-0013).

Concrete agents translate their SDK's exceptions into ``AgentError`` with a ``kind`` the worker
understands, so ``worker.outcomes.classify_failure`` never imports a provider SDK (ADR-0004):

- ``transient``: retry with backoff, bounded by ``worker_max_attempts`` (then FAILED);
- ``permanent``: this task cannot proceed as it is; move it to BLOCKED with the reason;
- ``app``: the whole provider account/configuration is broken (bad key, no credit, unknown
  model); pause the worker instead of failing every task one by one.

Messages must never contain credentials. They end up in ``Task.last_error`` and task events.
"""

from typing import Literal

AgentFailureKind = Literal["transient", "permanent", "app"]


class AgentError(Exception):
    """An agent call failed. ``retry_after`` (seconds) is a hint for transient failures only."""

    def __init__(self, message: str, *, kind: AgentFailureKind, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.kind: AgentFailureKind = kind
        self.retry_after = retry_after if kind == "transient" else None


class AgentOutputError(AgentError):
    """The model answered, but the answer is unusable: truncated, refused, schema-invalid, or
    internally inconsistent. Never turned into a partial verdict."""

    def __init__(self, message: str, *, kind: AgentFailureKind = "transient") -> None:
        super().__init__(message, kind=kind)
