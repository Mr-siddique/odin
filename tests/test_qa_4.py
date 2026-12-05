# ruff: noqa: S603, S607, ASYNC109, ASYNC221
"""QA chunk 4 (Docker sandbox, ADR-0014): adversarial probes.

Defects found here (F1-F7) were strict xfails; they are fixed and now plain tests. Docker-dependent
probes are marked ``docker`` (opt-in: ``uv run pytest -q -m "docker or online"``) and skipped when
``docker info`` fails (as in ``test_sandbox_docker.py``).
"""

import asyncio
import dataclasses
import io
import os
import shutil
import socket
import subprocess
import tarfile
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from odin.config import Settings
from odin.sandbox.clone import CloneSource
from odin.sandbox.docker import DockerSandbox, DockerWorkspace, SandboxConfig
from odin.sandbox.errors import RepoEnvironmentError, SandboxError, SandboxInfraError
from odin.sandbox.process import ProcResult, SubprocessRunner, docker_env
from odin.sandbox.protocols import WorkspaceSpec
from tests.test_sandbox_docker import ENV_IMAGE, write_odin_env

IMAGE = os.environ.get("ODIN_TEST_SANDBOX_IMAGE", "buildpack-deps:trixie-scm")
BASE = Settings(_env_file=None)  # type: ignore[call-arg]
CONFIG = SandboxConfig.from_settings(BASE)


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


_skip_without_docker = pytest.mark.skipif(not _docker_available(), reason="Docker is not available")


