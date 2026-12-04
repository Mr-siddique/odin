"""The step registry: which orchestrator step runs for which task state (ADR-0012).

A step is an async callable ``(session, task, ctx) -> None``. It makes its own ORM changes and
transitions on ``session`` and never commits; the worker commits (and releases the lease) after
it returns. Only states with a registered step are ever claimed.

Step authors: do slow work (LLM, GitHub reads) first and touch the database afterwards. The
runner hands over ``session`` with no transaction open; the step's first statement begins one,
which then stays open until the worker commits. A flushed change to the ``tasks`` row followed by
slow work is worse: on Postgres the UPDATE holds the row lock until commit, which blocks webhooks
and the heartbeat's lease renewal. Before an external write that must not happen for stale
context (a GitHub comment), call ``services.tasks.ensure_not_superseded`` (ADR-0012).
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from odin.agents.protocols import ContextValidator
from odin.config import Settings
from odin.db.models import Repository, Task
from odin.domain.states import TaskState
from odin.github.app_auth import GitHubAppAuth
from odin.github.client import GitHubGateway
from odin.orchestrator.context import run_context_validation
from odin.orchestrator.develop import DeveloperDeps, new_run_id, run_development
from odin.services.checkpoints import Checkpoint
from odin.services.github_access import client_for
from odin.services.tasks import record_event, transition
from odin.worker.leases import Claim

Clock = Callable[[], datetime]
# Resolves the GitHub client for a repository inside a short transaction the worker commits.
GitHubResolver = Callable[[AsyncSession, Repository], Awaitable[GitHubGateway]]


class WorkerConfigError(RuntimeError):
    """The worker is missing something a step needs (a GitHub resolver, an agent).

    Treated as App-wide: the worker logs it at critical level and pauses claiming, instead of
    failing every task one by one.
    """


@dataclass(frozen=True)
class WorkerDeps:
    """What ``run_claimed`` needs besides the database. Built once per worker process."""

    settings: Settings
    github: GitHubResolver | None = None
    context_validator: ContextValidator | None = None
    # The developer step's sandbox, Claude Code installer and branch publisher (ADR-0017). None =
    # READY_TO_START / IMPLEMENTING are not registered (``worker.cli.worker_steps``).
    developer: DeveloperDeps | None = None
    # Seconds between heartbeats; None = settings.worker_lease_seconds / 3. Tests shorten it.
    heartbeat_seconds: float | None = None


@dataclass(frozen=True)
class StepContext:
    claim: Claim
    settings: Settings
    clock: Clock
    github: GitHubGateway | None
    context_validator: ContextValidator | None
    developer: DeveloperDeps | None = None
    # Dollars recorded for the task before this step (``agent.usage`` events, ADR-0016), read by the
    # runner in its short read transaction. None when not computed (then the step queries it).
    task_spend_usd: float | None = None
    # What an earlier attempt of this very step saved before it failed (``services.checkpoints``),
    # read by the runner with the spend. None: start from scratch.
    checkpoint: Checkpoint | None = None

    def now(self) -> datetime:
        return self.clock()


StepFn = Callable[[AsyncSession, Task, StepContext], Awaitable[None]]


@dataclass(frozen=True)
class Step:
    run: StepFn
    # Resolve a GitHub client (short transaction, committed) before running the step.
    needs_github: bool = True


StepRegistry = Mapping[TaskState, Step]


def app_github_resolver(auth: GitHubAppAuth, http: httpx.AsyncClient) -> GitHubResolver:
    """The production resolver: ``client_for`` with one shared HTTP client per worker process."""

    async def resolve(session: AsyncSession, repo: Repository) -> GitHubGateway:
        return await client_for(session, repo, auth, http=http)

    return resolve


async def validate_context_step(session: AsyncSession, task: Task, ctx: StepContext) -> None:
    """VALIDATING_CONTEXT: evaluate the full issue context (spec §4)."""
    if ctx.github is None:
        raise WorkerConfigError("context validation needs a GitHub client")
    if ctx.context_validator is None:
        raise WorkerConfigError("no ContextValidator is configured")
    await run_context_validation(
        session, task, ctx.github, ctx.context_validator, ctx.settings, now=ctx.now(), spent_usd=ctx.task_spend_usd
    )


async def start_implementation_step(session: AsyncSession, task: Task, ctx: StepContext) -> None:
    """READY_TO_START: hand the task to the developer (a quick step, so the task shows
    IMPLEMENTING while Claude Code works; the long run is the IMPLEMENTING step)."""
    record_event(session, task, "developer.queued", {"requirements_version": task.requirements_version})
    await transition(session, task, TaskState.IMPLEMENTING, "developer starting")


async def implement_step(session: AsyncSession, task: Task, ctx: StepContext) -> None:
    """IMPLEMENTING: Claude Code in the sandbox, then Odin publishes the branch (ADR-0017)."""
    if ctx.github is None:
        raise WorkerConfigError("the developer step needs a GitHub client")
    if ctx.developer is None:
        raise WorkerConfigError("the developer step needs a sandbox (no developer dependencies configured)")
    spent = ctx.task_spend_usd
    if spent is None:
        raise WorkerConfigError("the developer step needs the task's spend from the runner")
    await run_development(
        session,
        task,
        ctx.github,
        ctx.developer,
        ctx.settings,
        spent_usd=spent,
        run_id=new_run_id(ctx.claim.version),
        checkpoint=ctx.checkpoint,
    )


def default_steps() -> dict[TaskState, Step]:
    """Context validation (chunk 5) and the developer (chunk 6b)."""
    return {
        TaskState.VALIDATING_CONTEXT: Step(validate_context_step, needs_github=True),
        TaskState.READY_TO_START: Step(start_implementation_step, needs_github=False),
        TaskState.IMPLEMENTING: Step(implement_step, needs_github=True),
    }
