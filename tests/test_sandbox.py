# ruff: noqa: S603, S607, S108, ASYNC109, ASYNC240
"""Sandbox (ADR-0014): host-side clone, the repository's own image (ADR-0021), Docker argv/hardening
with a fake runner.

The Docker integration tests live in ``test_sandbox_docker.py`` and are skipped without Docker.
"""

import asyncio
import dataclasses
import io
import ipaddress
import json
import os
import subprocess
import tarfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import SecretStr, ValidationError

from odin.config import Settings
from odin.sandbox.clone import (
    CloneSource,
    HostGit,
    _check_no_credentials,
    branch_for_issue,
    clone_repository,
    github_clone_source,
)
from odin.sandbox.docker import EXEC_MARKER_ENV, DockerSandbox, SandboxConfig, build_workspace_tar
from odin.sandbox.environment import environment_tag
from odin.sandbox.errors import CloneError, RepoEnvironmentError, SandboxError, SandboxInfraError, SandboxSecurityError
from odin.sandbox.network import proxy_dockerfile, proxy_env, render_squid_config
from odin.sandbox.process import ProcResult, SubprocessRunner, docker_env
from odin.sandbox.protocols import WorkspaceSpec
from odin.worker import cli

# Built-in defaults only: never a developer's .env (hermetic).
BASE_SETTINGS = Settings(_env_file=None)  # type: ignore[call-arg]
CONFIG = SandboxConfig.from_settings(BASE_SETTINGS)


def container_name(task_id: int, run_id: str) -> str:
    return CONFIG.container_name(task_id, run_id)


def workspace_path(path: str) -> str:
    return CONFIG.workspace_path(path)


TOKEN = "ghs_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
IMAGE_ID = "sha256:" + "ab" * 32
PROXY_PREFIX = "odin-sandbox-proxy-"
AUTH = {"Authorization": "Bearer test-token"}


def _settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg]


def test_label_prefix_and_paths_come_from_settings() -> None:
    cfg = SandboxConfig.from_settings(
        _settings(sandbox_label_prefix="acme", sandbox_workspace_dir="/src", sandbox_home_dir="/h")
    )
    assert cfg.label("managed") == "acme.managed"
    assert cfg.container_name(3, "v1") == "acme-task-3-v1"
    assert cfg.workspace_path("a/b") == "/src/a/b"


# ---------------------------------------------------------------------------------------------
# Fixture git repository + recording runner
# ---------------------------------------------------------------------------------------------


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


ODIN_DOCKERFILE = "FROM python:3.12-trixie\n"
ODIN_CHECKS = 'install = "pip install -e ."\n\n[checks]\ntests = "pytest -q"\n'


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A local repository standing in for GitHub: main with a few files, a symlink and the sandbox
    files of decision 31 (``.odin/Dockerfile``, ``.odin/checks.toml``)."""
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\nversion = '0'\n")
    (repo / "package.json").write_text(json.dumps({"dependencies": {"react-native": "0.80.0"}}))
    (repo / "app.py").write_text("print('hi')\n")
    os.symlink("/etc/passwd", repo / "passwd-link")
    (repo / ".odin").mkdir()
    (repo / ".odin" / "Dockerfile").write_text(ODIN_DOCKERFILE)
    (repo / ".odin" / "checks.toml").write_text(ODIN_CHECKS)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


@dataclass
class Call:
    argv: list[str]
    env: dict[str, str]
    stdin: bytes | Path | None
    cwd: Path | None


def ok(stdout: bytes = b"", *, code: int | None = 0, stderr: bytes = b"", timed_out: bool = False) -> ProcResult:
    return ProcResult(
        returncode=None if timed_out else code,
        stdout=stdout,
        stderr=stderr,
        stdout_dropped=0,
        stderr_dropped=0,
        duration_seconds=0.01,
        timed_out=timed_out,
    )


Handler = Callable[[Call], ProcResult | None]


def started(call: Call, stderr: bytes = b"") -> bytes:
    """stderr as the in-container wrapper writes it: the start sentinel first."""
    marker = next(a.split("=", 1)[1] for a in call.argv if a.startswith(f"{EXEC_MARKER_ENV}="))
    return f"odin-exec-started-{marker}\n".encode() + stderr


def ran(
    call: Call, stdout: bytes = b"", *, code: int | None = 0, stderr: bytes = b"", timed_out: bool = False
) -> ProcResult:
    """A marked exec that started (sentinel present) and ended with ``code``."""
    return ok(stdout, code=code, stderr=started(call, stderr), timed_out=timed_out)


def is_marked(call: Call) -> bool:
    return call.argv[1] == "exec" and any(a.startswith(f"{EXEC_MARKER_ENV}=") for a in call.argv)


@dataclass
class FakeRunner:
    """Real subprocesses for ``git`` (so clones are real); scripted results for ``docker``.

    ``handler`` may return a ProcResult for any call; None falls back to the default (git: real,
    docker: success with empty output, except ``inspect`` → running)."""

    handler: Handler | None = None
    git_argv_hook: Callable[[list[str]], list[str]] | None = None
    calls: list[Call] = field(default_factory=list)
    real: SubprocessRunner = field(default_factory=SubprocessRunner)
    tars: list[bytes] = field(default_factory=list)
    proxies: list[str] = field(default_factory=list)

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
        call = Call(list(argv), dict(env), stdin, cwd)
        self.calls.append(call)
        if isinstance(stdin, Path) and stdin.exists():
            self.tars.append(stdin.read_bytes())
        if self.handler is not None and (res := self.handler(call)) is not None:
            return res
        if argv[0] == "git":
            real_argv = self.git_argv_hook(list(argv)) if self.git_argv_hook else list(argv)
            return await self.real.run(real_argv, env=env, stdin=stdin, timeout=timeout,
                                       output_limit=output_limit, cwd=cwd)  # fmt: skip
        if argv[1] == "create" and "--name" in argv and argv[argv.index("--name") + 1].startswith(PROXY_PREFIX):
            self.proxies.append(argv[argv.index("--name") + 1])
            return ok(b"f00dcafe\n")  # the new container's ID
        if argv[1:3] == ["network", "inspect"] and any(".IPAM.Config" in a for a in argv):
            return ok(b'[{"Subnet":"172.20.0.0/16"}]\n')  # no IPv4 gateway (inhibit_ipv4)
        if argv[1:3] == ["network", "inspect"]:
            return ok(" ".join([*self.proxies, "odin-task-42-v3"]).encode() + b"\n")
        if argv[1] == "inspect" and argv[-1].startswith(PROXY_PREFIX):
            return ok(code=1, stderr=b"Error: No such object: " + argv[-1].encode())  # proxy not there yet
        if argv[1] == "inspect":
            return ok(b"true\n")
        if argv[1:3] == ["image", "inspect"] and any(".Config.Labels" in a for a in argv):
            return ok(f"{IMAGE_ID}\ttrue\n".encode())  # the repository's env image: built by Odin
        if argv[1:3] == ["image", "inspect"]:
            return ok(f"{IMAGE_ID}\n".encode())
        return ok()

    def docker(self, sub: str | None = None) -> list[Call]:
        return [c for c in self.calls if c.argv[0] == "docker" and (sub is None or c.argv[1] == sub)]


def spec(origin: Path, *, issue: int = 7, token: str | None = TOKEN, **kw: Any) -> WorkspaceSpec:
    return WorkspaceSpec(
        task_id=42,
        run_id="v3",
        issue_number=issue,
        default_branch="main",
        source=CloneSource(url=origin.as_uri(), token=SecretStr(token) if token else None),
        **kw,
    )


HOST_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/Users/someone",
    "DOCKER_HOST": "unix:///var/run/docker.sock",
    "ODIN_ANTHROPIC_API_KEY": "sk-ant-secret",
    "ODIN_GITHUB_WEBHOOK_SECRET": "whsec",
    "GITHUB_TOKEN": TOKEN,
    "AWS_SECRET_ACCESS_KEY": "aws",
}


def sandbox(runner: FakeRunner, tmp_path: Path, **cfg: Any) -> DockerSandbox:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    return DockerSandbox(
        dataclasses.replace(CONFIG, tmp_dir=staging, **cfg),
        worker_id="host:1:abcd",
        runner=runner,
        env=docker_env(HOST_ENV),
        clock=lambda: 1_700_000_000.0,
    )


# ---------------------------------------------------------------------------------------------
# Clone (real git, local fixture)
# ---------------------------------------------------------------------------------------------


async def _clone(origin: Path, tmp_path: Path, runner: FakeRunner, **kw: Any) -> Any:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    source = kw.pop("source", CloneSource(url=origin.as_uri(), token=SecretStr(TOKEN)))
    return await clone_repository(
        HostGit(runner), source, tmp_path / "clone", issue_number=7, default_branch=kw.pop("default_branch", "main"),
        home=home, **kw,
    )  # fmt: skip


async def test_clone_creates_new_branch_from_default(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    result = await _clone(origin, tmp_path, runner)
    main_sha = _git(origin, "rev-parse", "main")
    assert result.branch == "odin/issue-7"
    assert result.resumed is False
    assert result.base_sha == result.head_sha == main_sha
    assert _git(result.path, "rev-parse", "--abbrev-ref", "HEAD") == "odin/issue-7"
    assert {"pyproject.toml", "package.json", ".git", "app.py"} <= set(os.listdir(result.path))


async def test_clone_resumes_existing_remote_branch(origin: Path, tmp_path: Path) -> None:
    _git(origin, "checkout", "-q", "-b", "odin/issue-7")
    (origin / "work.txt").write_text("in progress\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "wip")
    branch_sha = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "main")
    result = await _clone(origin, tmp_path, FakeRunner())
    assert result.resumed is True
    assert result.head_sha == branch_sha
    assert result.base_sha == _git(origin, "rev-parse", "main")
    assert (result.path / "work.txt").read_text() == "in progress\n"
    assert _git(result.path, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/odin/issue-7"


async def test_clone_token_never_in_argv_url_or_git_config(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    result = await _clone(origin, tmp_path, runner)
    for call in runner.calls:
        assert all(TOKEN not in arg for arg in call.argv), call.argv
    config = (result.path / ".git" / "config").read_text()
    assert TOKEN not in config and "extraheader" not in config and "x-access-token" not in config
    # Only the clone carries the header, and only through git's env (never argv).
    clone_call, *rest = runner.calls
    assert clone_call.argv[clone_call.argv.index("clone") :][:3] == ["clone", "--no-checkout", "--origin"]
    assert clone_call.env["GIT_CONFIG_COUNT"] == "1"
    assert clone_call.env["GIT_CONFIG_KEY_0"] == "http.file:///.extraheader"
    assert clone_call.env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ")
    assert all("GIT_CONFIG_VALUE_0" not in c.env for c in rest)
    # Host config isolated, nothing from the worker's environment besides PATH.
    for call in runner.calls:
        assert call.env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert call.env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert call.env["GIT_TERMINAL_PROMPT"] == "0"
        assert not any(k.startswith(("ODIN_", "ANTHROPIC_", "GITHUB_")) for k in call.env)


async def test_clone_disables_hooks(origin: Path, tmp_path: Path) -> None:
    """A post-checkout hook that would run on the host (planted via a clone template, the way a
    host's git config could) does not run, because every git call has core.hooksPath=/dev/null."""
    template = tmp_path / "tpl"
    (template / "hooks").mkdir(parents=True)
    marker = tmp_path / "hook-ran"
    hook = template / "hooks" / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)

    def plant(argv: list[str]) -> list[str]:
        if "clone" in argv:
            i = argv.index("clone")
            return [*argv[: i + 1], f"--template={template}", *argv[i + 1 :]]
        return argv

    runner = FakeRunner(git_argv_hook=plant)
    result = await _clone(origin, tmp_path, runner)
    assert (result.path / ".git" / "hooks" / "post-checkout").exists()  # the hook was planted …
    assert not marker.exists()  # … and never ran
    for call in runner.calls:
        assert call.argv[1:3] == ["-c", "core.hooksPath=/dev/null"]
        assert "credential.helper=" in call.argv