def needs_docker(test: Callable[..., Any]) -> Callable[..., Any]:
    """Marks a test ``docker`` (excluded by default) and skips it when Docker is unavailable."""
    return pytest.mark.docker(_skip_without_docker(test))


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A local repo whose content is hostile: a symlink to /dev/zero."""
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hello\n")
    os.symlink("/dev/zero", repo / "zero")
    write_odin_env(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _spec(origin: Path, **kw: Any) -> WorkspaceSpec:
    return WorkspaceSpec(
        task_id=kw.pop("task_id", 42),
        run_id=kw.pop("run_id", "v1"),
        issue_number=3,
        default_branch="main",
        source=CloneSource(url=origin.as_uri(), token=SecretStr("ghs_" + "Q" * 36)),
        **kw,
    )


# ---------------------------------------------------------------------------------------------
# Fake runner (git real, docker scripted)
# ---------------------------------------------------------------------------------------------


def _res(stdout: bytes = b"", *, code: int | None = 0, stderr: bytes = b"") -> ProcResult:
    return ProcResult(code, stdout, stderr, 0, 0, 0.01, False)


@dataclass
class FakeRunner:
    handler: Callable[[list[str]], ProcResult | None] | None = None
    real: SubprocessRunner = field(default_factory=SubprocessRunner)

    async def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        stdin: bytes | Path | None = None,
        timeout: float | None = None,
        output_limit: int = 65536,
        cwd: Path | None = None,
    ) -> ProcResult:
        if self.handler is not None and (res := self.handler(list(argv))) is not None:
            return res
        if argv[0] == "git":
            return await self.real.run(argv, env=env, stdin=stdin, timeout=timeout, output_limit=output_limit, cwd=cwd)
        if argv[1:3] == ["network", "inspect"] and any(".IPAM.Config" in a for a in argv):
            return _res(b'[{"Subnet":"172.20.0.0/16"}]\n')  # no IPv4 gateway (inhibit_ipv4)
        if argv[1] == "inspect" and "-sandbox-proxy-" in argv[-1]:
            return _res(code=1, stderr=b"Error: No such object")
        if argv[1] == "inspect":
            return _res(b"true\n")
        if argv[1:3] == ["image", "inspect"] and any(".Config.Labels" in a for a in argv):
            return _res(b"sha256:" + b"0" * 64 + b"\ttrue\n")  # the repository's env image, built by Odin
        if argv[1:3] == ["image", "inspect"]:
            return _res(b"sha256:" + b"0" * 64 + b"\n")
        return _res()


async def _fake_ws(origin: Path, tmp_path: Path, **cfg: Any) -> tuple[Any, FakeRunner]:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    runner = FakeRunner()
    sb = DockerSandbox(
        dataclasses.replace(CONFIG, tmp_dir=staging, **cfg), worker_id="qa4", runner=runner, env=docker_env({})
    )
    return await sb.create(_spec(origin)), runner


# ---------------------------------------------------------------------------------------------
# Unit-level defects
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [b"", b"garbage" * 100, b"\0" * 300])
async def test_export_bundle_malformed_tar_is_a_sandbox_error(origin: Path, tmp_path: Path, payload: bytes) -> None:
    ws, runner = await _fake_ws(origin, tmp_path)
    runner.handler = lambda argv: _res(payload) if argv[1] == "cp" else _res(b"100\n")
    with pytest.raises(SandboxError) as exc:
        await ws.export_bundle(tmp_path / "out.bundle")
    assert "size" not in str(exc.value)


async def test_export_bundle_truncated_tar_member(origin: Path, tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo("odin-export.bundle")
        data = b"# v2 git bundle\n" + b"x" * 2000
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))
    truncated = buf.getvalue()[:700]
    ws, runner = await _fake_ws(origin, tmp_path)
    runner.handler = lambda argv: _res(truncated) if argv[1] == "cp" else _res(b"2016\n")
    with pytest.raises(Exception) as exc:
        await ws.export_bundle(tmp_path / "out.bundle")
    assert not (tmp_path / "out.bundle").exists()  # nothing written on the host, whatever the type
    assert isinstance(exc.value, SandboxError)  # QA4-F5 fixed


async def test_read_file_exec_start_failure_is_infra(origin: Path, tmp_path: Path) -> None:
    ws, runner = await _fake_ws(origin, tmp_path)
    runc = (
        b"OCI runtime exec failed: exec failed: unable to start container process: error executing "
        b"setns process: exit status 1; runc init error(s): unable to spawn stage-1: Resource temporarily "
        b"unavailable\r\n"
    )
    runner.handler = lambda argv: _res(runc, code=128) if argv[1] == "exec" else None
    with pytest.raises(SandboxInfraError):
        await ws.read_file("README.md")


async def test_missing_tmp_dir_is_infra(origin: Path, tmp_path: Path) -> None:
    sb = DockerSandbox(
        dataclasses.replace(CONFIG, tmp_dir=tmp_path / "does-not-exist"),
        worker_id="qa4",
        runner=FakeRunner(),
        env=docker_env({}),
    )
    with pytest.raises(SandboxInfraError):
        await sb.create(_spec(origin))


def test_http_git_base_url_rejected_at_settings_load() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, sandbox_git_base_url="http://ghe.internal")  # type: ignore[call-arg]


def test_unitless_tiny_memory_rejected_at_settings_load() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, sandbox_memory="4")  # type: ignore[call-arg]


# ---------------------------------------------------------------------------------------------
# Docker integration probes
# ---------------------------------------------------------------------------------------------


async def _docker_ws(origin: Path, tmp_path: Path, **settings: Any) -> DockerWorkspace:
    staging = tmp_path / f"staging-{uuid.uuid4().hex[:6]}"
    staging.mkdir()
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        sandbox_tmp_dir=str(staging),
        sandbox_memory="256m",
        sandbox_cpus=1.0,
        **{"sandbox_pids_limit": 128, "sandbox_label_prefix": "odintest", "sandbox_env_image": ENV_IMAGE, **settings},
    )
    sb = DockerSandbox(SandboxConfig.from_settings(s), worker_id="pytest-qa4")
    return await sb.create(_spec(origin, task_id=999_997, run_id="q" + uuid.uuid4().hex[:12]))


@pytest.fixture
async def ws(origin: Path, tmp_path: Path) -> AsyncIterator[DockerWorkspace]:
    w = await _docker_ws(origin, tmp_path, sandbox_docker_timeout_seconds=5)
    try:
        yield w
    finally:
        await w.destroy()


async def _ps(w: DockerWorkspace) -> str:
    r = await w.exec("ps -eo args")
    return r.stdout


@needs_docker
async def test_read_file_dev_zero_symlink_fails_fast_and_cleanly(ws: DockerWorkspace) -> None:
    started = time.monotonic()
    with pytest.raises(SandboxError) as exc:
        await ws.read_file("zero")
    assert not isinstance(exc.value, SandboxInfraError), "repository content is not an infrastructure failure"
    assert time.monotonic() - started < 3
    assert "cat -- /workspace/zero" not in await _ps(ws)


@needs_docker
async def test_background_children_do_not_outlive_their_exec(ws: DockerWorkspace) -> None:
    res = await ws.exec("sleep 271 >/dev/null 2>&1 & echo started")
    assert res.ok
    assert "sleep 271" not in await _ps(ws)


@needs_docker
async def test_exec_that_cannot_start_is_infrastructure(origin: Path, tmp_path: Path) -> None:
    w = await _docker_ws(origin, tmp_path, sandbox_pids_limit=40)
    try:
        await w.exec("for i in $(seq 80); do sleep 120 >/dev/null 2>&1 & done; true", timeout=20)
        with pytest.raises(SandboxInfraError):
            res = await w.exec("echo ok")
            print(res)
    finally:
        await w.destroy()


@needs_docker
async def test_container_killed_mid_exec_is_infrastructure(ws: DockerWorkspace) -> None:
    async def kill_soon() -> None:
        await asyncio.sleep(1.5)
        await asyncio.to_thread(subprocess.run, ["docker", "kill", ws.name], capture_output=True)

    task = asyncio.create_task(kill_soon())
    with pytest.raises(SandboxInfraError):
        await ws.exec("sleep 30", timeout=20)
    await task


@needs_docker
async def test_timeout_kills_setsid_nohup_children(ws: DockerWorkspace) -> None:
    res = await ws.exec("setsid nohup sleep 281 >/dev/null 2>&1 & (sleep 282 &) ; sleep 283", timeout=2)
    assert res.timed_out
    ps = await _ps(ws)
    assert "sleep 281" not in ps and "sleep 282" not in ps and "sleep 283" not in ps


def _host_port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


@needs_docker
@pytest.mark.skipif(not _host_port_open(5432), reason="nothing published on host port 5432")
async def test_sandbox_cannot_reach_host_postgres(ws: DockerWorkspace) -> None:
    """QA4-F1 (fixed): the sandbox has no route to the Docker host, and the egress proxy refuses it."""
    route = (await ws.exec("cat /proc/net/route")).stdout.splitlines()
    gateways = [
        ".".join(str(b) for b in reversed(bytes.fromhex(line.split()[2])))
        for line in route[1:]
        if line.split()[1] == "00000000"
    ]
    assert gateways == []  # internal network: no default route at all
    net_gw = subprocess.run(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.Gateway}} {{end}}", ws.name],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    net_gw = [g for g in net_gw if g.count(".") == 3]  # internal networks may report no gateway
    hosts = ["host.docker.internal", "gateway.docker.internal", "192.168.65.254", "172.17.0.1", *net_gw]
    probe = (
        f"for h in {' '.join(hosts)}; do "
        'timeout 3 bash -c "</dev/tcp/$h/5432" 2>/dev/null && echo "OPEN $h"; '
        'echo "CONNECT $(curl -s -o /dev/null -m 5 -p -w %{http_connect} http://$h:5432/) $h"; '
        'echo "CONNECT $(curl -s -o /dev/null -m 5 -w %{http_connect} https://$h/) $h"; done; true'
    )
    out = (await ws.exec(probe, timeout=120)).stdout
    assert "OPEN" not in out, out
    connects = [line.split()[1] for line in out.splitlines() if line.startswith("CONNECT ")]
    assert connects and all(code == "403" for code in connects), out  # the proxy refuses the tunnel


@needs_docker
async def test_sandboxes_are_isolated_from_each_other(ws: DockerWorkspace, origin: Path, tmp_path: Path) -> None:
    # The listener runs inside a long exec: background jobs are killed when their exec returns.
    listener = (
        "perl -MIO::Socket::INET -e '$s=IO::Socket::INET->new(LocalPort=>8089,Listen=>5,ReuseAddr=>1) or die;"
        ' alarm 50; while($c=$s->accept){print $c "from-other-task\\n"; close $c}\''
    )  # stopped with pkill after the probe (the alarm is only a backstop)
    serving = asyncio.create_task(ws.exec(listener, timeout=60))
    await asyncio.sleep(2)
    local = await ws.exec("timeout 5 bash -c 'exec 3<>/dev/tcp/127.0.0.1/8089 && head -1 <&3'")
    assert "from-other-task" in local.stdout
    ip = subprocess.run(
        ["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", ws.name],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    other = await _docker_ws(origin, tmp_path)
    try:
        out = await other.exec(f"timeout 5 bash -c 'exec 3<>/dev/tcp/{ip}/8089 && head -1 <&3'; true", timeout=20)
        assert "from-other-task" not in out.stdout
    finally:
        await other.destroy()
        await ws.exec("pkill -f IO::Socket::INET || true")
        await serving


@needs_docker
async def test_partial_create_failure_leaves_nothing(origin: Path, tmp_path: Path) -> None:
    """Decision 31: a Dockerfile whose base image can't be pulled is a build failure (the repository's
    problem: comment + BLOCKED upstream), with the build log's end, and nothing is left behind."""
    staging = tmp_path / "staging"
    staging.mkdir()
    s = Settings(  # type: ignore[call-arg]
        _env_file=None, sandbox_tmp_dir=str(staging), sandbox_create_timeout_seconds=60,
        sandbox_label_prefix="odintest", sandbox_env_image=ENV_IMAGE, sandbox_build_timeout_seconds=120,
    )  # fmt: skip
    sb = DockerSandbox(SandboxConfig.from_settings(s), worker_id="pytest-qa4")
    # A registry on 127.0.0.1:1 refuses the connection at once: a real pull failure without
    # the ~30 s i/o timeout that "localhost:1" (IPv6 first) costs on Docker Desktop.
    write_odin_env(origin, dockerfile="FROM 127.0.0.1:1/odin-qa4-nonexistent:1\n")
    _git(origin, "commit", "-q", "-am", "unbuildable")
    spec = _spec(origin, task_id=999_996, run_id="q" + uuid.uuid4().hex[:12])
    with pytest.raises(RepoEnvironmentError) as exc:
        await sb.create(spec)
    assert exc.value.kind == "build_failed" and "odin-qa4-nonexistent" in exc.value.log_tail
    name = sb.config.container_name(spec.task_id, spec.run_id)
    assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0
    assert list(staging.iterdir()) == []


