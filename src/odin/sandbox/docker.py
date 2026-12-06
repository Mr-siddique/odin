"""Docker implementation of the sandbox (ADR-0014).

One container per task run, driven through the ``docker`` CLI with argv lists (no shell on the
host, no SDK dependency). Flow of ``DockerSandbox.create``:

1. Clone on the host into a fresh temp dir (``clone.py``: token only in git's env, hooks off).
2. The repository's own environment (decision 31, ``environment.py``): ``.odin/`` read from the
   **default branch** of that pristine clone, ``checks.toml`` parsed, the image built from
   ``.odin/Dockerfile`` (only ``.odin/`` as context) or reused from the cache by content hash.
3. Pack the tree into a tar on the host (ownership rewritten to the sandbox user, symlinks kept
   as symlinks, special files dropped), then ``docker create`` the hardened container,
   ``docker cp -a`` the tar in and ``docker start`` it. The temp dir is deleted on every path.
4. Check that ``git`` runs inside the container.

Hardening: non-root user, ``--cap-drop=ALL``, ``no-new-privileges``, pids/memory/cpu limits,
``--init``, **no** mounts, **no** Docker socket, **no** environment from the host (only constant
``--env K=V`` values (``HOME``, ``CI``) and the proxy variables), labels for cleanup and a
deterministic name per task run. Network (``network.py``): by default the container sits alone on
its own ``--internal`` network and reaches the internet only through the egress proxy.

After the container has touched the tree, the host never runs git (or anything) on it again.
Commits leave only as a bundle (``export_bundle``) that chunk 10 must fetch into a *clean* host
clone (ADR-0014).
"""

import asyncio
import re
import shutil
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import structlog
from pydantic import SecretStr

from odin.config import Settings
from odin.redaction import redact_secrets
from odin.sandbox.archive import single_regular_file as _single_regular_file
from odin.sandbox.clone import CloneResult, HostGit, clone_repository
from odin.sandbox.environment import EnvironmentConfig, RepoEnvironment, RepoEnvironments
from odin.sandbox.errors import RepoEnvironmentError, SandboxError, SandboxInfraError
from odin.sandbox.gateway import GatewayConfig, GatewayLedger, GatewayUsage, GatewayUsageSink, LlmGateways
from odin.sandbox.network import NetworkConfig, SandboxNetworks
from odin.sandbox.process import ProcessRunner, ProcResult, SubprocessRunner, docker_env
from odin.sandbox.protocols import ExecResult, WorkspaceSpec

log = structlog.get_logger()

# Marks every process started by one ``exec`` so a timeout can kill exactly those processes.
EXEC_MARKER_ENV = "ODIN_SANDBOX_EXEC"
_EXPORT_PATH = "/tmp/odin-export.bundle"  # noqa: S108 - a path inside the container

_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,39}$")

# Kills every process whose environment carries the exec marker ($1). Runs inside the container.
_KILL_SCRIPT = (
    "for i in 1 2; do for p in /proc/[0-9]*; do "
    'if tr "\\000" "\\n" < "$p/environ" 2>/dev/null | grep -qx "' + EXEC_MARKER_ENV + '=$1"; then '
    'kill -9 "${p#/proc/}" 2>/dev/null; fi; done; done; true'
)
_WRITE_SCRIPT = 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1"'
# Exit 3: missing (or a dangling link); 4: not a regular file (a FIFO or a link to /dev/zero
# would block or never end). ``head -c`` caps what is read even if the file grows.
_READ_SCRIPT = '[ -e "$1" ] || exit 3; [ -f "$1" ] || exit 4; exec head -c "$2" -- "$1"'
_READ_MISSING, _READ_NOT_REGULAR = 3, 4
# Args: branch, base (default-branch head), workspace, output, start (the branch head the run
# started from). Exit 3 = nothing new: the tip is still the start head (review 6b H1: on a resumed
# branch "commits since base" counts the earlier runs' work), or it has nothing beyond the default
# branch. The bundle holds every branch commit beyond ``base`` (the publisher's fresh clone has
# ``base``). Prints the bundle's size, so an oversized bundle is refused before ``docker cp``.
_EXPORT_SCRIPT = (
    'set -e; cd "$3"; tip=$(git rev-parse --verify "refs/heads/$1^{commit}"); '
    'if [ "$tip" = "$5" ]; then exit 3; fi; n=$(git rev-list --count "$2..$tip"); '
    'if [ "$n" = 0 ]; then exit 3; fi; rm -f "$4"; git bundle create -q "$4" "refs/heads/$1" "^$2"; '
    'wc -c < "$4"'
)


