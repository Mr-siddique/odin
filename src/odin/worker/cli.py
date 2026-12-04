"""``odin-worker``: the worker process entry point (ADR-0012, chunk 3c).

Builds, once per process: settings, logging, the engine and sessionmaker, ONE shared
``httpx.AsyncClient``, ``GitHubAppAuth`` and the ``WorkerDeps``; then runs the ``Worker`` loop until
SIGTERM / SIGINT. A second signal cancels in-flight steps at once (leases are still released).
If a step ignores cancellation, the worker abandons it and ``main`` ends the process with
``os._exit`` instead of letting ``asyncio`` wait for it forever (its lease then expires).

Startup fails fast (exit code 2, no secrets logged) when the GitHub App is not configured, the
Claude client cannot be built safely (e.g. ``ANTHROPIC_CUSTOM_HEADERS`` is set, ADR-0013), or the
worker's clock is too far from the database's (leases use the worker's clock).
"""

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from odin.agents.claude_context import AnthropicConfigError, ClaudeContextValidator
from odin.agents.protocols import ContextValidator
from odin.config import Settings, get_settings
from odin.db.session import make_engine, make_sessionmaker
from odin.domain.states import TaskState
from odin.github.app_auth import GitHubAppAuth, GitHubAppAuthError
from odin.logging import configure_logging
from odin.orchestrator.develop import DeveloperDeps
from odin.sandbox.claude_code import ClaudeCodeConfig, ClaudeCodeInstaller
from odin.sandbox.clone import MIN_HOST_GIT
from odin.sandbox.docker import DockerSandbox, SandboxConfig
from odin.sandbox.errors import SandboxError
from odin.sandbox.push import HostBranchPublisher
from odin.worker.loop import Worker, make_worker_id
from odin.worker.runner import gateway_usage_recorder
from odin.worker.steps import Step, WorkerDeps, app_github_resolver, default_steps

log = structlog.get_logger()

EXIT_CONFIG = 2
# Above this, warn: clocks should be NTP-synced to well under a second.
CLOCK_SKEW_WARN_SECONDS = 5.0


def worker_steps(deps: WorkerDeps) -> dict[TaskState, Step]:
    """The default steps whose dependencies exist. A step that would only ever raise
    ``WorkerConfigError`` (App-wide → pause) must not be registered: it would stall every task,
    reminders included. Its tasks simply wait until a worker that has the dependency runs."""
    steps = default_steps()
    if deps.context_validator is None and steps.pop(TaskState.VALIDATING_CONTEXT, None) is not None:
        log.warning("worker.step_disabled", state=TaskState.VALIDATING_CONTEXT.value, reason="no ContextValidator")
    if deps.developer is None:
        for state in (TaskState.READY_TO_START, TaskState.IMPLEMENTING):
            if steps.pop(state, None) is not None:
                log.warning(
                    "worker.step_disabled", state=state.value, reason="no developer (needs ODIN_ANTHROPIC_API_KEY)"
                )
    if deps.github is None:
        for state in [s for s, step in steps.items() if step.needs_github]:
            del steps[state]
            log.warning("worker.step_disabled", state=state.value, reason="no GitHub resolver")
    return steps


def max_clock_skew_seconds(settings: Settings) -> float:
    """A lease is renewed every third of its length, so it always has >= 2/3 left by its holder's
    clock. Two workers each within lease/6 of the database are within lease/3 of each other, which
    leaves a lease/3 margin for slow heartbeats before one could steal the other's live lease."""
    return settings.worker_lease_seconds / 6


async def clock_skew_seconds(engine: AsyncEngine, now: datetime | None = None) -> float:
    """Worker clock minus database clock, in seconds (positive = the worker is ahead).

    Without ``now`` (tests inject it), the worker clock is the midpoint of readings taken just
    before and after the query, once connected, so connection setup never looks like skew."""
    async with engine.connect() as conn:
        before = datetime.now(UTC)
        raw: object = (await conn.execute(text("SELECT CURRENT_TIMESTAMP"))).scalar_one()
        after = datetime.now(UTC)
    if now is None:
        now = before + (after - before) / 2
    if isinstance(raw, str):  # SQLite: 'YYYY-MM-DD HH:MM:SS' in UTC
        raw = datetime.fromisoformat(raw)
    if not isinstance(raw, datetime):
        raise TypeError(f"unexpected CURRENT_TIMESTAMP type {type(raw).__name__}")
    db_now = raw
    if db_now.tzinfo is None:
        db_now = db_now.replace(tzinfo=UTC)
    return (now - db_now).total_seconds()