@needs_docker
async def test_sweep_only_touches_its_own_prefix(tmp_path: Path) -> None:
    prefix = "qa4s" + uuid.uuid4().hex[:6]
    names = {k: f"{prefix}-{k}" for k in ("old", "fresh", "nolabel", "foreign")}
    labels = {
        "old": ["--label", f"{prefix}.managed=true", "--label", f"{prefix}.created=1"],
        "fresh": ["--label", f"{prefix}.managed=true", "--label", f"{prefix}.created={int(time.time())}"],
        "nolabel": ["--label", f"{prefix}.managed=true"],
        "foreign": ["--label", f"{prefix}x.managed=true", "--label", f"{prefix}x.created=1"],
    }
    try:
        for k, name in names.items():
            subprocess.run(
                ["docker", "create", "--name", name, *labels[k], IMAGE, "true"], check=True, capture_output=True
            )
        s = Settings(_env_file=None, sandbox_label_prefix=prefix)  # type: ignore[call-arg]
        removed = await DockerSandbox(SandboxConfig.from_settings(s), worker_id="pytest-qa4").sweep()
        exists = {
            k: subprocess.run(["docker", "inspect", n], capture_output=True).returncode == 0 for k, n in names.items()
        }
        assert removed == 1
        assert exists == {"old": False, "fresh": True, "nolabel": True, "foreign": True}
        # Unrelated containers on this host (e.g. compose services) are untouched.
        for other in ("odin-postgres-1",):
            ps = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True)
            if other in ps.stdout:
                assert subprocess.run(["docker", "inspect", other], capture_output=True).returncode == 0
    finally:
        subprocess.run(["docker", "rm", "-f", *names.values()], capture_output=True)