@dataclass(frozen=True)
class SandboxConfig:
    """Everything operational comes from ``Settings`` (``ODIN_SANDBOX_*``); build it with
    ``from_settings`` (tests tweak it with ``dataclasses.replace``)."""

    docker: str
    git: str
    uid: int
    gid: int
    workspace_dir: str
    home_dir: str
    label_prefix: str
    memory: str
    cpus: float
    pids_limit: int
    nofile_limit: int
    # ``--storage-opt size=``; empty = not set (driver-dependent).
    storage_size: str
    exec_timeout_seconds: float
    output_limit_bytes: int
    max_file_bytes: int
    max_bundle_bytes: int
    # ``docker create`` may pull the image.
    create_timeout_seconds: float
    # Every other docker CLI call (cp, start, rm, inspect, ps).
    docker_timeout_seconds: float
    clone_timeout_seconds: float
    max_age_seconds: float
    # The ``git --version`` check in every new container.
    probe_timeout_seconds: float
    tmp_dir: Path | None
    environment: EnvironmentConfig
    network: NetworkConfig
    # The per-run LLM gateway (ADR-0016); used only for specs with ``llm_budget_usd``.
    gateway: GatewayConfig | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "SandboxConfig":
        return cls(
            docker=settings.sandbox_docker_binary,
            git=settings.sandbox_git_binary,
            uid=settings.sandbox_uid,
            gid=settings.sandbox_gid,
            workspace_dir=settings.sandbox_workspace_dir,
            home_dir=settings.sandbox_home_dir,
            label_prefix=settings.sandbox_label_prefix,
            memory=settings.sandbox_memory,
            cpus=settings.sandbox_cpus,
            pids_limit=settings.sandbox_pids_limit,
            nofile_limit=settings.sandbox_nofile_limit,
            storage_size=settings.sandbox_storage_size,
            exec_timeout_seconds=settings.sandbox_exec_timeout_seconds,
            output_limit_bytes=settings.sandbox_output_limit_bytes,
            max_file_bytes=settings.sandbox_max_file_bytes,
            max_bundle_bytes=settings.sandbox_max_bundle_bytes,
            create_timeout_seconds=settings.sandbox_create_timeout_seconds,
            docker_timeout_seconds=settings.sandbox_docker_timeout_seconds,
            clone_timeout_seconds=settings.sandbox_clone_timeout_seconds,
            max_age_seconds=settings.sandbox_max_age_seconds,
            probe_timeout_seconds=settings.sandbox_probe_timeout_seconds,
            tmp_dir=Path(settings.sandbox_tmp_dir) if settings.sandbox_tmp_dir else None,
            environment=EnvironmentConfig.from_settings(settings),
            network=NetworkConfig.from_settings(settings),
            gateway=GatewayConfig.from_settings(settings),
        )

    def label(self, name: str) -> str:
        return f"{self.label_prefix}.{name}"

    def container_name(self, task_id: int, run_id: str) -> str:
        if task_id < 1:
            raise ValueError("task_id must be positive")
        if not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("run_id must match [a-z0-9][a-z0-9_.-]{0,39}")
        return f"{self.label_prefix}-task-{task_id}-{run_id}"

    def workspace_path(self, path: str) -> str:
        """Absolute in-container path for a workspace-relative ``path``. Rejects absolute paths,
        ``..`` and NUL. (Symlinks inside the container may still point elsewhere *in the
        container*; that is fine: there is nothing of the host's in there.)"""
        if not path or "\0" in path or path.startswith("/"):
            raise ValueError("path must be relative to the workspace")
        parts = [p for p in PurePosixPath(path).parts if p != "."]
        if not parts or ".." in parts:
            raise ValueError("path must stay inside the workspace")
        return f"{self.workspace_dir}/{PurePosixPath(*parts)}"


def _text(data: bytes, dropped: int) -> str:
    out = data.decode("utf-8", "replace")
    return f"[odin: {dropped} earlier bytes truncated]\n{out}" if dropped else out


def _stderr(res: ProcResult) -> str:
    return redact_secrets(res.stderr.decode("utf-8", "replace").strip())[-1000:]


