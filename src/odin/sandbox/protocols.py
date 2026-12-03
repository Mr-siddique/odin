"""The sandbox interface used by later chunks (developer agent, QA) and by test fakes (ADR-0014)."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from odin.sandbox.clone import CloneSource
from odin.sandbox.detect import SandboxOverrides, StackProfile
from odin.sandbox.gateway import GatewayUsage


@dataclass(frozen=True)
class WorkspaceSpec:
    task_id: int
    # Distinguishes runs of the same task (e.g. ``f"v{claim.version}"``). Lowercase letters,
    # digits, ``.``, ``_`` and ``-``; it is part of the container name.
    run_id: str
    issue_number: int
    default_branch: str
    source: CloneSource
    overrides: SandboxOverrides = field(default_factory=SandboxOverrides)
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
    def profile(self) -> StackProfile: ...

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
        False if there is nothing to export. The bundle is untrusted data (ADR-0014).

        True means "the branch has commits since ``base_sha``", **not** "something changed in this
        run": on a resumed branch (``resumed``) the earlier runs' commits count too. Chunk 10 must
        compare the bundle's branch tip with ``head_sha`` to tell whether this run committed
        anything. The bundle's size is checked inside the container before it is copied out."""
        ...

    @property
    def llm_gateway(self) -> str | None:
        """The run's LLM gateway container (``ANTHROPIC_BASE_URL`` host), None without one."""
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
        """Clone on the host, detect the stack, start the container and copy the tree in.
        Raises ``SandboxInfraError`` (or ``CloneError``) on failure, leaving nothing behind."""
        ...
