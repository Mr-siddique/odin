"""How a step run ended (ADR-0012 outcome table). Failures are classified in ``odin.failures``."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class Outcome(StrEnum):
    SUCCEEDED = "succeeded"
    # A webhook changed the task (version or state) before the step could commit; result dropped.
    SUPERSEDED = "superseded"
    # This worker no longer held the lease (it expired and maybe another worker took the task).
    LEASE_LOST = "lease_lost"
    RETRY = "retry"
    FAILED = "failed"
    BLOCKED = "blocked"
    # App-wide failure: the caller should stop claiming for ``RunResult.pause_seconds``.
    APP_PAUSED = "app_paused"
    # No step is registered for the claimed state; the lease was released untouched.
    SKIPPED = "skipped"
    # Recording the failure itself failed (DB connection lost, a constraint error, ...). Logged with
    # the traceback; attempts NOT incremented; the lease is deliberately KEPT until it expires.
    BOOKKEEPING_FAILED = "bookkeeping_failed"


@dataclass(frozen=True)
class RunResult:
    task_id: int
    outcome: Outcome
    error: str | None = None
    not_before: datetime | None = None
    # Set only for APP_PAUSED: how long the process loop should stop claiming.
    pause_seconds: float | None = None