async def check_clock(engine: AsyncEngine, settings: Settings, now: datetime | None = None) -> bool:
    """False (refuse to start) if the worker's clock is more than ``max_clock_skew_seconds`` off."""
    try:
        skew = await clock_skew_seconds(engine, now)
    except Exception:
        log.warning("worker.clock_check_failed", exc_info=True)
        return True  # the loop backs off on DB errors; don't refuse to start over a blip
    limit = max_clock_skew_seconds(settings)
    if abs(skew) > limit:
        log.critical("worker.clock_skew", skew_seconds=round(skew, 3), limit_seconds=limit)
        return False
    if abs(skew) > CLOCK_SKEW_WARN_SECONDS:
        log.warning("worker.clock_skew", skew_seconds=round(skew, 3), limit_seconds=limit)
    return True


async def warn_if_host_git_outdated(sandbox: DockerSandbox) -> tuple[int, int, int] | None:
    """Log a warning when the host git (which clones untrusted repositories) is older than
    ``MIN_HOST_GIT`` (ADR-0014). Returns the version found."""
    version = await sandbox.git.version()
    if version is None or version < MIN_HOST_GIT:
        log.warning(
            "worker.host_git_outdated",
            found=".".join(map(str, version)) if version else None,
            required=".".join(map(str, MIN_HOST_GIT)),
        )
    return version


async def sweep_sandboxes(
    settings: Settings,
    worker_id: str,
    sandbox: DockerSandbox | None = None,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
) -> int | None:
    """Remove leftover Odin sandbox containers older than ``sandbox_max_age_seconds`` (ADR-0014).
    A leftover LLM gateway's usage is recorded as ``agent.usage`` events (through
    ``sessionmaker``) before it is removed (ADR-0016).

    Never stops the worker from starting: without Docker, reminders and context validation must
    still run. Returns the number removed, or None if the sweep could not run."""
    if not settings.sandbox_sweep_on_start:
        return None
    sink = gateway_usage_recorder(sessionmaker, settings.price_table(), worker_id) if sessionmaker is not None else None
    if sandbox is None:
        sandbox = DockerSandbox(SandboxConfig.from_settings(settings), worker_id=worker_id, gateway_usage_sink=sink)
    elif sink is not None:
        sandbox.gateway_usage_sink = sink
    await warn_if_host_git_outdated(sandbox)
    try:
        return await sandbox.sweep()
    except SandboxError as exc:
        log.info("worker.sandbox_sweep_skipped", error=str(exc))
        return None


def developer_deps(
    settings: Settings, worker_id: str, sessionmaker: async_sessionmaker[AsyncSession]
) -> DeveloperDeps | None:
    """The developer step's dependencies (ADR-0017), or None without an Anthropic key (the LLM
    gateway needs it; the step is then not registered). Docker is not probed here: a missing
    daemon fails the step as a transient infrastructure error, like the sandbox sweep.

    The Claude Code installer gets no shared HTTP client: it opens its own for a download, with
    ``ODIN_CLAUDE_CODE_DOWNLOAD_TIMEOUT_SECONDS`` (the worker's GitHub client has a short timeout,
    QA-6b F4)."""
    if not settings.anthropic_api_key.get_secret_value():
        return None
    config = SandboxConfig.from_settings(settings)
    sandbox = DockerSandbox(
        config,
        worker_id=worker_id,
        anthropic_api_key=settings.anthropic_api_key,
        gateway_usage_sink=gateway_usage_recorder(sessionmaker, settings.price_table(), worker_id),
    )
    return DeveloperDeps(
        sandbox=sandbox,
        installer=ClaudeCodeInstaller(ClaudeCodeConfig.from_settings(settings)),
        publisher=HostBranchPublisher(sandbox.git, tmp_dir=config.tmp_dir),
        tmp_dir=config.tmp_dir,
    )


