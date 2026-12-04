"""The worker: DB-as-queue with leases, classified failures and cooperative interruption (ADR-0012).

Chunk 3b is the core (claim, lease, run one step, outcomes). Chunk 3c adds the process loop
(``loop.Worker``), the reminder job (``reminders``) and the ``odin-worker`` CLI (``cli``).
"""

from odin.failures import Failure, classify_failure, describe_error
from odin.worker.leases import Claim, claim_next, release_lease, renew_lease
from odin.worker.loop import Worker, make_worker_id
from odin.worker.outcomes import Outcome, RunResult
from odin.worker.reminders import ReminderTickResult, run_reminders
from odin.worker.runner import run_claimed
from odin.worker.steps import (
    Clock,
    GitHubResolver,
    Step,
    StepContext,
    StepRegistry,
    WorkerConfigError,
    WorkerDeps,
    app_github_resolver,
    default_steps,
    validate_context_step,
)

__all__ = [
    "Claim",
    "Clock",
    "Failure",
    "GitHubResolver",
    "Outcome",
    "ReminderTickResult",
    "RunResult",
    "Step",
    "StepContext",
    "StepRegistry",
    "Worker",
    "WorkerConfigError",
    "WorkerDeps",
    "app_github_resolver",
    "claim_next",
    "classify_failure",
    "default_steps",
    "describe_error",
    "make_worker_id",
    "release_lease",
    "renew_lease",
    "run_claimed",
    "run_reminders",
    "validate_context_step",
]
