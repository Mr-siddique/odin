"""The worker: DB-as-queue with leases, classified failures and cooperative interruption (ADR-0012).

Chunk 3b is the core (claim, lease, run one step, outcomes). The polling loop, concurrency,
signal handling and the CLI come in chunk 3c.
"""

from odin.worker.leases import Claim, claim_next, release_lease, renew_lease
from odin.worker.outcomes import Failure, Outcome, RunResult, classify_failure, describe_error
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
    "RunResult",
    "Step",
    "StepContext",
    "StepRegistry",
    "WorkerConfigError",
    "WorkerDeps",
    "app_github_resolver",
    "claim_next",
    "classify_failure",
    "default_steps",
    "describe_error",
    "release_lease",
    "renew_lease",
    "run_claimed",
    "validate_context_step",
]