async def serve(
    settings: Settings,
    *,
    context_validator: ContextValidator | None = None,
    install_signal_handlers: bool = True,
    on_worker: Callable[[Worker], None] | None = None,
) -> int:
    """Run the worker until shut down. Returns the process exit code.

    Without an injected ``context_validator``, a ``ClaudeContextValidator`` is built when
    ``ODIN_ANTHROPIC_API_KEY`` is set (ADR-0013); it owns its own HTTP client (the SDK uses
    ``httpx2``, not ``httpx``) and is closed on the way out. Without a key, VALIDATING_CONTEXT is not
    registered (``worker_steps`` warns).

    ``on_worker`` is called with the Worker before it starts (tests use it to stop it)."""
    owned_validator: ClaudeContextValidator | None = None
    if context_validator is None and settings.anthropic_api_key.get_secret_value():
        try:
            owned_validator = ClaudeContextValidator.from_settings(settings)
        except AnthropicConfigError as exc:
            # Messages name the setting or variable, never its value (G6).
            log.critical("worker.anthropic_not_configured", error=str(exc))
            return EXIT_CONFIG
        context_validator = owned_validator
        log.info("worker.context_validator", model=settings.context_model, effort=settings.context_effort)
    try:
        return await _serve(settings, context_validator, install_signal_handlers, on_worker)
    finally:
        if owned_validator is not None:
            await owned_validator.aclose()


async def _serve(
    settings: Settings,
    context_validator: ContextValidator | None,
    install_signal_handlers: bool,
    on_worker: Callable[[Worker], None] | None,
) -> int:
    http = httpx.AsyncClient(timeout=30.0)
    try:
        try:
            auth = GitHubAppAuth.from_settings(settings, http=http)
        except GitHubAppAuthError as exc:
            # Messages name the setting or path, never key material (G6).
            log.critical("worker.github_app_not_configured", error=str(exc))
            return EXIT_CONFIG
        engine = make_engine(settings.database_url)
        try:
            if not await check_clock(engine, settings):
                return EXIT_CONFIG
            sessionmaker = make_sessionmaker(engine)
            worker_id = make_worker_id()
            deps = WorkerDeps(
                settings=settings,
                github=app_github_resolver(auth, http),
                context_validator=context_validator,
                developer=developer_deps(settings, worker_id, sessionmaker),
            )
            worker = Worker(sessionmaker, deps, worker_steps(deps), worker_id=worker_id)
            await sweep_sandboxes(settings, worker.worker_id, sessionmaker=sessionmaker)
            if install_signal_handlers:
                _install_signal_handlers(worker)
            if on_worker is not None:
                on_worker(worker)
            try:
                await worker.run()
            finally:
                if install_signal_handlers:
                    _remove_signal_handlers()
        finally:
            await engine.dispose()
    finally:
        await http.aclose()
    return 0


_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def _install_signal_handlers(worker: Worker) -> None:
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()

    def on_signal(signame: str) -> None:
        if not worker.stopping:
            log.info("worker.signal", signal=signame, action="graceful shutdown")
            worker.request_shutdown()
        elif main_task is not None:
            log.warning("worker.signal", signal=signame, action="cancel in-flight steps now")
            main_task.cancel()

    for sig in _SIGNALS:
        loop.add_signal_handler(sig, on_signal, sig.name)


def _remove_signal_handlers() -> None:
    loop = asyncio.get_running_loop()
    for sig in _SIGNALS:
        loop.remove_signal_handler(sig)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    workers: list[Worker] = []
    # asyncio.Runner rather than asyncio.run: on close it cancels every remaining task and waits
    # for them without a bound, so with an abandoned step we must exit before it closes.
    with asyncio.Runner() as runner:
        try:
            code = runner.run(serve(settings, on_worker=workers.append))
        except (KeyboardInterrupt, asyncio.CancelledError):
            code = 130
        if any(w.abandoned for w in workers):
            # Nonzero even after a graceful stop, so a supervisor can tell a stuck step happened.
            code = code or 1
            log.error("worker.exit_abandoned", abandoned=sum(w.abandoned for w in workers), code=code)
            _hard_exit(code)
    raise SystemExit(code)


def _hard_exit(code: int) -> None:
    """Flush logs and end the process now, without waiting for abandoned tasks."""
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        stream.flush()
    os._exit(code)