class DockerCli:
    """Thin wrapper: runs ``docker <args>`` with an allowlisted env and maps start failures."""

    def __init__(self, config: SandboxConfig, runner: ProcessRunner, env: Mapping[str, str]) -> None:
        self.config = config
        self.runner = runner
        self.env = dict(env)

    async def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | Path | None = None,
        timeout: float | None = None,
        output_limit: int | None = None,
    ) -> ProcResult:
        try:
            return await self.runner.run(
                [self.config.docker, *args],
                env=self.env,
                stdin=stdin,
                timeout=self.config.docker_timeout_seconds if timeout is None else timeout,
                output_limit=self.config.output_limit_bytes if output_limit is None else output_limit,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise SandboxInfraError(f"docker CLI unavailable: {type(exc).__name__}") from exc

    async def check(self, what: str, args: Sequence[str], **kw: object) -> ProcResult:
        res = await self.run(args, **kw)  # type: ignore[arg-type]
        if res.timed_out:
            raise SandboxInfraError(f"{what} timed out")
        if res.returncode != 0:
            raise SandboxInfraError(f"{what} failed (exit {res.returncode}): {_stderr(res)}")
        return res

    async def remove(self, name: str) -> None:
        """``docker rm -f``; a missing container is fine."""
        res = await self.run(["rm", "--force", "--volumes", name])
        # "already in progress": another worker is removing the same container (re-review N2).
        if res.returncode != 0 and b"No such container" not in res.stderr and b"already in progress" not in res.stderr:
            raise SandboxInfraError(f"docker rm failed (exit {res.returncode}): {_stderr(res)}")

    async def is_running(self, name: str) -> bool:
        res = await self.run(["inspect", "--type", "container", "--format", "{{.State.Running}}", name])
        return res.returncode == 0 and res.stdout.strip() == b"true"


@dataclass(frozen=True)
class _Marked:
    """Result of a command run under an exec marker: ``started`` is False when docker could not
    start the process at all (no start sentinel), which is an infrastructure failure."""

    res: ProcResult
    started: bool
    stderr: bytes


class DockerWorkspace:
    def __init__(
        self,
        cli: DockerCli,
        *,
        name: str,
        clone: CloneResult,
        environment: RepoEnvironment,
        networks: SandboxNetworks | None = None,
        network: str | None = None,
        gateways: LlmGateways | None = None,
        gateway: str | None = None,
        llm_budget_usd: float | None = None,
        run_id: str = "",
    ) -> None:
        self._cli = cli
        self._run_id = run_id
        self._cfg = cli.config
        self._networks = networks
        self._network = network
        self._gateways = gateways
        self._gateway = gateway
        self._gateway_ledger: GatewayLedger | None = None
        self._llm_budget_usd = llm_budget_usd
        self._name = name
        self._branch = clone.branch
        self._resumed = clone.resumed
        self._base_sha = clone.base_sha
        self._head_sha = clone.head_sha
        self._environment = environment
        self._destroyed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def branch(self) -> str:
        return self._branch

    @property
    def resumed(self) -> bool:
        return self._resumed

    @property
    def base_sha(self) -> str:
        return self._base_sha

    @property
    def head_sha(self) -> str:
        return self._head_sha

    @property
    def environment(self) -> RepoEnvironment:
        return self._environment

    def _exec_argv(self, *, interactive: bool = False, env: Mapping[str, str] | None = None) -> list[str]:
        argv = ["exec"]
        if interactive:
            argv.append("--interactive")
        argv += ["--user", f"{self._cfg.uid}:{self._cfg.gid}", "--workdir", self._cfg.workspace_dir]
        for key, value in (env or {}).items():
            argv += ["--env", f"{key}={value}"]
        argv.append(self._name)
        return argv

    async def _raise_if_gone(self, *, started: bool = False) -> None:
        """Raise if the container no longer runs. Before the command started (or when the
        container was removed altogether) that is a transient infrastructure failure. A container
        that *stopped* while a command ran was most likely stopped by that command (``kill 1``,
        ``kill -9 -1``, the memory limit): retrying would loop, so it is ``transient=False``."""
        res = await self._cli.run(
            ["inspect", "--type", "container", "--format",
             "{{.State.Running}} {{.State.OOMKilled}} {{.State.ExitCode}}", self._name]
        )  # fmt: skip
        fields = res.stdout.decode("utf-8", "replace").split()
        if res.returncode == 0 and fields[:1] == ["true"]:
            return
        if res.returncode != 0 or not started:
            raise SandboxInfraError(f"sandbox container {self._name} is not running")
        oom = " (out of memory)" if fields[1:2] == ["true"] else ""
        code = fields[2] if len(fields) > 2 else "?"
        raise SandboxInfraError(
            f"sandbox container {self._name} stopped while a command ran (exit {code}){oom}; "
            "the command probably killed it",
            transient=False,
        )

    async def _run_marked(
        self,
        script: str,
        args: Sequence[str] = (),
        *,
        timeout: float,
        stdin: bytes | None = None,
        output_limit: int | None = None,
    ) -> tuple[_Marked, str]:
        """Run ``sh -c script`` with a fresh exec marker. The script first writes a start
        sentinel to stderr, so a non-zero exit without it means docker never started the process
        (pids exhausted, runc failure, container gone): ``started`` is False."""
        if self._destroyed:
            raise SandboxInfraError("workspace was destroyed")
        exec_id = uuid.uuid4().hex
        sentinel = f"odin-exec-started-{exec_id}\n".encode()
        wrapped = f"printf 'odin-exec-started-{exec_id}\\n' >&2; {script}"
        argv = [
            *self._exec_argv(interactive=stdin is not None, env={EXEC_MARKER_ENV: exec_id}),
            "sh", "-c", wrapped, "odin-sh", *args,
        ]  # fmt: skip
        res = await self._cli.run(argv, stdin=stdin, timeout=timeout, output_limit=output_limit)
        stderr = res.stderr
        if stderr.startswith(sentinel):
            stderr, started = stderr[len(sentinel) :], True
        else:
            # A lost front (truncated stream) still proves the command produced output.
            started = res.stderr_dropped > 0 or (res.returncode == 0 and not res.timed_out)
        return _Marked(res, started, stderr), exec_id

    async def _kill_marked(self, exec_id: str, *, started: bool = True) -> None:
        """Kill every process still carrying this exec's marker (children, background jobs)."""
        kill = await self._cli.run([*self._exec_argv(), "sh", "-c", _KILL_SCRIPT, "odin-kill", exec_id])
        if kill.returncode != 0:
            await self._raise_if_gone(started=started)
            # e.g. pids exhausted: the next exec will not start either and reports infra.
            log.warning("sandbox.exec_kill_failed", container=self._name, stderr=_stderr(kill))

    async def _not_started(self, what: str, marked: _Marked, exec_id: str) -> SandboxInfraError:
        if marked.res.timed_out:
            # No sentinel within the timeout, yet the process may have started after all (e.g. a
            # slow runtime): kill whatever carries the marker before reporting.
            await self._kill_marked(exec_id, started=False)
        await self._raise_if_gone()
        detail = (marked.res.stdout + marked.res.stderr).decode("utf-8", "replace").strip()
        return SandboxInfraError(f"{what}: docker could not start the process: {redact_secrets(detail)[-500:]}")

    async def exec(self, command: str, *, timeout: float | None = None) -> ExecResult:
        if not command.strip() or "\0" in command:
            raise ValueError("command must be a non-empty string without NUL")
        if self._destroyed:
            raise SandboxInfraError("workspace was destroyed")
        limit = self._cfg.exec_timeout_seconds if timeout is None else timeout
        if limit <= 0:
            raise ValueError("timeout must be positive")
        # ``exec sh -c`` keeps the marker in the environment of the command and its children.
        marked, exec_id = await self._run_marked('exec sh -c "$1"', [command], timeout=limit)
        res = marked.res
        if not marked.started:
            raise await self._not_started("exec", marked, exec_id)
        # Killing the docker CLI (timeout) does not stop the process in the container, and a
        # command may leave background jobs behind: after *every* exec, kill what carries its marker.
        await self._kill_marked(exec_id)
        if not res.timed_out and res.returncode != 0:
            # docker itself reports failures with exit codes a command could also use (1, 125-127):
            # a container that is no longer running is never an ordinary result.
            await self._raise_if_gone(started=True)
        return ExecResult(
            command=command,
            exit_code=None if res.timed_out else res.returncode,
            stdout=_text(res.stdout, res.stdout_dropped),
            stderr=_text(marked.stderr, res.stderr_dropped),
            stdout_truncated=res.stdout_dropped > 0,
            stderr_truncated=res.stderr_dropped > 0,
            duration_seconds=res.duration_seconds,
            timed_out=res.timed_out,
        )

    async def read_file(self, path: str) -> bytes:
        target = self._cfg.workspace_path(path)
        cap = self._cfg.max_file_bytes
        marked, exec_id = await self._run_marked(
            _READ_SCRIPT,
            [target, str(cap + 1)],
            timeout=self._cfg.docker_timeout_seconds,
            output_limit=cap + 1,
        )
        res = marked.res
        if res.timed_out:
            if not marked.started:
                raise await self._not_started("read_file", marked, exec_id)
            await self._kill_marked(exec_id)
            raise SandboxError(f"read_file timed out: {path}", transient=False)
        if not marked.started:
            raise await self._not_started("read_file", marked, exec_id)
        if res.returncode == _READ_MISSING:
            raise FileNotFoundError(path)
        if res.returncode == _READ_NOT_REGULAR:
            raise SandboxError(f"not a regular file: {path}", transient=False)
        if res.returncode != 0:
            await self._raise_if_gone(started=True)
            raise SandboxError(f"cannot read {path}: {_tail(marked.stderr)}", transient=False)
        if res.stdout_dropped or len(res.stdout) > cap:
            raise SandboxError(f"file larger than {cap} bytes", transient=False)
        return res.stdout

    async def write_file(self, path: str, data: bytes) -> None:
        target = self._cfg.workspace_path(path)
        if len(data) > self._cfg.max_file_bytes:
            raise SandboxError(f"file larger than {self._cfg.max_file_bytes} bytes", transient=False)
        marked, exec_id = await self._run_marked(
            _WRITE_SCRIPT, [target], stdin=data, timeout=self._cfg.docker_timeout_seconds
        )
        res = marked.res
        if res.timed_out:
            if not marked.started:
                raise await self._not_started("write_file", marked, exec_id)
            await self._kill_marked(exec_id)
            # e.g. the path is a FIFO the repository planted
            raise SandboxError(f"write_file timed out: {path}", transient=False)
        if not marked.started:
            raise await self._not_started("write_file", marked, exec_id)
        if res.returncode != 0:
            await self._raise_if_gone(started=True)
            raise OSError(f"cannot write {path}: {_tail(marked.stderr)}")

    async def export_bundle(self, dest: Path) -> bool:
        marked, exec_id = await self._run_marked(
            _EXPORT_SCRIPT,
            [self._branch, self._base_sha, self._cfg.workspace_dir, _EXPORT_PATH, self._head_sha],
            timeout=self._cfg.docker_timeout_seconds,
        )
        res = marked.res
        if not marked.started:
            raise await self._not_started("export_bundle", marked, exec_id)
        await self._kill_marked(exec_id)
        if res.timed_out:
            raise SandboxInfraError("bundle creation timed out")
        if res.returncode == 3:
            return False
        if res.returncode != 0:
            await self._raise_if_gone(started=True)
            raise SandboxError(f"git bundle failed (exit {res.returncode}): {_tail(marked.stderr)}", transient=False)
        size = res.stdout.decode("ascii", "replace").strip().splitlines()[-1:] or [""]
        if not size[0].strip().isdigit():
            raise SandboxError("bundle size unknown", transient=False)
        if int(size[0]) > self._cfg.max_bundle_bytes:
            raise SandboxError(f"bundle larger than {self._cfg.max_bundle_bytes} bytes", transient=False)
        # ``docker cp`` to stdout yields a tar stream; it is parsed in memory, never extracted.
        out = await self._cli.check(
            "docker cp (bundle)",
            ["cp", f"{self._name}:{_EXPORT_PATH}", "-"],
            output_limit=self._cfg.max_bundle_bytes + 64 * 1024,
        )
        if out.stdout_dropped:
            raise SandboxError("bundle too large", transient=False)
        data = _single_regular_file(out.stdout, self._cfg.max_bundle_bytes)
        if not data.startswith((b"# v2 git bundle\n", b"# v3 git bundle\n")):
            raise SandboxError("exported file is not a git bundle", transient=False)
        await asyncio.to_thread(dest.write_bytes, data)
        return True

    async def add_archive(self, tar_path: Path) -> None:
        if self._destroyed:
            raise SandboxInfraError("workspace was destroyed")
        # No ``--archive``: plain ``docker cp`` keeps the tar's owners (root for Odin's tools);
        # ``--archive`` would chown every entry to the container's user (QA-6b F2).
        await self._cli.check("docker cp (archive)", ["cp", "-", f"{self._name}:/"], stdin=tar_path)

    async def llm_gateway_events(self) -> list[dict[str, object]]:
        if self._gateways is None or self._gateway is None:
            return []
        return await self._gateways.log_events(self._gateway)

    @property
    def llm_gateway(self) -> str | None:
        return self._gateway

    async def llm_ledger(self) -> GatewayLedger:
        """The run's metered LLM requests so far (ADR-0016) and the gateway's budget stop, from one
        read of its usage file; empty without a gateway. After ``destroy`` it returns what was
        collected right before the gateway was removed. Never reports an unknown spend as zero: if
        the gateway's records can't be read at all, one ``spend_unknown`` record charges the run's
        whole LLM budget (QA-6a F3), and the budget stop is unknown (None)."""
        if self._gateways is None or self._gateway is None:
            return self._gateway_ledger or GatewayLedger(usage=[])
        try:
            return await self._gateways.read_ledger(self._gateway, self._run_id)
        except SandboxError as exc:
            return GatewayLedger(usage=[self._spend_unknown(exc)])

    async def llm_usage(self) -> list[GatewayUsage]:
        """``llm_ledger``'s usage records."""
        return list((await self.llm_ledger()).usage)

    def _spend_unknown(self, exc: Exception) -> GatewayUsage:
        assert self._gateways is not None
        log.error(
            "sandbox.gateway_spend_unknown",
            container=self._gateway,
            charged_usd=self._llm_budget_usd,
            error=str(exc),
        )
        return self._gateways.spend_unknown(self._run_id, self._llm_budget_usd or 0.0)

    async def destroy(self) -> None:
        """Remove the container (and the run's LLM gateway, after collecting its usage). Never
        raises: a failure is logged and the startup sweep is the backstop (label
        ``<prefix>.managed``)."""
        try:
            await self._cli.remove(self._name)
            self._destroyed = True
        except SandboxError as exc:
            log.warning("sandbox.destroy_failed", container=self._name, error=str(exc))
            return
        if self._gateways is not None and self._gateway is not None:
            try:
                self._gateway_ledger = await self._gateways.read_ledger(self._gateway, self._run_id)
            except SandboxError as exc:
                # The gateway is the only holder of the run's records: stop it (the key leaves
                # memory) but keep it, so they can still be copied out (a later ``llm_usage``, or
                # the startup sweep, which records them before removing it, replacing this
                # stand-in); until then the run's spend counts as its whole budget.
                self._gateway_ledger = GatewayLedger(usage=[self._spend_unknown(exc)])
                try:
                    await self._gateways.stop(self._gateway)
                except SandboxError as stop_exc:
                    log.error("sandbox.gateway_stop_failed", container=self._gateway, error=str(stop_exc))
                return  # the run network can't be removed while the gateway is attached
            try:
                await self._gateways.remove(self._gateway)
                self._gateway = None
            except SandboxError as exc:
                log.warning("sandbox.gateway_destroy_failed", container=self._gateway, error=str(exc))
                return  # the run network can't be removed while the gateway is attached
        if self._networks is not None and self._network is not None:
            # Disconnect the proxy and drop the run network; the proxy keeps serving other runs.
            try:
                await self._networks.remove_run_network(self._network)
                self._network = None
            except SandboxError as exc:
                log.warning("sandbox.network_destroy_failed", network=self._network, error=str(exc))


def _tail(data: bytes) -> str:
    return redact_secrets(data.decode("utf-8", "replace").strip())[-1000:]


def build_workspace_tar(src: Path, dest: Path, *, uid: int, gid: int, workspace_dir: str, home_dir: str) -> None:
    """Pack ``src`` as ``workspace_dir`` plus an empty ``home_dir``, owned by ``uid:gid``.

    Symlinks are stored as symlinks (never followed on the host); device files, FIFOs and
    sockets are dropped; setuid/setgid/sticky bits are cleared."""
    now = int(time.time())

    def owned(ti: tarfile.TarInfo) -> tarfile.TarInfo | None:
        if not (ti.isreg() or ti.isdir() or ti.issym() or ti.islnk()):
            return None
        ti.uid, ti.gid, ti.uname, ti.gname = uid, gid, "", ""
        ti.mode &= 0o777
        if ti.isdir():
            ti.mode |= 0o700
        return ti

    with tarfile.open(dest, "w", format=tarfile.PAX_FORMAT) as tar:
        tar.add(src, arcname=workspace_dir.lstrip("/"), recursive=True, filter=owned)
        home = tarfile.TarInfo(home_dir.lstrip("/"))
        home.type, home.mode, home.uid, home.gid, home.mtime = tarfile.DIRTYPE, 0o755, uid, gid, now
        tar.addfile(home)


class DockerSandbox:
    """``Sandbox`` backed by Docker. ``runner`` and ``clock`` are injectable for tests."""

    def __init__(
        self,
        config: SandboxConfig,
        *,
        worker_id: str,
        runner: ProcessRunner | None = None,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.time,
        anthropic_api_key: SecretStr | None = None,
        gateway_usage_sink: GatewayUsageSink | None = None,
    ) -> None:
        self.config = config
        # Records the usage of a gateway Odin retires on its own (sweep, a leftover in ``create``)
        # before it is removed (ADR-0016, review M3). The worker passes one that writes
        # ``agent.usage`` events; without one the records are only logged.
        self.gateway_usage_sink = gateway_usage_sink
        self.worker_id = worker_id
        self.runner = runner or SubprocessRunner()
        self.cli = DockerCli(config, self.runner, docker_env() if env is None else env)
        self.git = HostGit(self.runner, git=config.git, timeout=config.clone_timeout_seconds)
        self.clock = clock
        self.environments = RepoEnvironments(
            self.cli, self.git, config.environment, label_prefix=config.label_prefix, home=config.home_dir
        )
        self.networks = SandboxNetworks(
            self.cli,
            config.network,
            label_prefix=config.label_prefix,
            create_timeout=config.create_timeout_seconds,
            clock=clock,
        )
        # Held only to hand to the per-run gateway container (ADR-0016); never to the sandbox.
        self._anthropic_api_key = anthropic_api_key
        self.gateways = (
            LlmGateways(
                self.cli,
                config.gateway,
                label_prefix=config.label_prefix,
                create_timeout=config.create_timeout_seconds,
                clock=clock,
            )
            if config.gateway is not None
            else None
        )

    def _create_argv(
        self,
        name: str,
        task_id: int,
        environment: RepoEnvironment,
        network: str | None = None,
        proxy: str | None = None,
        gateway: str | None = None,
    ) -> list[str]:
        cfg = self.config
        argv = [
            "create",
            "--name", name,
            "--label", f"{cfg.label('managed')}=true",
            "--label", f"{cfg.label('task')}={task_id}",
            "--label", f"{cfg.label('worker')}={self.worker_id}",
            "--label", f"{cfg.label('created')}={int(self.clock())}",
            "--user", f"{cfg.uid}:{cfg.gid}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--pids-limit={cfg.pids_limit}",
            f"--memory={cfg.memory}",
            f"--memory-swap={cfg.memory}",
            f"--cpus={cfg.cpus}",
            f"--ulimit=nofile={cfg.nofile_limit}:{cfg.nofile_limit}",
            f"--network={network or 'bridge'}",
            "--init",
            "--workdir", cfg.workspace_dir,
        ]  # fmt: skip
        if cfg.storage_size:
            argv.append(f"--storage-opt=size={cfg.storage_size}")
        env = {**environment.env, **self.networks.sandbox_env(proxy, [gateway] if gateway else [])}
        if gateway is not None and self.gateways is not None:
            env.update(self.gateways.sandbox_env(gateway))  # base URL + a dummy key, never the real one
        for key, value in env.items():
            argv += ["--env", f"{key}={value}"]
        argv += ["--entrypoint", "sleep", "--", environment.image, "infinity"]
        return argv

    def _check_gateway_possible(self, spec: WorkspaceSpec) -> None:
        if spec.llm_budget_usd is None:
            return
        if self.gateways is None:
            raise SandboxInfraError("no LLM gateway is configured", transient=False)
        if self.config.network.mode != "proxy":
            # The gateway reaches the API through the egress proxy only (ADR-0016).
            raise SandboxInfraError("the LLM gateway needs ODIN_SANDBOX_NETWORK_MODE=proxy", transient=False)
        if self._anthropic_api_key is None or not self._anthropic_api_key.get_secret_value().strip():
            raise SandboxInfraError("the LLM gateway needs ODIN_ANTHROPIC_API_KEY", transient=False)

    async def create(self, spec: WorkspaceSpec) -> DockerWorkspace:
        name = self.config.container_name(spec.task_id, spec.run_id)
        self._check_gateway_possible(spec)
        try:
            tmp = Path(tempfile.mkdtemp(prefix="odin-ws-", dir=self.config.tmp_dir))
        except OSError as exc:
            raise SandboxInfraError(f"cannot create a staging directory in {self.config.tmp_dir}: {exc}") from exc
        created = False
        network: str | None = None
        proxy: str | None = None
        gateway: str | None = None
        try:
            home = tmp / "home"
            home.mkdir()
            clone = await clone_repository(
                self.git,
                spec.source,
                tmp / "repo",
                issue_number=spec.issue_number,
                default_branch=spec.default_branch,
                home=home,
            )
            # Decision 31: from the default branch of the pristine clone, before any container exists.
            work = tmp / "env"
            work.mkdir()
            environment = await self.environments.prepare(clone, source_url=spec.source.url, work=work)
            tar_path = tmp / "workspace.tar"
            await asyncio.to_thread(
                build_workspace_tar,
                clone.path,
                tar_path,
                uid=self.config.uid,
                gid=self.config.gid,
                workspace_dir=self.config.workspace_dir,
                home_dir=self.config.home_dir,
            )
            await self._remove_leftover(name)  # from a crashed run with the same name
            if spec.llm_budget_usd is not None and self.gateways is not None:
                # Its leftover gateway too (only if ours): it would keep the old run network alive.
                # Its records are recorded first (they are this run id's earlier spend).
                leftover = self.gateways.name(spec.task_id, spec.run_id)
                if not await self.gateways.drain(
                    leftover, sink=self.gateway_usage_sink, task_id=spec.task_id, run_id=spec.run_id
                ):
                    raise SandboxInfraError(f"leftover LLM gateway {leftover} could not be collected")
            created = True
            if self.config.network.mode != "open":
                network = self.networks.run_network_name(spec.task_id, spec.run_id)
                proxy = await self.networks.prepare_run_network(network, spec.task_id, int(self.clock()))
            if spec.llm_budget_usd is not None:
                assert self.gateways is not None and self._anthropic_api_key is not None  # _check_gateway_possible
                if network is None or proxy is None:
                    raise SandboxInfraError("the LLM gateway needs the run network and the egress proxy")
                gateway = self.gateways.name(spec.task_id, spec.run_id)
                await self.gateways.start(
                    gateway,
                    task_id=spec.task_id,
                    network=network,
                    proxy=proxy,
                    proxy_port=self.config.network.proxy_port,
                    budget_usd=spec.llm_budget_usd,
                    api_key=self._anthropic_api_key,
                    run_id=spec.run_id,
                    sink=self.gateway_usage_sink,
                )
            await self.cli.check(
                "docker create",
                self._create_argv(name, spec.task_id, environment, network, proxy, gateway),
                timeout=self.config.create_timeout_seconds,
            )
            await self.cli.check("docker cp (workspace)", ["cp", "--archive", "-", f"{name}:/"], stdin=tar_path)
            await self.cli.check("docker start", ["start", name])
            ws = DockerWorkspace(
                self.cli,
                name=name,
                clone=clone,
                environment=environment,
                networks=self.networks,
                network=network,
                gateways=self.gateways,
                gateway=gateway,
                llm_budget_usd=spec.llm_budget_usd,
                run_id=spec.run_id,
            )
            probe = await ws.exec("git --version", timeout=self.config.probe_timeout_seconds)
            if probe.timed_out:
                # A slow or overloaded host, not proof the image lacks git: transient (QA-10 F2).
                raise SandboxInfraError(f"the git probe in {name} timed out")
            if not probe.ok:
                # The repository's image (decision 31): its problem, not Odin's; never retried.
                reason = "the built image has no working `git` (Odin needs `sh` and `git` in it)"
                raise RepoEnvironmentError("build_failed", f"image {environment.tag} has no working git",
                                           reason=reason, log_tail=_tail((probe.stdout + probe.stderr).encode()),
                                           image=environment.tag)  # fmt: skip
            log.info(
                "sandbox.created",
                container=name,
                task_id=spec.task_id,
                image=environment.image,
                image_tag=environment.tag,
                image_built=environment.built,
                branch=clone.branch,
                resumed=clone.resumed,
                network_mode=self.config.network.mode,
                proxy=proxy,
                llm_gateway=gateway,
            )
            return ws
        except BaseException:
            if created:
                try:
                    await self.cli.remove(name)
                    if gateway is not None and self.gateways is not None:
                        await self.gateways.remove(gateway)
                    if network is not None:
                        await self.networks.remove_run_network(network)
                except SandboxError as exc:
                    log.warning("sandbox.cleanup_failed", container=name, error=str(exc))
            raise
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp, ignore_errors=True)

    async def _remove_leftover(self, name: str) -> None:
        """Remove a same-named container only if it carries this installation's label."""
        managed = await self.networks.get_label("container", name, self.config.label("managed"))
        if managed is None:
            return
        if managed != "true":
            raise SandboxInfraError(
                f"container {name} exists but is not labelled {self.config.label('managed')}; refusing to remove it",
                transient=False,
            )
        await self.cli.remove(name)

    async def sweep(self, *, max_age_seconds: float | None = None) -> int:
        """Remove this label prefix's containers, then run networks, older than ``max_age_seconds``
        (default: config), then proxies that serve no run network and are older than the proxy
        grace period. An LLM gateway is *drained* instead (stopped, its usage handed to
        ``gateway_usage_sink``, then removed; kept if that fails, review M3). Objects without a
        parseable ``<prefix>.created`` label and the egress network are left alone. A failed
        removal is logged and the sweep goes on. Returns how many objects were removed."""
        max_age = self.config.max_age_seconds if max_age_seconds is None else max_age_seconds
        res = await self.cli.check(
            "docker ps",
            ["ps", "--all", "--filter", f"label={self.config.label('managed')}=true",
             "--format", '{{.Names}}\t{{.Label "' + self.config.label("created") + '"}}\t{{.Label "'
             + self.config.label("gateway") + '"}}'],
        )  # fmt: skip
        cutoff = self.clock() - max_age
        removed = 0
        for line in res.stdout.decode("utf-8", "replace").splitlines():
            name, _, rest = line.partition("\t")
            created, _, is_gateway = rest.partition("\t")
            name = name.strip()
            if not created.strip().isdigit() or int(created) > cutoff:
                continue
            try:
                if is_gateway.strip() == "true":
                    if self.gateways is None:
                        log.warning("sandbox.sweep_gateway_skipped", container=name, reason="no gateway config")
                        continue
                    if not await self.gateways.drain(name, sink=self.gateway_usage_sink):
                        continue
                else:
                    await self.cli.remove(name)
                removed += 1
            except SandboxError as exc:
                log.warning("sandbox.sweep_failed", container=name, error=str(exc))
        removed += await self.networks.sweep(cutoff)
        removed += await self.networks.sweep_proxies(self.clock())
        if removed:
            log.info("sandbox.swept", removed=removed, max_age_seconds=max_age)
        return removed
