"""The sandbox interface used by later chunks (developer agent, QA) and by test fakes (ADR-0014)."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from odin.sandbox.clone import CloneSource
from odin.sandbox.environment import RepoEnvironment
from odin.sandbox.gateway import GatewayLedger, GatewayUsage


@dataclass(frozen=True)
class WorkspaceSpec:
    task_id: int
    # Distinguishes runs of the same task (e.g. ``f"v{claim.version}"``). Lowercase letters,
    # digits, ``.``, ``_`` and ``-``; it is part of the container name.
    run_id: str
    issue_number: int
    default_branch: str
    source: CloneSource
    # Start the run's LLM gateway with this budget in US dollars (ADR-0016): the task's budget
    # minus what it already spent. None = no gateway (no LLM access from the sandbox).
    llm_budget_usd: float | None = None


@dataclass(frozen=True)
class ExecResult:
    command: str
    # None when the command timed out and was killed.
    exit_code: int | None
    # The tail of each stream; when truncated it starts with an ``[odin: … truncated]`` line.
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    duration_seconds: float
    timed_out: bool

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class Workspace(Protocol):
    """One isolated checkout of a task's branch. Commands run inside it, never on the host."""

    @property
    def name(self) -> str: ...
    @property
    def branch(self) -> str: ...
    @property
    def resumed(self) -> bool:
        """True if the branch already existed on the remote (ADR-0006 resume)."""
        ...

    @property
    def base_sha(self) -> str: ...
    @property
    def head_sha(self) -> str:
        """HEAD when the workspace was created."""
        ...

    @property
    def environment(self) -> RepoEnvironment:
        """The repository's own image and ``checks.toml``, from its default branch (decision 31)."""
        ...

    async def exec(self, command: str, *, timeout: float | None = None) -> ExecResult:
        """Run ``command`` with ``sh -c`` in the workspace directory. A non-zero exit or a
        timeout is a result, not an exception; ``SandboxInfraError`` means the sandbox itself
        failed (container gone, Docker unreachable)."""
        ...

    async def read_file(self, path: str) -> bytes:
        """Read a file by path relative to the workspace root."""
        ...

    async def write_file(self, path: str, data: bytes) -> None:
        """Create or replace a file by path relative to the workspace root (parents created)."""
        ...

    async def export_bundle(self, dest: Path) -> bool:
        """Write a git bundle of the branch's commits since ``base_sha`` to ``dest`` on the host.
        The bundle is untrusted data (ADR-0014).

        False ("nothing new") if the branch tip is still ``head_sha`` (the run committed nothing;
        on a resumed branch the earlier runs' commits do not count, review 6b H1) or has no commit
        beyond ``base_sha``. True does not prove the tip descends from ``head_sha`` (the agent may
        have rewritten the branch): the publisher checks that on a clean clone. The bundle's size
        is checked inside the container before it is copied out."""
        ...

    async def add_archive(self, tar_path: Path) -> None:
        """Extract an **Odin-built** tar at the container's root, keeping the tar's owners and
        modes (plain ``docker cp``; ``--archive`` would chown everything to the sandbox user).
        Used to install tools (Claude Code, ADR-0017) before any repository code runs. Never pass
        a tar derived from repository content."""
        ...

    async def llm_gateway_events(self) -> list[dict[str, object]]:
        """Diagnostics only: the run's LLM gateway log events other than accounting records
        (``refused`` with ``status``/``reason``, ``betas_stripped``, ``max_tokens_lowered``, ...)
        among the log's last lines, oldest first, from the gateway's own log (not the sandbox's
        output). [] without a gateway or once it was removed. Only numbers and short single-line
        strings. Never the basis of a decision: the sandbox can flood the log (the budget stop is
        read from ``llm_ledger``)."""
        ...

    @property
    def llm_gateway(self) -> str | None:
        """The run's LLM gateway container (``ANTHROPIC_BASE_URL`` host), None without one."""
        ...

    async def llm_ledger(self) -> GatewayLedger:
        """``llm_usage``'s records and the gateway's durable ``budget_stop`` record (its first
        budget refusal; None if none, or if the records could not be read), from one read of the
        gateway's usage file, which the sandbox can neither write nor flood."""
        ...

    async def llm_usage(self) -> list[GatewayUsage]:
        """Metered LLM requests made through the run's gateway so far (each with its dollar
        cost); after ``destroy``, the records collected just before the gateway was removed.
        Never an unknown spend as zero: records the gateway could not settle, or could not have
        read, come back as conservative stand-ins (``estimated``, ``basis``: ``unsettled``,
        or ``spend_unknown`` = the run's whole LLM budget). Each record carries ``run_id``/``seq``: reporting
        it twice is harmless (``services.budget.record_usage``)."""
        ...

    async def destroy(self) -> None:
        """Remove the container (and the LLM gateway, after collecting its usage). Idempotent;
        never raises for an already-removed container."""
        ...


class Sandbox(Protocol):
    async def create(self, spec: WorkspaceSpec) -> Workspace:
        """Clone on the host, build (or reuse) the repository's image from its default branch's
        ``.odin/``, start the container and copy the tree in. Raises ``RepoEnvironmentError`` when
        the repository's files are missing or invalid or its image does not build (needs a human),
        ``SandboxInfraError`` (or ``CloneError``) on other failures, leaving nothing behind."""
        ...