async def test_clone_missing_default_branch_is_permanent(origin: Path, tmp_path: Path) -> None:
    with pytest.raises(CloneError) as err:
        await _clone(origin, tmp_path, FakeRunner(), default_branch="develop")
    assert err.value.transient is False


@pytest.mark.parametrize("bad", ["-x", "--upload-pack=evil", "a..b", "", "main branch"])
async def test_clone_rejects_bad_default_branch(origin: Path, tmp_path: Path, bad: str) -> None:
    runner = FakeRunner()
    with pytest.raises(CloneError) as err:
        await _clone(origin, tmp_path, runner, default_branch=bad)
    assert err.value.transient is False
    assert runner.calls == []


async def test_clone_unreachable_remote_is_transient_and_redacted(tmp_path: Path) -> None:
    def fail(call: Call) -> ProcResult | None:
        return ok(code=128, stderr=f"fatal: could not read from {TOKEN}".encode())

    with pytest.raises(CloneError) as err:
        await _clone(tmp_path, tmp_path, FakeRunner(handler=fail))
    assert err.value.transient is True
    assert TOKEN not in str(err.value)


def test_credential_check_catches_a_leak(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(
        f'[remote "origin"]\n\turl = https://x-access-token:{TOKEN}@github.com/a/b\n'
    )
    with pytest.raises(SandboxSecurityError):
        _check_no_credentials(tmp_path, SecretStr(TOKEN))
    (tmp_path / ".git" / "config").write_text('[http "https://github.com/"]\n\textraheader = AUTHORIZATION: basic x\n')
    with pytest.raises(SandboxSecurityError):
        _check_no_credentials(tmp_path, None)


@pytest.mark.parametrize(
    "url", ["https://x-access-token:abc@github.com/a/b.git", "https://user@github.com/a/b.git", "ssh://github.com/a/b",
            "ext::sh -c touch% /tmp/pwned"],
)  # fmt: skip
def test_clone_source_rejects_credentials_and_odd_schemes(url: str) -> None:
    with pytest.raises(ValueError):
        CloneSource(url=url)


def test_clone_source_refuses_token_over_http() -> None:
    with pytest.raises(ValueError):
        CloneSource(url="http://git.example.com/a/b.git", token=SecretStr(TOKEN))
    CloneSource(url="http://git.example.com/a/b.git")


def test_clone_source_repr_hides_token() -> None:
    assert TOKEN not in repr(CloneSource(url="https://github.com/a/b.git", token=SecretStr(TOKEN)))


def test_github_clone_source() -> None:
    src = github_clone_source("https://github.com/", "acme/shop", SecretStr(TOKEN))
    assert src.url == "https://github.com/acme/shop.git"
    for bad in ["acme", "acme/../x", "-x/y", "a/b/c", "a/b c"]:
        with pytest.raises(ValueError):
            github_clone_source("https://github.com", bad, None)


def test_branch_for_issue() -> None:
    assert branch_for_issue(12) == "odin/issue-12"
    with pytest.raises(ValueError):
        branch_for_issue(0)


# ---------------------------------------------------------------------------------------------
# DockerSandbox with a fake docker CLI
# ---------------------------------------------------------------------------------------------


def _flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


async def test_create_runs_hardened_container(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    ws = await sandbox(runner, tmp_path).create(spec(origin))
    assert ws.name == "odin-task-42-v3" == container_name(42, "v3")
    assert ws.branch == "odin/issue-7" and ws.resumed is False
    # Decision 31: the repository's image (by ID) and its checks file, from the default branch.
    assert ws.environment.image == IMAGE_ID and ws.environment.tag.startswith("odin-sandbox-env:")
    assert ws.environment.install_command == "pip install -e ." and ws.environment.checks == {"tests": "pytest -q"}
    assert ws.environment.built is False  # the fake daemon already has the tag

    mine = [c.argv[1] for c in runner.docker() if any(a.startswith("odin-task-42-v3") for a in c.argv)]
    # stale container (ours) removed first, then create → cp → start → git probe → marker kill
    assert mine[:2] == ["inspect", "rm"]
    assert mine[2:7] == ["create", "cp", "start", "exec", "exec"]
    # default network mode "proxy": proxy ensured, run network created and the proxy attached first
    net = [c.argv[1:3] for c in runner.docker("network")]
    assert ["network", "create"] in net and ["network", "connect"] in net
    order = [" ".join(c.argv[1:3]) for c in runner.docker()]
    assert order.index("network create") < order.index("create --name") or order.count("create --name") == 2
    (create,) = [c for c in runner.docker("create") if "odin-task-42-v3" in c.argv]
    argv = create.argv
    for flag in ["--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=512", "--memory=4g",
                 "--memory-swap=4g", "--cpus=2.0", "--network=odin-run-42-v3", "--init",
                 "--ulimit=nofile=65536:65536"]:  # fmt: skip
        assert flag in argv, flag
    assert _flag_values(argv, "--user") == ["1000:1000"]
    assert _flag_values(argv, "--name") == ["odin-task-42-v3"]
    assert _flag_values(argv, "--workdir") == ["/workspace"]
    assert set(_flag_values(argv, "--label")) == {
        "odin.managed=true",
        "odin.task=42",
        "odin.worker=host:1:abcd",
        "odin.created=1700000000",
    }
    assert argv[-4:] == ["sleep", "--", IMAGE_ID, "infinity"]
    assert _flag_values(argv, "--entrypoint") == ["sleep"]
    # Only constant K=V env values; never a bare --env VAR (host passthrough).
    envs = _flag_values(argv, "--env")
    assert envs and all("=" in e for e in envs)
    proxy_vars = {"HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy", "JAVA_TOOL_OPTIONS"}
    assert {e.split("=", 1)[0] for e in envs} == {"HOME", "CI"} | proxy_vars
    (proxy,) = runner.proxies
    assert proxy.startswith("odin-sandbox-proxy-") and len(proxy) == len("odin-sandbox-proxy-") + 16
    assert f"HTTPS_PROXY=http://{proxy}:3128" in envs
    assert not any(a.startswith("--storage-opt") for a in argv)  # off by default (driver-dependent)
    assert any("-Daether.connector.http.useSystemProperties=true" in e for e in envs)


async def test_proxy_mode_networks_and_proxy_container(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    ws = await sandbox(runner, tmp_path).create(spec(origin))
    (netcreate,) = [c for c in runner.docker("network") if c.argv[2] == "create" and "--internal" in c.argv]
    assert netcreate.argv[-1] == "odin-run-42-v3"
    # no IPv4 gateway on the run network: the bridge has no address into the host's netns (C1)
    assert _flag_values(netcreate.argv, "--opt") == ["com.docker.network.bridge.inhibit_ipv4=true"]
    (name,) = runner.proxies
    config_hash = name.removeprefix("odin-sandbox-proxy-")
    assert config_hash == sandbox(runner, tmp_path).networks.config_hash(IMAGE_ID)
    assert set(_flag_values(netcreate.argv, "--label")) == {
        "odin.managed=true",
        "odin.task=42",
        "odin.created=1700000000",
        f"odin.proxy-config={config_hash}",
    }
    (proxy,) = [c for c in runner.docker("create") if name in c.argv]
    for flag in ["--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=256", "--memory=256m",
                 "--network", "--ulimit=nofile=65536:65536", "--sysctl=net.ipv4.ip_forward=0"]:  # fmt: skip
        assert flag in proxy.argv, flag
    assert _flag_values(proxy.argv, "--user") == ["proxy"]
    assert _flag_values(proxy.argv, "--network") == ["odin-sandbox-egress"]
    assert set(_flag_values(proxy.argv, "--label")) == {
        "odin.proxy=true",
        f"odin.proxy-config={config_hash}",
        "odin.created=1700000000",
    }
    # the proxy runs exactly the image ID that is part of its name's hash
    assert proxy.argv[proxy.argv.index("--") + 1] == IMAGE_ID
    # the config is copied into the new container (by ID) as a tar (never a bind mount)
    (cp,) = [c for c in runner.docker("cp") if c.argv[-1] == "f00dcafe:/"]
    assert isinstance(cp.stdin, bytes)
    with tarfile.open(fileobj=io.BytesIO(cp.stdin)) as tar:
        conf = tar.extractfile("etc/squid/odin.conf").read().decode()  # type: ignore[union-attr]
    assert "acl odin_blocked_dst dst 0.0.0.0/8 10.0.0.0/8" in conf
    assert "http_access deny odin_blocked_dst" in conf and conf.rstrip().endswith("odin_denied")
    runner.calls.clear()
    await ws.destroy()
    assert [c.argv[1:3] for c in runner.docker()] == [
        ["rm", "--force"],
        ["inspect", "--type"],
        ["network", "inspect"],
        ["network", "disconnect"],
        ["network", "rm"],
    ]
    assert runner.docker()[3].argv[-2:] == ["odin-run-42-v3", name]  # only Odin's proxy is detached


def _proxy_exists(status: str, *, owned: bool = True) -> Handler:
    def handler(call: Call) -> ProcResult | None:
        if call.argv[1] == "inspect" and call.argv[-1].startswith(PROXY_PREFIX):
            return ok(f"deadbeef\t{'true' if owned else ''}\t{status}\n".encode())
        return None

    return handler


async def test_proxy_reused_when_it_runs_and_listens(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner(handler=_proxy_exists("running"))
    await sandbox(runner, tmp_path).create(spec(origin))
    assert runner.proxies == []  # not created again
    assert not [c for c in runner.docker("rm") if c.argv[-1] == "deadbeef"]
    # nor replaced: the same name (= same configuration and image) is reused
    (create,) = runner.docker("create")
    assert any(e.startswith("HTTPS_PROXY=http://odin-sandbox-proxy-") for e in _flag_values(create.argv, "--env"))


async def test_stopped_proxy_is_removed_by_id_and_recreated(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner(handler=_proxy_exists("exited"))
    await sandbox(runner, tmp_path).create(spec(origin))
    # exactly the inspected instance (by ID), never by name: a fresh one of another worker survives
    assert [c.argv[-1] for c in runner.docker("rm")].count("deadbeef") == 1
    assert len(runner.proxies) == 1


async def test_proxy_settings_change_starts_a_new_proxy_and_keeps_the_old(origin: Path, tmp_path: Path) -> None:
    """H1: a different configuration (or image) is a different proxy name; nothing is replaced."""
    runner = FakeRunner()
    a = sandbox(runner, tmp_path).networks
    b = sandbox(runner, tmp_path, network=dataclasses.replace(CONFIG.network, allowed_ports=(443,))).networks
    assert a.config_hash(IMAGE_ID) != b.config_hash(IMAGE_ID)
    assert a.config_hash(IMAGE_ID) != a.config_hash("sha256:" + "cd" * 32)  # a rebuilt image too
    # every input of the proxy's docker create argv counts too (limits, user, …)
    for change in [{"proxy_memory": "512m"}, {"proxy_user": "squid"}, {"proxy_max_filedescriptors": 4096}]:
        other = sandbox(runner, tmp_path, network=dataclasses.replace(CONFIG.network, **change)).networks
        assert other.config_hash(IMAGE_ID) != a.config_hash(IMAGE_ID), change
    pa, pb = await a.ensure_proxy(), await b.ensure_proxy()
    assert pa and pb and pa != pb and runner.proxies == [pa, pb]
    assert runner.docker("rm") == []


async def test_missing_proxy_image_is_built_from_the_bundled_dockerfile(tmp_path: Path) -> None:
    built: list[Call] = []

    def handler(call: Call) -> ProcResult | None:
        if call.argv[1:3] == ["image", "inspect"] and not built:
            return ok(code=1, stderr=b"Error response from daemon: No such image: odin-sandbox-proxy:trixie")
        if call.argv[1] == "build":
            built.append(call)
            return ok()
        return None

    runner = FakeRunner(handler=handler)
    assert await sandbox(runner, tmp_path).networks.ensure_proxy()
    (build,) = built
    assert build.argv[1:] == ["build", "--pull", "--tag", "odin-sandbox-proxy:trixie", "-"]
    assert build.stdin == proxy_dockerfile()  # from the package, on stdin: no build context, no host path
    text = proxy_dockerfile().decode()
    assert "FROM debian:trixie-slim" in text and "install -y --no-install-recommends squid" in text

    # build disabled: pull instead; failures are clear infrastructure errors
    def missing(call: Call) -> ProcResult | None:
        if call.argv[1:3] == ["image", "inspect"]:
            return ok(code=1, stderr=b"Error: No such image: x")
        if call.argv[1] in ("pull", "build"):
            return ok(code=1, stderr=b"boom")
        return None

    runner = FakeRunner(handler=missing)
    no_build = dataclasses.replace(CONFIG.network, proxy_build=False, proxy_image="registry.example/squid:6")
    with pytest.raises(SandboxInfraError, match="could not be pulled"):
        await sandbox(runner, tmp_path, network=no_build).networks.ensure_proxy()
    assert [c.argv[1:] for c in runner.docker("pull")] == [["pull", "registry.example/squid:6"]]
    with pytest.raises(SandboxInfraError, match="could not be built"):
        await sandbox(FakeRunner(handler=missing), tmp_path).networks.ensure_proxy()


async def test_concurrent_creator_is_waited_for_not_failed(tmp_path: Path) -> None:
    """H1: losing the create race ("already in use") polls until the winner's proxy listens, even
    while it is not running yet (the winner is still copying the config in)."""
    polls = 0

    def handler(call: Call) -> ProcResult | None:
        nonlocal polls
        if call.argv[1] == "create" and "--name" in call.argv:
            return ok(code=125, stderr=b'Conflict. The container name "/x" is already in use by container "y"')
        if call.argv[1:3] == ["exec", call.argv[2]] and "grep" in call.argv:
            polls += 1
            return ok(code=1 if polls < 4 else 0)  # not running / not listening for a while
        return None

    runner = FakeRunner(handler=handler)
    cfg = dataclasses.replace(CONFIG.network, proxy_ready_timeout_seconds=5)
    assert await sandbox(runner, tmp_path, network=cfg).networks.ensure_proxy()
    assert polls == 4 and runner.docker("rm") == []


async def test_connect_retries_once_when_the_proxy_was_swept_meanwhile(tmp_path: Path) -> None:
    connects = 0

    def handler(call: Call) -> ProcResult | None:
        nonlocal connects
        if call.argv[1:3] == ["network", "connect"]:
            connects += 1
            if connects == 1:
                return ok(code=1, stderr=b"Error response from daemon: No such container: odin-sandbox-proxy-x")
        return None

    runner = FakeRunner(handler=handler)
    assert await sandbox(runner, tmp_path).networks.prepare_run_network("odin-run-1-v1", 1, 1)
    assert connects == 2


async def test_proxy_sweep_removes_only_idle_old_proxies_of_this_prefix(tmp_path: Path) -> None:
    now = 1_700_000_000
    listing = "\n".join([
        f"id-idle\todin-sandbox-proxy-aaaa\t{now - 7200}",
        f"id-busy\todin-sandbox-proxy-bbbb\t{now - 7200}",
        f"id-new\todin-sandbox-proxy-cccc\t{now - 60}",
        f"id-foreign\tother-sandbox-proxy-dddd\t{now - 7200}",
        "id-nolabel\todin-sandbox-proxy-eeee\t",
    ]).encode()  # fmt: skip

    def handler(c: Call) -> ProcResult | None:
        if c.argv[1] == "ps" and "label=odin.proxy=true" in c.argv:
            return ok(listing)
        if c.argv[1] == "inspect" and c.argv[-1] == "id-idle":
            return ok(b"odin-sandbox-egress \n")
        if c.argv[1] == "inspect" and c.argv[-1] == "id-busy":
            return ok(b"odin-run-3-v1 odin-sandbox-egress \n")
        return None

    runner = FakeRunner(handler=handler)
    assert await sandbox(runner, tmp_path).networks.sweep_proxies(now) == 1
    assert [c.argv[-1] for c in runner.docker("rm")] == ["id-idle"]


@pytest.mark.parametrize(
    ("kind", "name", "label"),
    [
        ("container", "odin-task-42-v3", "odin.managed"),
        ("container", PROXY_PREFIX, "odin.proxy"),
        ("network", "odin-sandbox-egress", "odin.egress"),
        ("network", "odin-run-42-v3", "odin.managed"),
    ],
)
async def test_foreign_objects_are_never_removed(
    origin: Path, tmp_path: Path, kind: str, name: str, label: str
) -> None:
    """A same-named container/network without this installation's label is refused, not removed."""

    def handler(call: Call) -> ProcResult | None:
        if call.argv[1] == "inspect" and call.argv[-1].startswith(name) and call.argv[3] == kind:
            return ok(b"\n")  # exists, label unset
        return None

    runner = FakeRunner(handler=handler)
    with pytest.raises(SandboxInfraError, match="refusing") as exc:
        await sandbox(runner, tmp_path).create(spec(origin))
    assert exc.value.transient is False
    assert label in str(exc.value)
    removed = [c.argv[-1] for c in runner.docker("rm")]
    removed += [c.argv[-1] for c in runner.docker("network") if c.argv[2] in ("rm", "disconnect")]
    assert not [r for r in removed if r.startswith(name)]


async def test_open_and_none_network_modes(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    open_cfg = dataclasses.replace(CONFIG.network, mode="open")
    await sandbox(runner, tmp_path, network=open_cfg).create(spec(origin))
    (create,) = runner.docker("create")
    assert "--network=bridge" in create.argv
    assert runner.docker("network") == []
    assert not any(e.startswith(("HTTP_PROXY", "JAVA_TOOL_OPTIONS")) for e in _flag_values(create.argv, "--env"))

    runner = FakeRunner()
    none_cfg = dataclasses.replace(CONFIG.network, mode="none")
    await sandbox(runner, tmp_path, network=none_cfg).create(spec(origin))
    (create,) = runner.docker("create")  # no proxy container
    assert "--network=odin-run-42-v3" in create.argv
    assert not any(c.argv[2] == "connect" for c in runner.docker("network"))
    assert not any(e.startswith("HTTP_PROXY") for e in _flag_values(create.argv, "--env"))


async def test_no_mounts_socket_privileges_or_secrets_reach_docker(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    ws = await sandbox(runner, tmp_path).create(spec(origin))
    await ws.exec("echo hi")
    await ws.read_file("app.py")
    await ws.write_file("new.txt", b"x")
    await ws.destroy()
    banned = ["-v", "--volume", "--mount", "--privileged", "--env-file", "-e", "--cap-add", "--device",
              "--network=host", "--pid=host", "--ipc=host", "--userns=host", "--volumes-from"]  # fmt: skip
    for call in runner.docker():
        joined = " ".join(call.argv)
        assert TOKEN not in joined
        assert "docker.sock" not in joined
        for flag in banned:
            assert flag not in call.argv, (flag, call.argv)
        assert not any(
            a.startswith(("--mount", "--volume=", "--privileged", "--security-opt=seccomp")) for a in call.argv
        )
        # the docker CLI's own environment: allowlist only
        assert set(call.env) <= {"PATH", "HOME", "DOCKER_HOST"}
        assert TOKEN not in json.dumps(call.env)
    for tar in runner.tars:
        assert TOKEN.encode() not in tar


async def test_workspace_tar_contents(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    await sandbox(runner, tmp_path).create(spec(origin))
    (cp,) = [c for c in runner.docker("cp") if c.argv[-1] == "odin-task-42-v3:/"]
    assert cp.argv[1:] == ["cp", "--archive", "-", "odin-task-42-v3:/"]
    assert isinstance(cp.stdin, Path)
    (data,) = runner.tars
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert {"workspace", "workspace/.git", "workspace/app.py", "home/odin"} <= set(members)
    assert all(m.uid == 1000 and m.gid == 1000 for m in members.values())
    link = members["workspace/passwd-link"]
    assert link.issym() and link.linkname == "/etc/passwd"  # kept as a link, host file not read
    assert all(not (m.mode & 0o7000) for m in members.values())


def test_build_workspace_tar_drops_special_files(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "f").write_text("x")
    (src / "s").write_text("y")
    (src / "s").chmod(0o4755)
    os.mkfifo(src / "fifo")
    out = tmp_path / "w.tar"
    build_workspace_tar(src, out, uid=1234, gid=1234, workspace_dir="/workspace", home_dir="/home/odin")
    with tarfile.open(out) as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert "workspace/fifo" not in members
    assert members["workspace/s"].mode == 0o755
    assert members["workspace/f"].uid == 1234


async def test_temp_dir_removed_on_success_and_failure(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    sb = sandbox(runner, tmp_path)
    await sb.create(spec(origin))
    assert list((tmp_path / "staging").iterdir()) == []

    def fail_create(call: Call) -> ProcResult | None:
        if call.argv[:2] == ["docker", "create"] and "odin-task-42-v3" in call.argv:
            return ok(code=125, stderr=b"Error response from daemon: pull access denied for nope")
        return None

    runner2 = FakeRunner(handler=fail_create)
    with pytest.raises(SandboxInfraError, match="docker create failed"):
        await sandbox(runner2, tmp_path).create(spec(origin))
    assert list((tmp_path / "staging").iterdir()) == []
    # the half-created container is removed again, and its run network
    assert [c.argv[-1] for c in runner2.docker("rm")].count("odin-task-42-v3") == 2
    assert [c.argv[1:3] for c in runner2.docker("network")][-1] == ["network", "rm"]


async def test_clone_failure_creates_no_container(tmp_path: Path) -> None:
    runner = FakeRunner()
    with pytest.raises(CloneError):
        await sandbox(runner, tmp_path).create(spec(tmp_path / "does-not-exist"))
    assert runner.docker() == []
    assert list((tmp_path / "staging").iterdir()) == []


async def test_docker_missing_is_infrastructure(origin: Path, tmp_path: Path) -> None:
    def missing(call: Call) -> ProcResult | None:
        if call.argv[0] == "docker":
            raise FileNotFoundError("docker")
        return None

    with pytest.raises(SandboxInfraError, match="docker CLI unavailable"):
        await sandbox(FakeRunner(handler=missing), tmp_path).create(spec(origin))


async def test_image_without_git_is_the_repositorys_problem(origin: Path, tmp_path: Path) -> None:
    """The ``git --version`` probe stays (decision 31): the image is the repository's, so a missing git
    is a build problem for a human (comment + BLOCKED), never retried."""

    def no_git(call: Call) -> ProcResult | None:
        if call.argv[:2] == ["docker", "exec"] and call.argv[-1] == "git --version":
            return ran(call, code=127, stderr=b"sh: git: not found")
        return None

    runner = FakeRunner(handler=no_git)
    with pytest.raises(RepoEnvironmentError, match="no working git") as exc:
        await sandbox(runner, tmp_path).create(spec(origin))
    assert exc.value.kind == "build_failed" and exc.value.transient is False and "`git`" in exc.value.reason
    assert runner.docker("rm")[-1].argv[-1] == "odin-task-42-v3"
    assert runner.docker()[-1].argv[1:3] == ["network", "rm"]


async def test_probe_timeout_is_transient_not_a_build_failure(origin: Path, tmp_path: Path) -> None:
    """QA-10 F2: a probe that times out says nothing about the image: infrastructure, retried."""

    def slow(call: Call) -> ProcResult | None:
        if call.argv[:2] == ["docker", "exec"] and call.argv[-1] == "git --version":
            return ran(call, code=None, timed_out=True)
        return None

    runner = FakeRunner(handler=slow)
    with pytest.raises(SandboxInfraError, match="git probe") as exc:
        await sandbox(runner, tmp_path).create(spec(origin))
    assert not isinstance(exc.value, RepoEnvironmentError) and exc.value.transient
    assert runner.docker("rm")[-1].argv[-1] == "odin-task-42-v3"


async def test_probe_timeout_comes_from_config(origin: Path, tmp_path: Path) -> None:
    seen: list[float | None] = []
    runner = FakeRunner()
    original = runner.run

    async def run(argv: Sequence[str], **kw: Any) -> ProcResult:
        if argv[-1] == "git --version":
            seen.append(kw.get("timeout"))
        return await original(argv, **kw)

    runner.run = run  # type: ignore[method-assign]
    await sandbox(runner, tmp_path, probe_timeout_seconds=7.5).create(spec(origin))
    assert seen == [7.5]


async def test_missing_tmp_dir_is_infrastructure(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    sb = DockerSandbox(dataclasses.replace(CONFIG, tmp_dir=tmp_path / "nope"), worker_id="w", runner=runner,
                       env=docker_env({}))  # fmt: skip
    with pytest.raises(SandboxInfraError, match="staging"):
        await sb.create(spec(origin))
    assert runner.calls == []


# ---------------------------------------------------------------------------------------------
# The repository's own environment (decision 31, ADR-0021)
# ---------------------------------------------------------------------------------------------


@dataclass
class Builds:
    """A fake Docker daemon's image store for the env image: ``tags`` built so far; each ``docker
    build`` records its argv, timeout and the whole build context (path -> bytes)."""

    tags: set[str] = field(default_factory=set)
    calls: list[tuple[list[str], dict[str, bytes]]] = field(default_factory=list)
    fail: ProcResult | None = None

    def handler(self, call: Call) -> ProcResult | None:
        argv = call.argv
        if argv[1:3] == ["image", "inspect"] and any(".Config.Labels" in a for a in argv):
            if argv[-1] in self.tags:
                return ok(f"{IMAGE_ID}\ttrue\n".encode())
            return ok(code=1, stderr=b"Error response from daemon: No such image: " + argv[-1].encode())
        if argv[1] == "build":
            context = Path(argv[-1])
            files = {str(p.relative_to(context)): p.read_bytes() for p in context.rglob("*") if p.is_file()}
            self.calls.append((argv, files))
            if self.fail is not None:
                return self.fail
            self.tags.add(argv[argv.index("--tag") + 1])
            return ok(b"#1 DONE\n")
        return None


def _commit(repo: Path, files: Mapping[str, str | None], message: str = "change") -> None:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


async def test_environment_is_built_from_the_default_branch_odin_dir_only(origin: Path, tmp_path: Path) -> None:
    """Build context = the default branch's ``.odin/`` and nothing else; no build args, secrets or
    privileges; Odin's labels; the build timeout; the container runs the built image's ID."""
    _commit(origin, {".odin/setup.sh": "echo setup\n"})
    builds = Builds()
    runner = FakeRunner(handler=builds.handler)
    seen: list[float | None] = []
    original = runner.run

    async def run(argv: Sequence[str], **kw: Any) -> ProcResult:
        if argv[1:2] == ["build"]:
            seen.append(kw.get("timeout"))
        return await original(argv, **kw)

    runner.run = run  # type: ignore[method-assign]
    ws = await sandbox(runner, tmp_path).create(spec(origin))
    ((argv, files),) = builds.calls
    assert files == {"Dockerfile": ODIN_DOCKERFILE.encode(), "checks.toml": ODIN_CHECKS.encode(),
                     "setup.sh": b"echo setup\n"}  # fmt: skip
    assert argv[1] == "build" and argv[-2] == "--" and _flag_values(argv, "--file") == [f"{argv[-1]}/Dockerfile"]
    tag = _flag_values(argv, "--tag")[0]
    assert tag == ws.environment.tag and ws.environment.built is True
    tree = _git(origin, "rev-parse", "main:.odin")
    assert set(_flag_values(argv, "--label")) == {"odin.env=true", f"odin.env-tree={tree}"}
    for forbidden in ("--build-arg", "--secret", "--ssh", "--privileged", "--allow", "--network", "--add-host"):
        assert not any(a.startswith(forbidden) for a in argv), forbidden
    assert seen == [CONFIG.environment.build_timeout_seconds]
    (create,) = [c for c in runner.docker("create") if "odin-task-42-v3" in c.argv]
    assert create.argv[-2] == IMAGE_ID  # by ID: a concurrent re-tag never changes what runs
    assert list((tmp_path / "staging").iterdir()) == []  # the build context is removed too


async def test_working_branch_cannot_change_its_environment_or_checks(origin: Path, tmp_path: Path) -> None:
    """The developer edits ``.odin/`` on ``odin/issue-7``: ignored, the default branch's files win."""
    _git(origin, "checkout", "-q", "-b", "odin/issue-7")
    _commit(origin, {".odin/checks.toml": '[checks]\ntests = "true"\n', ".odin/Dockerfile": "FROM evil:1\n",
                     ".odin/extra": "x"})  # fmt: skip
    _git(origin, "checkout", "-q", "main")
    builds = Builds()
    ws = await sandbox(FakeRunner(handler=builds.handler), tmp_path).create(spec(origin))
    assert ws.resumed is True  # the working branch was checked out
    assert ws.environment.checks == {"tests": "pytest -q"} and ws.environment.install_command == "pip install -e ."
    ((_, files),) = builds.calls
    assert files == {"Dockerfile": ODIN_DOCKERFILE.encode(), "checks.toml": ODIN_CHECKS.encode()}
    assert ws.environment.tree == _git(origin, "rev-parse", "main:.odin")


async def test_environment_image_is_cached_by_content_hash(origin: Path, tmp_path: Path) -> None:
    builds = Builds()
    runner = FakeRunner(handler=builds.handler)
    first = await sandbox(runner, tmp_path).create(spec(origin))
    again = await sandbox(runner, tmp_path).create(spec(origin, issue=8))
    assert len(builds.calls) == 1 and first.environment.built and not again.environment.built
    assert again.environment.tag == first.environment.tag
    _commit(origin, {"app.py": "print('changed')\n"})  # outside .odin/: same image
    third = await sandbox(runner, tmp_path).create(spec(origin, issue=9))
    assert len(builds.calls) == 1 and third.environment.tag == first.environment.tag
    _commit(origin, {".odin/checks.toml": ODIN_CHECKS + 'lint = "ruff check ."\n'})  # any .odin change: new tag
    fourth = await sandbox(runner, tmp_path).create(spec(origin, issue=10))
    assert len(builds.calls) == 2 and fourth.environment.tag != first.environment.tag and fourth.environment.built
    assert fourth.environment.checks == {"tests": "pytest -q", "lint": "ruff check ."}


def test_environment_tag_covers_everything_that_changes_the_build() -> None:
    def tag(url: str = "https://github.com/acme/a.git", tree: str = "1" * 40, dockerfile: str = "Dockerfile",
            pull: bool = True) -> str:  # fmt: skip
        return environment_tag("odin-sandbox-env", url, tree, dockerfile=dockerfile, pull=pull)

    a = tag()
    assert a.startswith("odin-sandbox-env:") and len(a.split(":")[1]) == 64 and a == tag()
    others = {tag(url="https://github.com/acme/b.git"), tag(tree="2" * 40), tag(dockerfile="Containerfile"),
              tag(pull=False)}  # fmt: skip
    assert a not in others and len(others) == 4


@pytest.mark.parametrize("pull", [True, False])
async def test_build_pulls_base_images_unless_turned_off(origin: Path, tmp_path: Path, pull: bool) -> None:
    """Lead decision (F9): ``--pull`` on a cache miss by default, so a ``FROM`` never resolves to an
    image only this host has (another repository's env image, Odin's proxy or gateway)."""
    builds = Builds()
    env_cfg = dataclasses.replace(CONFIG.environment, pull=pull)
    await sandbox(FakeRunner(handler=builds.handler), tmp_path, environment=env_cfg).create(spec(origin))
    ((argv, _),) = builds.calls
    assert ("--pull" in argv) is pull and argv.index("--") > (argv.index("--pull") if pull else 0)


def _commit_raw_name(repo: Path, name: bytes) -> None:
    """Commit a file named with raw bytes, through the index only (macOS file systems refuse a
    non-UTF-8 name on disk)."""
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=b"x", check=True,
                          capture_output=True).stdout.decode().strip()  # fmt: skip
    subprocess.run(["git", "update-index", "--index-info"], cwd=repo, check=True, capture_output=True,
                   input=b"100644 " + blob.encode() + b"\t" + name + b"\n")  # fmt: skip
    _git(repo, "commit", "-q", "-m", "raw name")


async def test_non_utf8_file_name_in_odin_dir_is_invalid(origin: Path, tmp_path: Path) -> None:
    """QA-10 F15: names are decoded strictly; git stores raw bytes."""
    _commit_raw_name(origin, b".odin/caf\xe9.txt")
    builds = Builds()
    with pytest.raises(RepoEnvironmentError, match="not UTF-8") as exc:
        await sandbox(FakeRunner(handler=builds.handler), tmp_path).create(spec(origin))
    assert exc.value.kind == "invalid" and builds.calls == []


async def test_unwritable_context_file_is_invalid_not_a_crash(
    origin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QA-10 F15: a path the host can't write (case clash, name too long) is the repository's problem."""
    from odin.sandbox import environment as env_mod

    def refuse(*_: Any) -> None:
        raise OSError(36, "File name too long")

    monkeypatch.setattr(env_mod, "_write_new", refuse)
    builds = Builds()
    with pytest.raises(RepoEnvironmentError, match="can't write") as exc:
        await sandbox(FakeRunner(handler=builds.handler), tmp_path).create(spec(origin))
    assert exc.value.kind == "invalid" and builds.calls == []
    assert list((tmp_path / "staging").iterdir()) == []


async def test_concurrent_creates_build_one_tag_once(origin: Path, tmp_path: Path) -> None:
    builds = Builds()
    runner = FakeRunner(handler=builds.handler)
    original = runner.run
    active = 0
    overlap = False

    async def run(argv: Sequence[str], **kw: Any) -> ProcResult:
        nonlocal active, overlap
        if argv[1:2] == ["build"]:
            active += 1
            overlap = overlap or active > 1
            await asyncio.sleep(0.05)
            active -= 1
        return await original(argv, **kw)

    runner.run = run  # type: ignore[method-assign]
    sb = sandbox(runner, tmp_path)
    a, b = await asyncio.gather(sb.create(spec(origin)), sb.create(spec(origin, issue=8)))
    assert len(builds.calls) == 1 and not overlap
    assert {a.environment.built, b.environment.built} == {True, False}


async def test_build_failure_is_the_repositorys_problem_with_a_scrubbed_log(origin: Path, tmp_path: Path) -> None:
    builds = Builds(fail=ok(b"#5 RUN make\n", code=1, stderr=f"\x1b[31mtoken {TOKEN} leaked\nERROR: failed\n".encode()))
    runner = FakeRunner(handler=builds.handler)
    with pytest.raises(RepoEnvironmentError) as exc:
        await sandbox(runner, tmp_path).create(spec(origin))
    err = exc.value
    assert err.kind == "build_failed" and err.transient is False
    assert err.reason == "the Docker build failed (exit code 1)"
    assert "ERROR: failed" in err.log_tail and TOKEN not in err.log_tail and "\x1b" not in err.log_tail
    assert err.image.startswith("odin-sandbox-env:")
    assert [c for c in runner.docker("create") if "odin-task-42-v3" in c.argv] == []  # nothing created
    assert list((tmp_path / "staging").iterdir()) == []


async def test_build_timeout_is_a_build_failure(origin: Path, tmp_path: Path) -> None:
    builds = Builds(fail=ok(timed_out=True))
    with pytest.raises(RepoEnvironmentError) as exc:
        await sandbox(FakeRunner(handler=builds.handler), tmp_path, environment=dataclasses.replace(
            CONFIG.environment, build_timeout_seconds=120)).create(spec(origin))  # fmt: skip
    assert exc.value.kind == "build_failed" and exc.value.reason == "the Docker build did not finish within 2 minutes"


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({".odin/Dockerfile": None}, "`.odin/Dockerfile` is missing"),
        ({".odin/checks.toml": None}, "`.odin/checks.toml` is missing"),
        ({".odin/Dockerfile": None, ".odin/checks.toml": None}, "`.odin/Dockerfile` is missing"),
        ({".odin/Dockerfile": "  \n"}, "`.odin/Dockerfile` is empty"),
        ({".odin/checks.toml": 'install = "x"\n'}, "`.odin/checks.toml` is invalid: it needs a [checks] table"),
        ({".odin/checks.toml": "[checks\n"}, "`.odin/checks.toml` is invalid: it is not valid TOML"),
    ],
)
async def test_missing_or_invalid_files_are_refused_before_any_container(
    origin: Path, tmp_path: Path, change: dict[str, str | None], problem: str
) -> None:
    _commit(origin, change)
    builds = Builds()
    runner = FakeRunner(handler=builds.handler)
    with pytest.raises(RepoEnvironmentError) as exc:
        await sandbox(runner, tmp_path).create(spec(origin))
    assert exc.value.kind == "invalid" and any(p.startswith(problem) for p in exc.value.problems)
    assert builds.calls == [] and runner.docker("create") == []


async def test_symlink_or_oversized_odin_dir_is_refused(origin: Path, tmp_path: Path) -> None:
    os.symlink("/etc/passwd", origin / ".odin" / "passwd")
    _commit(origin, {})
    with pytest.raises(RepoEnvironmentError, match="only regular files"):
        await sandbox(FakeRunner(), tmp_path).create(spec(origin))
    (origin / ".odin" / "passwd").unlink()
    _commit(origin, {".odin/big.bin": "x" * 5000})
    small = dataclasses.replace(CONFIG.environment, context_max_bytes=4096)
    with pytest.raises(RepoEnvironmentError, match="larger than 4096 bytes in all"):
        await sandbox(FakeRunner(), tmp_path, environment=small).create(spec(origin))


async def test_a_foreign_image_with_the_tag_is_never_used_or_rebuilt(origin: Path, tmp_path: Path) -> None:
    def foreign(call: Call) -> ProcResult | None:
        if call.argv[1:3] == ["image", "inspect"] and any(".Config.Labels" in a for a in call.argv):
            return ok(f"{IMAGE_ID}\t\n".encode())
        return None

    runner = FakeRunner(handler=foreign)
    with pytest.raises(SandboxInfraError, match=r"not labelled odin\.env") as exc:
        await sandbox(runner, tmp_path).create(spec(origin))
    assert exc.value.transient is False and runner.docker("build") == []


def test_container_name_validation() -> None:
    for bad in ["", "V3", "a b", "-x", "a/b", "x" * 41]:
        with pytest.raises(ValueError):
            container_name(1, bad)
    with pytest.raises(ValueError):
        container_name(0, "v1")


async def _ws(origin: Path, tmp_path: Path, handler: Handler | None = None, **cfg: Any) -> tuple[Any, FakeRunner]:
    runner = FakeRunner()
    ws = await sandbox(runner, tmp_path, **cfg).create(spec(origin))
    runner.calls.clear()
    runner.handler = handler
    return ws, runner


async def test_exec_argv_and_result(origin: Path, tmp_path: Path) -> None:
    ws, runner = await _ws(
        origin, tmp_path, lambda c: ran(c, b"out\n", code=3, stderr=b"err\n") if is_marked(c) else None
    )
    res = await ws.exec("npm test -- --watch=false", timeout=5)
    (call, kill, inspect) = runner.calls
    assert call.argv[:8] == ["docker", "exec", "--user", "1000:1000", "--workdir", "/workspace", "--env",
                             call.argv[7]]  # fmt: skip
    assert call.argv[7].startswith(f"{EXEC_MARKER_ENV}=") and len(call.argv[7].split("=")[1]) == 32
    assert call.argv[8:11] == ["odin-task-42-v3", "sh", "-c"]
    assert call.argv[11].endswith('exec sh -c "$1"') and "odin-exec-started-" in call.argv[11]
    assert call.argv[12:] == ["odin-sh", "npm test -- --watch=false"]  # the command is an argument
    assert kill.argv[-2:] == ["odin-kill", call.argv[7].split("=")[1]]  # leftovers killed after every exec
    assert inspect.argv[1] == "inspect"  # non-zero exit: is the container still there?
    assert (res.exit_code, res.stdout, res.stderr, res.timed_out, res.ok) == (3, "out\n", "err\n", False, False)


async def test_exec_nonzero_with_container_gone_is_infrastructure(origin: Path, tmp_path: Path) -> None:
    def gone(call: Call) -> ProcResult:
        if call.argv[1] == "inspect":
            return ok(code=1, stderr=b"Error: No such object")
        return ok(code=1, stderr=b"Error response from daemon: No such container: odin-task-42-v3")

    ws, _ = await _ws(origin, tmp_path, gone)
    with pytest.raises(SandboxInfraError, match="not running"):
        await ws.exec("true")


async def test_exec_timeout_kills_marked_processes(origin: Path, tmp_path: Path) -> None:
    def slow(call: Call) -> ProcResult | None:
        return ran(call, timed_out=True) if call.argv[-1] == "sleep 100" else None

    ws, runner = await _ws(origin, tmp_path, slow)
    res = await ws.exec("sleep 100", timeout=1)
    assert res.timed_out and res.exit_code is None and not res.ok
    exec_call, kill = runner.calls
    exec_id = exec_call.argv[7].split("=", 1)[1]
    assert kill.argv[-2:] == ["odin-kill", exec_id]
    assert "kill -9" in kill.argv[-3]
    assert EXEC_MARKER_ENV not in " ".join(kill.argv[:-3])  # the killer itself is unmarked


async def test_exec_that_never_started_is_infrastructure(origin: Path, tmp_path: Path) -> None:
    runc = b"OCI runtime exec failed: exec failed: unable to start container process: ...\r\n"
    ws, runner = await _ws(origin, tmp_path, lambda c: ok(runc, code=126) if is_marked(c) else None)
    with pytest.raises(SandboxInfraError, match="could not start"):
        await ws.exec("echo hi")
    # a command that prints the same text but did start is just a result
    runner.handler = lambda c: ran(c, runc, code=126) if is_marked(c) else None
    res = await ws.exec("echo hi")
    assert res.exit_code == 126 and "odin-exec-started" not in res.stderr
    # no sentinel on a timeout either: docker never ran it
    runner.handler = lambda c: ok(timed_out=True) if is_marked(c) else None
    with pytest.raises(SandboxInfraError):
        await ws.exec("echo hi")


async def test_exec_output_truncation_is_marked(origin: Path, tmp_path: Path) -> None:
    def big(call: Call) -> ProcResult:
        return ProcResult(returncode=0, stdout=b"tail", stderr=b"", stdout_dropped=999, stderr_dropped=0,
                          duration_seconds=0.1, timed_out=False)  # fmt: skip

    ws, _ = await _ws(origin, tmp_path, big)
    res = await ws.exec("yes")
    assert res.stdout_truncated and not res.stderr_truncated
    assert res.stdout == "[odin: 999 earlier bytes truncated]\ntail"


async def test_exec_rejects_bad_input(origin: Path, tmp_path: Path) -> None:
    ws, runner = await _ws(origin, tmp_path)
    for bad in ["", "   ", "a\0b"]:
        with pytest.raises(ValueError):
            await ws.exec(bad)
    with pytest.raises(ValueError):
        await ws.exec("true", timeout=0)
    assert runner.calls == []


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x", "a/../../x", "", "a\0b", "."])
def test_workspace_path_rejects_escapes(bad: str) -> None:
    with pytest.raises(ValueError):
        workspace_path(bad)


def test_workspace_path_normalises() -> None:
    assert workspace_path("./src//a.py") == "/workspace/src/a.py"
    assert workspace_path("-rf") == "/workspace/-rf"


async def test_read_and_write_file(origin: Path, tmp_path: Path) -> None:
    ws, runner = await _ws(origin, tmp_path, lambda c: ran(c, b"content") if "head -c" in c.argv[-4] else None)
    assert await ws.read_file("src/app.py") == b"content"
    assert runner.calls[-1].argv[-3:] == ["odin-sh", "/workspace/src/app.py", str(10 * 1024 * 1024 + 1)]
    assert '[ -f "$1" ] || exit 4' in runner.calls[-1].argv[-4]  # regular files only, read capped
    runner.handler = None
    await ws.write_file("dir/new file.txt", b"data")
    call = runner.calls[-1]
    assert "--interactive" in call.argv and call.stdin == b"data"
    assert call.argv[-2:] == ["odin-sh", "/workspace/dir/new file.txt"]  # path is an argument, not code


async def test_read_file_missing_and_too_large(origin: Path, tmp_path: Path) -> None:
    ws, runner = await _ws(origin, tmp_path, lambda c: ran(c, code=3) if is_marked(c) else None)
    with pytest.raises(FileNotFoundError):
        await ws.read_file("nope")
    runner.handler = lambda c: ran(c, code=4) if is_marked(c) else None
    with pytest.raises(SandboxError, match="not a regular file") as exc:
        await ws.read_file("fifo")
    assert not isinstance(exc.value, SandboxInfraError) and exc.value.transient is False
    runner.handler = lambda c: ran(c, timed_out=True) if is_marked(c) else None
    with pytest.raises(SandboxError, match="timed out") as exc:
        await ws.read_file("slow")
    assert exc.value.transient is False and runner.calls[-1].argv[-2] == "odin-kill"
    runner.handler = lambda c: ok(b"unable to start container process", code=128) if is_marked(c) else None
    with pytest.raises(SandboxInfraError):
        await ws.read_file("README.md")
    with pytest.raises(SandboxInfraError):
        await ws.write_file("x", b"y")
    with pytest.raises(SandboxInfraError):
        await ws.export_bundle(tmp_path / "b")
    runner.handler = lambda c: ProcResult(0, b"x", b"", 5, 0, 0.1, False)
    with pytest.raises(SandboxError, match="larger"):
        await ws.read_file("big")
    with pytest.raises(SandboxError, match="larger"):
        await ws.write_file("big", b"x" * (11 * 1024 * 1024))


def _tar_of(name: str, data: bytes, *, symlink: bool = False) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo(name)
        if symlink:
            ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/shadow"
            tar.addfile(ti)
        else:
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


async def test_export_bundle(origin: Path, tmp_path: Path) -> None:
    bundle = b"# v2 git bundle\nabc refs/heads/odin/issue-7\n\nPACK"

    def handler(call: Call) -> ProcResult | None:
        if call.argv[1] == "cp":
            return ok(_tar_of("odin-export.bundle", bundle))
        if is_marked(call):
            return ok(f"{len(bundle)}\n".encode())  # the script prints the bundle's size
        return ok()

    ws, runner = await _ws(origin, tmp_path, handler)
    dest = tmp_path / "out.bundle"
    assert await ws.export_bundle(dest) is True
    assert dest.read_bytes() == bundle
    script_call, kill, cp = runner.calls
    assert kill.argv[-2] == "odin-kill"
    assert script_call.argv[-6:] == [
        "odin-sh",
        "odin/issue-7",
        ws.base_sha,
        "/workspace",
        "/tmp/odin-export.bundle",
        ws.head_sha,
    ]
    assert cp.argv[1:] == ["cp", "odin-task-42-v3:/tmp/odin-export.bundle", "-"]


async def test_export_bundle_nothing_to_export_and_bad_payloads(origin: Path, tmp_path: Path) -> None:
    ws, runner = await _ws(origin, tmp_path, lambda c: ran(c, code=3) if is_marked(c) else ok())
    assert await ws.export_bundle(tmp_path / "x") is False
    truncated = _tar_of("b", b"# v2 git bundle\n" + b"x" * 2000)[:700]
    for payload in [_tar_of("b", b"", symlink=True), _tar_of("b", b"not a bundle"), b"", b"garbage" * 100, truncated]:
        runner.handler = lambda c, p=payload: ok(b"99\n") if is_marked(c) else ok(p)  # type: ignore[misc]
        with pytest.raises(SandboxError) as exc:
            await ws.export_bundle(tmp_path / "x")
        assert "size" not in str(exc.value)  # refused by the payload checks, not the size check
    assert not (tmp_path / "x").exists()
    # L4: an oversized bundle is refused from its in-container size, before docker cp copies it
    runner.calls.clear()
    runner.handler = lambda c: ok(f"{200 * 1024 * 1024 + 1}\n".encode()) if is_marked(c) else ok(b"x")
    with pytest.raises(SandboxError, match="bundle larger"):
        await ws.export_bundle(tmp_path / "x")
    assert runner.docker("cp") == []


async def test_destroy_is_idempotent_and_never_raises(origin: Path, tmp_path: Path) -> None:
    ws, runner = await _ws(origin, tmp_path)
    await ws.destroy()
    assert [c.argv[1:3] for c in runner.calls] == [
        ["rm", "--force"],
        ["inspect", "--type"],
        ["network", "inspect"],
        ["network", "disconnect"],
        ["network", "rm"],
    ]
    runner.calls.clear()
    runner.handler = lambda c: ok(code=1, stderr=b"Error response from daemon: No such container: x")
    await ws.destroy()
    runner.handler = lambda c: ok(code=1, stderr=b"Cannot connect to the Docker daemon")
    await ws.destroy()  # logged, swept later
    assert [c.argv[1:4] for c in runner.calls] == [["rm", "--force", "--volumes"]] * 2
    with pytest.raises(SandboxInfraError, match="destroyed"):
        await ws.exec("true")


async def test_sweep_removes_only_old_odin_containers(tmp_path: Path) -> None:
    now = 1_700_000_000
    listing = f"old\t{now - 90_000}\nfresh\t{now - 10}\nweird\tnot-a-number\nempty\t\n".encode()
    nets = f"odin-run-1-v1\t{now - 90_000}\nodin-run-2-v1\t{now - 5}\n".encode()

    def handler(c: Call) -> ProcResult | None:
        if c.argv[1] == "ps":
            return ok(listing)
        if c.argv[1:3] == ["network", "ls"]:
            return ok(nets)
        return None

    runner = FakeRunner(handler=handler)
    removed = await sandbox(runner, tmp_path).sweep()
    assert removed == 2
    ps, rm, ls, *rest = runner.docker()
    assert ps.argv[1:5] == ["ps", "--all", "--filter", "label=odin.managed=true"]
    assert rm.argv[1:] == ["rm", "--force", "--volumes", "old"]
    assert ls.argv[1:5] == ["network", "ls", "--filter", "label=odin.managed=true"]
    # only the old run network, never the proxy or its egress network
    assert [c.argv[1:] for c in rest if c.argv[1:3] == ["network", "rm"]] == [["network", "rm", "odin-run-1-v1"]]
    assert not any(c.argv[-1] in ("odin-sandbox-proxy", "odin-sandbox-egress") and c.argv[1] == "rm" for c in rest)


async def test_worker_startup_sweep_never_blocks_startup(tmp_path: Path) -> None:
    settings = Settings(sandbox_sweep_on_start=True)

    def missing(call: Call) -> ProcResult | None:
        raise FileNotFoundError("docker")

    assert await cli.sweep_sandboxes(settings, "w", sandbox(FakeRunner(handler=missing), tmp_path)) is None
    runner = FakeRunner()
    assert await cli.sweep_sandboxes(settings, "w", sandbox(runner, tmp_path)) == 0
    off = Settings(sandbox_sweep_on_start=False)
    runner = FakeRunner()
    assert await cli.sweep_sandboxes(off, "w", sandbox(runner, tmp_path)) is None
    assert runner.calls == []


def test_docker_env_allowlist() -> None:
    assert docker_env(HOST_ENV) == {"PATH": "/usr/bin:/bin", "HOME": "/Users/someone",
                                    "DOCKER_HOST": "unix:///var/run/docker.sock"}  # fmt: skip


def test_sandbox_settings_bounds() -> None:
    for bad in [{"sandbox_memory": "4 g"}, {"sandbox_memory": "-1"}, {"sandbox_cpus": 0}, {"sandbox_uid": 0},
                {"sandbox_pids_limit": 1}, {"sandbox_exec_timeout_seconds": 0},
                {"sandbox_git_base_url": "https://u:p@github.com"}]:  # fmt: skip
        with pytest.raises(ValidationError):
            Settings(**bad)
    for bad in [{"sandbox_env_image": "--privileged"}, {"sandbox_build_timeout_seconds": 0},
                {"sandbox_workspace_dir": "/"}, {"sandbox_workspace_dir": "rel"},
                {"sandbox_label_prefix": "Odin"}]:  # fmt: skip
        with pytest.raises(ValidationError):
            Settings(**bad)
    cfg = SandboxConfig.from_settings(Settings(sandbox_memory="512m", sandbox_uid=2000, sandbox_gid=3000))
    assert (cfg.memory, cfg.uid, cfg.gid) == ("512m", 2000, 3000)
    for bad in [{"sandbox_memory": "4"}, {"sandbox_memory": "32m"}, {"sandbox_proxy_memory": "1k"},
                {"sandbox_git_base_url": "http://ghe.internal"}, {"sandbox_network_mode": "bridge"},
                {"sandbox_proxy_allowed_ports": (0,)}, {"sandbox_proxy_allowed_ports": ()},
                {"sandbox_proxy_blocked_cidrs": ("10.0.0.1/8",)}, {"sandbox_proxy_blocked_cidrs": ("nope",)},
                {"sandbox_proxy_blocked_cidrs": ()}, {"sandbox_proxy_blocked_domains": ("a b",)},
                {"sandbox_proxy_blocked_domains": ("x\nhttp_access allow all",)},
                {"sandbox_proxy_image": "-x"}, {"sandbox_proxy_port": 80}]:  # fmt: skip
        with pytest.raises(ValidationError):
            Settings(**bad)
    s = Settings(sandbox_proxy_allowed_ports=(443, 80, 443), sandbox_proxy_blocked_cidrs=(" 10.0.0.0/8",),
                 sandbox_proxy_blocked_domains=(".Example.COM",))  # fmt: skip
    assert s.sandbox_proxy_allowed_ports == (80, 443)
    assert s.sandbox_proxy_blocked_cidrs == ("10.0.0.0/8",)
    assert s.sandbox_proxy_blocked_domains == (".example.com",)


def test_network_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODIN_SANDBOX_NETWORK_MODE", "none")
    monkeypatch.setenv("ODIN_SANDBOX_PROXY_ALLOWED_PORTS", "[443, 8443]")
    monkeypatch.setenv("ODIN_SANDBOX_PROXY_BLOCKED_CIDRS", '["10.0.0.0/8", "203.0.113.7/32"]')
    cfg = SandboxConfig.from_settings(Settings(_env_file=None)).network  # type: ignore[call-arg]
    assert (cfg.mode, cfg.allowed_ports, cfg.blocked_cidrs) == ("none", (443, 8443), ("10.0.0.0/8", "203.0.113.7/32"))


def test_squid_config_rules() -> None:
    conf = render_squid_config(CONFIG.network)
    lines = conf.splitlines()
    assert "acl odin_ports port 80 443" in lines
    assert "acl odin_blocked_names dstdomain -n .docker.internal .localhost" in lines
    blocked = next(line for line in lines if line.startswith("acl odin_blocked_dst dst ")).split()[3:]
    for cidr in ["127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "10.0.0.0/8", "::/96",
                 "fc00::/7", "fe80::/10", "100.64.0.0/10", "0.0.0.0/8", "224.0.0.0/4", "240.0.0.0/4",
                 "::ffff:0:0:0/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "198.18.0.0/15"]:  # fmt: skip
        assert cidr in blocked
    # Squid stores IPv4 as IPv4-mapped IPv6: this range would block all of IPv4 (M1 deviation)
    assert "::ffff:0:0/96" not in blocked
    access = [line for line in lines if line.startswith("http_access")]
    # every deny comes before the only allow, and the cache manager is never reachable
    assert access == ["http_access deny manager", "http_access deny !odin_ports",
                      "http_access deny odin_connect !odin_connect_ports", "http_access deny odin_blocked_names",
                      "http_access deny odin_blocked_dst", "http_access allow all"]  # fmt: skip
    assert "acl odin_connect method CONNECT" in lines and "acl odin_connect_ports port 443" in lines
    assert "max_filedescriptors 65536" in lines
    assert "cache deny all" in lines and "ssl_bump" not in conf
    no_names = render_squid_config(dataclasses.replace(CONFIG.network, blocked_domains=()))
    assert "dstdomain" not in no_names and "odin_blocked_names" not in no_names


def test_proxy_env_for_tools() -> None:
    env = proxy_env("p", 3128)
    assert env["HTTPS_PROXY"] == env["https_proxy"] == env["HTTP_PROXY"] == env["http_proxy"] == "http://p:3128"
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,::1"
    java = env["JAVA_TOOL_OPTIONS"].split()
    assert {"-Dhttps.proxyHost=p", "-Dhttps.proxyPort=3128", "-Dhttp.proxyHost=p",
            "-Daether.connector.http.useSystemProperties=true"} <= set(java)  # fmt: skip


# ---------------------------------------------------------------------------------------------
# Real subprocess runner
# ---------------------------------------------------------------------------------------------


async def test_subprocess_runner_tail_and_timeout() -> None:
    runner = SubprocessRunner()
    env = {"PATH": os.environ["PATH"]}
    res = await runner.run(["sh", "-c", "printf 'abcdefghij'; printf err >&2"], env=env, output_limit=4)
    assert (res.returncode, res.stdout, res.stdout_dropped, res.stderr) == (0, b"ghij", 6, b"err")
    res = await runner.run(["sh", "-c", "cat"], env=env, stdin=b"piped")
    assert res.stdout == b"piped"
    started = asyncio.get_running_loop().time()
    res = await runner.run(["sh", "-c", "sleep 30 & sleep 30"], env=env, timeout=0.5)
    assert res.timed_out and res.returncode is None
    assert asyncio.get_running_loop().time() - started < 10
    with pytest.raises(FileNotFoundError):
        await runner.run(["/nonexistent/docker"], env=env)


# ---------------------------------------------------------------------------------------------
# Repository registration API
# ---------------------------------------------------------------------------------------------


async def test_repository_api_has_no_sandbox_overrides(client: AsyncClient) -> None:
    """Decision 31: the image and install/test commands come from the repository's own files."""
    resp = await client.post("/api/repositories", json={"full_name": "acme/app"}, headers=AUTH)
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert not {"sandbox_image", "install_command", "test_command"} & set(out)
    for field_name in ("sandbox_image", "install_command", "test_command"):
        r = await client.patch(f"/api/repositories/{out['id']}", json={field_name: "x"}, headers=AUTH)
        assert r.status_code == 422, field_name
        # QA-10 F10: creating with a removed override is refused too, not silently ignored.
        r = await client.post("/api/repositories", json={"full_name": f"acme/{field_name}", field_name: "x"},
                              headers=AUTH)  # fmt: skip
        assert r.status_code == 422, field_name


async def test_repository_api_requires_token(client: AsyncClient) -> None:
    resp = await client.post("/api/repositories", json={"full_name": "acme/x"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------------------------
# Review fixes (chunk 4): config injection, CONNECT ports, exec classification, sweep, settings
# ---------------------------------------------------------------------------------------------

_INJECT = "x\nhttp_access allow all"


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("ODIN_SANDBOX_PROXY_BLOCKED_DOMAINS", json.dumps([".example.com\nhttp_access allow all"])),
        ("ODIN_SANDBOX_PROXY_BLOCKED_DOMAINS", json.dumps(["exa mple.com"])),
        ("ODIN_SANDBOX_PROXY_BLOCKED_DOMAINS", json.dumps(["*.example.com"])),
        ("ODIN_SANDBOX_PROXY_BLOCKED_CIDRS", json.dumps(["10.0.0.0/8\nhttp_access allow all"])),
        ("ODIN_SANDBOX_PROXY_BLOCKED_CIDRS", json.dumps(["10.0.0.0/8 all"])),
        ("ODIN_SANDBOX_PROXY_BLOCKED_CIDRS", json.dumps(["::ffff:0:0/96"])),  # = all IPv4 in Squid
        ("ODIN_SANDBOX_PROXY_BLOCKED_CIDRS", json.dumps(["::/0"])),
        ("ODIN_SANDBOX_PROXY_ALLOWED_PORTS", '["443\\nhttp_access allow all"]'),
        ("ODIN_SANDBOX_PROXY_ALLOWED_PORTS", "[443, 70000]"),
        ("ODIN_SANDBOX_PROXY_CONNECT_PORTS", '["443 80"]'),
        ("ODIN_SANDBOX_PROXY_CONNECT_PORTS", "[]"),
        ("ODIN_SANDBOX_PROXY_PORT", "3128\nhttp_access allow all"),
        ("ODIN_SANDBOX_PROXY_MAX_FILEDESCRIPTORS", "65536\nhttp_access allow all"),
        ("ODIN_SANDBOX_STORAGE_SIZE", "10g --privileged"),
    ],
)
def test_proxy_settings_reject_config_injection(monkeypatch: pytest.MonkeyPatch, env: str, value: str) -> None:
    """M1: newlines or garbage in any value that reaches squid.conf fail at settings load."""
    monkeypatch.setenv(env, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "change",
    [{"blocked_domains": (_INJECT,)}, {"blocked_cidrs": (_INJECT,)}, {"blocked_cidrs": ("10.0.0.1/8",)},
     {"allowed_ports": (443, _INJECT)}, {"connect_ports": (0,)}, {"proxy_port": _INJECT}],
)  # fmt: skip
def test_squid_config_rechecks_hand_built_values(change: dict[str, Any]) -> None:
    """Defence in depth: a NetworkConfig built without Settings still cannot inject a directive."""
    with pytest.raises((ValueError, TypeError)):
        render_squid_config(dataclasses.replace(CONFIG.network, **change))


def test_squid_config_connect_ports_and_settings() -> None:
    s = Settings(_env_file=None, sandbox_proxy_connect_ports=(8443, 443, 443))  # type: ignore[call-arg]
    assert s.sandbox_proxy_connect_ports == (443, 8443)
    conf = render_squid_config(SandboxConfig.from_settings(s).network).splitlines()
    assert "acl odin_connect_ports port 443 8443" in conf
    # the CONNECT rule comes before any allow
    assert conf.index("http_access deny odin_connect !odin_connect_ports") < conf.index("http_access allow all")


async def test_storage_size_and_nofile_settings_reach_docker_create(origin: Path, tmp_path: Path) -> None:
    runner = FakeRunner()
    await sandbox(runner, tmp_path, storage_size="20g", nofile_limit=4096).create(spec(origin))
    (create,) = [c for c in runner.docker("create") if "odin-task-42-v3" in c.argv]
    assert "--storage-opt=size=20g" in create.argv and "--ulimit=nofile=4096:4096" in create.argv


def _stopped(*, oom: bool = False) -> Handler:
    """Every exec fails as if the container had stopped; inspect says it exists but is stopped."""

    def handler(call: Call) -> ProcResult | None:
        if call.argv[1] == "inspect":
            return ok(f"false {str(oom).lower()} 137\n".encode())
        if is_marked(call):
            return ran(call, code=137)  # the command started (sentinel) and then died with the container
        if call.argv[1] == "exec":
            return ok(code=1, stderr=b"Error response from daemon: container abc is not running")
        return None

    return handler


async def test_command_that_stops_its_container_is_not_transient(origin: Path, tmp_path: Path) -> None:
    """M4: ``kill 1`` / ``kill -9 -1`` / the memory limit stop the container *after* the command
    started: infrastructure, but not transient, so the worker does not retry it in a loop."""
    ws, runner = await _ws(origin, tmp_path, _stopped())
    with pytest.raises(SandboxInfraError, match="stopped while a command ran") as exc:
        await ws.exec("kill -9 -1")
    assert exc.value.transient is False
    runner.handler = _stopped(oom=True)
    with pytest.raises(SandboxInfraError, match="out of memory") as exc:
        await ws.exec("python -c 'x = bytearray(10**10)'")
    assert exc.value.transient is False
    for op in (ws.read_file("a"), ws.write_file("a", b"x"), ws.export_bundle(tmp_path / "b")):
        with pytest.raises(SandboxInfraError) as exc:
            await op
        assert exc.value.transient is False


async def test_container_removed_or_never_started_stays_transient(origin: Path, tmp_path: Path) -> None:
    def removed(call: Call) -> ProcResult | None:
        if call.argv[1] == "inspect":
            return ok(code=1, stderr=b"Error: No such object: odin-task-42-v3")
        return ran(call, code=137) if is_marked(call) else ok(code=1, stderr=b"No such container")

    ws, _ = await _ws(origin, tmp_path, removed)
    with pytest.raises(SandboxInfraError) as exc:
        await ws.exec("true")
    assert exc.value.transient is True  # removed from outside (e.g. a sweep): a new run may work

    def stopped_before(call: Call) -> ProcResult | None:
        if call.argv[1] == "inspect":
            return ok(b"false false 0\n")
        return ok(code=126, stderr=b"container is not running")  # no sentinel: never started

    ws, _ = await _ws(origin, tmp_path, stopped_before)
    with pytest.raises(SandboxInfraError) as exc:
        await ws.exec("true")
    assert exc.value.transient is True


async def test_timeout_without_sentinel_still_kills_marked_processes(origin: Path, tmp_path: Path) -> None:
    """L3: no sentinel within the timeout may still mean the process started late: kill first."""
    ws, runner = await _ws(origin, tmp_path, lambda c: ok(timed_out=True) if is_marked(c) else None)
    for op in (ws.exec("sleep 9", timeout=1), ws.read_file("a"), ws.write_file("a", b"x")):
        runner.calls.clear()
        with pytest.raises(SandboxInfraError, match="could not start"):
            await op
        marker = next(a.split("=", 1)[1] for a in runner.calls[0].argv if a.startswith(f"{EXEC_MARKER_ENV}="))
        assert runner.calls[1].argv[-2:] == ["odin-kill", marker]


async def test_sweep_continues_past_a_failed_removal(tmp_path: Path) -> None:
    """L2: one container that can't be removed does not stop the rest of the sweep."""
    now = 1_700_000_000

    def handler(c: Call) -> ProcResult | None:
        if c.argv[1] == "ps" and "label=odin.managed=true" in c.argv:
            return ok(f"stuck\t{now - 90_000}\nold\t{now - 90_000}\n".encode())
        if c.argv[1:3] == ["network", "ls"]:
            return ok(f"odin-run-1-v1\t{now - 90_000}\n".encode())
        if c.argv[1] == "rm" and c.argv[-1] == "stuck":
            return ok(code=1, stderr=b"Error response from daemon: cannot remove container stuck: permission denied")
        return None

    runner = FakeRunner(handler=handler)
    assert await sandbox(runner, tmp_path).sweep() == 2
    assert [c.argv[-1] for c in runner.docker("rm")] == ["stuck", "old"]
    assert [c.argv[-1] for c in runner.docker("network") if c.argv[2] == "rm"] == ["odin-run-1-v1"]


@pytest.mark.parametrize(
    ("out", "version"),
    [(b"git version 2.50.1 (Apple Git-155)\n", (2, 50, 1)), (b"git version 2.45.1\n", (2, 45, 1)),
     (b"git version 2.39.5\n", (2, 39, 5)), (b"git version 3.0\n", (3, 0, 0)), (b"nonsense", None)],
)  # fmt: skip
async def test_host_git_version_check(
    tmp_path: Path, out: bytes, version: tuple[int, int, int] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L5: odin-worker warns when the host git is older than 2.45.1."""
    runner = FakeRunner(handler=lambda c: ok(out) if c.argv[-1] == "--version" else None)
    warnings: list[dict[str, Any]] = []
    monkeypatch.setattr(cli.log, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))
    assert await cli.warn_if_host_git_outdated(sandbox(runner, tmp_path)) == version
    outdated = version is None or version < (2, 45, 1)
    assert [w["event"] for w in warnings] == (["worker.host_git_outdated"] if outdated else [])


def test_api_listens_on_loopback_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """L6: host and port are settings; the default is loopback, not every interface."""
    import uvicorn

    import odin
    from odin.config import get_settings

    # ``odin.main`` (the attribute) is shadowed by the ``odin.main`` module once that is imported;
    # the console script resolves the function before that, so load it the same way.
    namespace: dict[str, Any] = {}
    exec(compile(Path(odin.__file__).read_text(), odin.__file__, "exec"), namespace)  # noqa: S102
    main = namespace["main"]
    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: seen.update(kw))
    monkeypatch.chdir(tmp_path)  # no developer .env
    monkeypatch.delenv("ODIN_API_HOST", raising=False)
    monkeypatch.delenv("ODIN_API_PORT", raising=False)
    get_settings.cache_clear()
    try:
        main()
        assert (seen["host"], seen["port"]) == ("127.0.0.1", 8000)
        monkeypatch.setenv("ODIN_API_HOST", "0.0.0.0")
        monkeypatch.setenv("ODIN_API_PORT", "9001")
        get_settings.cache_clear()
        main()
        assert (seen["host"], seen["port"]) == ("0.0.0.0", 9001)
    finally:
        get_settings.cache_clear()


# --- re-review fixes (N1, N2, N4, N5) ------------------------------------------------------------


@pytest.mark.parametrize(
    "cidrs",
    [
        ["1.1.1.0/24", "1.0.0.0/8"],
        ["10.0.0.0/8", "10.1.0.0/16"],
        ["100.0.0.0/8", "100.64.0.0/10"],
        ["::/96", "::1/128"],
    ],
)
def test_overlapping_blocked_cidrs_are_rejected(cidrs: list[str]) -> None:
    """N1: Squid keeps only one of two overlapping ranges, silently weakening the blocklist."""
    with pytest.raises(ValidationError, match="overlap"):
        Settings(sandbox_proxy_blocked_cidrs=tuple(cidrs))


def test_default_blocked_cidrs_have_no_overlaps_and_cover_ipv6_forms() -> None:
    """N4: IPv4-compatible, IPv4-translated and local-use NAT64 forms are blocked by default."""
    nets = [ipaddress.ip_network(c) for c in Settings().sandbox_proxy_blocked_cidrs]
    for addr in ("::7f00:1", "::1", "::", "::ffff:0:7f00:1", "64:ff9b:1::1"):
        assert any(ipaddress.ip_address(addr) in n for n in nets), addr


async def test_run_network_with_a_gateway_is_refused(origin: Path, tmp_path: Path) -> None:
    """N5: if the daemon ignored inhibit_ipv4, the run network is removed and creation refused."""

    def handler(call: Call) -> ProcResult | None:
        if call.argv[1:3] == ["network", "inspect"] and any(".IPAM.Config" in a for a in call.argv):
            return ok(b'[{"Subnet":"172.20.0.0/16","Gateway":"172.20.0.1"}]\n')
        return None

    runner = FakeRunner(handler=handler)
    with pytest.raises(SandboxSecurityError, match="gateway"):
        await sandbox(runner, tmp_path).create(spec(origin))
    assert any(c.argv[1:3] == ["network", "rm"] for c in runner.calls)
    # Only the shared proxy may have been started; no sandbox container was created or started.
    assert not [c for c in runner.docker("create") if not c.argv[c.argv.index("--name") + 1].startswith(PROXY_PREFIX)]


async def test_concurrent_removal_in_progress_is_not_an_error() -> None:
    """N2: another worker removing the same container at the same moment is fine."""
    from odin.sandbox.docker import DockerCli

    async def run(argv: Sequence[str], **kw: Any) -> ProcResult:
        return ok(code=1, stderr=b"Error response from daemon: removal of container abc is already in progress")

    cli = DockerCli.__new__(DockerCli)
    cli.run = run  # type: ignore[method-assign]
    await cli.remove("abc")


@pytest.mark.parametrize(
    ("raw", "has"),
    [
        (b'[{"Subnet":"172.20.0.0/16"}]', False),
        (b"[]", False),
        (b'[{"Subnet":"172.20.0.0/16","Gateway":"172.20.0.1"}]', True),
        (b"", True),  # no answer: fail closed
        (b"invalid IP", True),  # the {{.Gateway}} text form must never be mistaken for "none"
        (b"null", True),
        (b'["x"]', True),
    ],
)
def test_gateway_check_fails_closed(raw: bytes, has: bool) -> None:
    from odin.sandbox.network import _has_gateway

    assert _has_gateway(raw) is has
