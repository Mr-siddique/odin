# ruff: noqa: S603, S607, ASYNC221
"""Docker integration tests for the sandbox (ADR-0014). Marked ``docker`` (``online`` too when
they reach the public internet), so the default run excludes them; run them with
``uv run pytest -q -m "docker or online"``. Skipped unless ``docker info`` succeeds. The first run
builds the proxy image (``odin-sandbox-proxy:trixie``, needs Debian's apt mirrors) if it is missing.

Every fixture repository declares its sandbox (decision 31): ``.odin/Dockerfile`` is ``FROM`` one
small image (``buildpack-deps:trixie-scm``: git + curl, no compilers), so only that image is pulled;
override it with ``ODIN_TEST_SANDBOX_IMAGE``. The env images Odin builds from it are tagged
``odintest-sandbox-env:<hash>`` and labelled ``odintest.env=true``; the session removes them.
"""

import asyncio
import os
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from odin.config import Settings
from odin.sandbox.clone import CloneSource
from odin.sandbox.docker import DockerSandbox, DockerWorkspace, SandboxConfig
from odin.sandbox.errors import SandboxInfraError
from odin.sandbox.protocols import WorkspaceSpec

IMAGE = os.environ.get("ODIN_TEST_SANDBOX_IMAGE", "buildpack-deps:trixie-scm")
TOKEN = "ghs_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
CANARY = "odin-host-canary-" + uuid.uuid4().hex
# Not the installation's "odin" prefix: tests never touch the real proxy (conftest cleans this one up).
PREFIX = "odintest"
PROXY_PREFIX = f"{PREFIX}-sandbox-proxy-"
ENV_IMAGE = f"{PREFIX}-sandbox-env"
DEFAULT_CHECKS = {"files": "test -f README.md || test -f f || true"}


def write_odin_env(
    repo: Path, *, checks: dict[str, str] | None = None, install: str = "", dockerfile: str | None = None
) -> None:
    """The decision-31 files in a fixture repository's work tree (commit them with the rest)."""
    (repo / ".odin").mkdir(exist_ok=True)
    (repo / ".odin" / "Dockerfile").write_text(dockerfile if dockerfile is not None else f"FROM {IMAGE}\n")
    lines = [f'install = "{install}"', "", "[checks]"] if install else ["[checks]"]
    lines += [f'{name} = "{command}"' for name, command in (checks or DEFAULT_CHECKS).items()]
    (repo / ".odin" / "checks.toml").write_text("\n".join(lines) + "\n")


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


pytestmark = [pytest.mark.docker, pytest.mark.skipif(not _docker_available(), reason="Docker is not available")]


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


def _container_exists(name: str) -> bool:
    return subprocess.run(["docker", "inspect", name], capture_output=True).returncode == 0


@pytest.fixture
async def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DockerWorkspace]:
    # A secret-looking value in the worker's environment must not reach the container.
    monkeypatch.setenv("ODIN_TEST_CANARY", CANARY)
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "README.md").write_text("hello\n")
    os.symlink("/etc/hostname", origin / "host-link")
    write_odin_env(origin)
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "init")
    staging = tmp_path / "staging"
    staging.mkdir()
    ws = await _create(origin, staging)
    assert list(staging.iterdir()) == []  # host-side clone already deleted
    try:
        yield ws
    finally:
        await ws.destroy()
        assert not _container_exists(ws.name)


def _sandbox(staging: Path, **overrides: Any) -> DockerSandbox:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        **{
            "sandbox_tmp_dir": str(staging),
            "sandbox_memory": "512m",
            "sandbox_cpus": 1.0,
            "sandbox_pids_limit": 128,
            "sandbox_label_prefix": PREFIX,
            "sandbox_env_image": ENV_IMAGE,
            **overrides,
        },
    )
    return DockerSandbox(SandboxConfig.from_settings(settings), worker_id="pytest:0:" + uuid.uuid4().hex[:8])


async def _create(origin: Path, staging: Path, **overrides: Any) -> DockerWorkspace:
    return await _sandbox(staging, **overrides).create(
        WorkspaceSpec(
            task_id=999_999,
            run_id="t" + uuid.uuid4().hex[:12],
            issue_number=5,
            default_branch="main",
            source=CloneSource(url=origin.as_uri(), token=SecretStr(TOKEN)),
        )
    )


async def test_workspace_end_to_end(workspace: DockerWorkspace, tmp_path: Path) -> None:
    ws = workspace
    status = await ws.exec("git status --porcelain=v1 --branch")
    assert status.ok, status.stderr
    assert status.stdout.startswith("## odin/issue-5")
    assert status.stdout.strip() == "## odin/issue-5"  # clean tree, owned by the sandbox user

    echo = await ws.exec("echo hello; echo oops >&2; exit 4")
    assert (echo.exit_code, echo.stdout, echo.stderr) == (4, "hello\n", "oops\n")

    uid = await ws.exec("id -u")
    assert uid.stdout.strip() == "1000"

    caps = await ws.exec("grep -E '^(CapEff|CapBnd|NoNewPrivs)' /proc/self/status")
    assert "CapEff:\t0000000000000000" in caps.stdout
    assert "CapBnd:\t0000000000000000" in caps.stdout
    assert "NoNewPrivs:\t1" in caps.stdout

    env = await ws.exec("env")
    assert CANARY not in env.stdout
    assert TOKEN not in env.stdout
    assert "ODIN_TEST_CANARY" not in env.stdout
    assert "HOME=/home/odin" in env.stdout

    mounts = await ws.exec("cat /proc/self/mounts")
    assert "docker.sock" not in mounts.stdout
    assert " /workspace " not in mounts.stdout  # the tree was copied in, not mounted
    sock = await ws.exec("test -e /var/run/docker.sock")
    assert sock.exit_code == 1

    secrets = await ws.exec("grep -r -l -e '" + TOKEN + "' /workspace/.git /home/odin 2>/dev/null; true")
    assert secrets.stdout == ""
    link = await ws.exec("readlink host-link")
    assert link.stdout.strip() == "/etc/hostname"  # copied as a link, not the host's file


async def test_exec_timeout_kills_the_process_in_the_container(workspace: DockerWorkspace) -> None:
    res = await workspace.exec("sleep 300 & sleep 301; echo never", timeout=2)
    assert res.timed_out and res.exit_code is None
    left = await workspace.exec("ps -eo args | grep -E '^sleep 30[01]' || true")
    assert left.stdout.strip() == ""
    still_alive = await workspace.exec("echo alive")
    assert still_alive.stdout == "alive\n"


async def test_files_commit_and_bundle_export(workspace: DockerWorkspace, tmp_path: Path) -> None:
    ws = workspace
    await ws.write_file("src/new file.txt", b"content\n")
    assert await ws.read_file("src/new file.txt") == b"content\n"
    with pytest.raises(FileNotFoundError):
        await ws.read_file("missing.txt")
    assert await ws.export_bundle(tmp_path / "none.bundle") is False
    commit = await ws.exec(
        "git add -A && git -c user.name=odin -c user.email=odin@example.invalid commit -q -m change"
        " && git rev-parse HEAD"
    )
    assert commit.ok, commit.stderr
    dest = tmp_path / "out.bundle"
    assert await ws.export_bundle(dest) is True
    assert dest.read_bytes().startswith((b"# v2 git bundle\n", b"# v3 git bundle\n"))
    # Chunk 10's path: verify the bundle against a *clean* host clone, never the workspace.
    head = commit.stdout.strip().splitlines()[-1]
    assert head in dest.read_bytes().decode("latin-1")


async def test_container_gone_is_infrastructure_failure(workspace: DockerWorkspace) -> None:
    subprocess.run(["docker", "rm", "-f", workspace.name], capture_output=True, check=True)
    with pytest.raises(SandboxInfraError):
        await workspace.exec("true")
    await workspace.destroy()  # idempotent


# ---------------------------------------------------------------------------------------------
# Network (ADR-0014 "Network"): internal run network + egress proxy
# ---------------------------------------------------------------------------------------------


def _docker_out(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout.strip()


def _proxy(ws: DockerWorkspace) -> str:
    """The proxy container the sandbox's HTTPS_PROXY points at."""
    env = _docker_out("inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", ws.name).splitlines()
    url = next(e.split("=", 1)[1] for e in env if e.startswith("HTTPS_PROXY="))
    return url.removeprefix("http://").rsplit(":", 1)[0]


def _run_network(ws: DockerWorkspace) -> str:
    return _docker_out("inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}", ws.name)


def _online() -> bool:
    try:
        socket.create_connection(("pypi.org", 443), timeout=5).close()
        return True
    except OSError:
        return False


# From inside a sandbox: "OPEN <host>:<port>" if a direct TCP connection works; "VIA <code> <what>"
# for the proxy's answer, forced through the proxy (``--noproxy ''`` overrides NO_PROXY): the CONNECT
# status for tunnels (``%{http_connect}``: 200 = tunnel opened) and the HTTP status for plain GETs.
_PROBE = (
    'for h in host.docker.internal gateway.docker.internal 192.168.65.254 172.17.0.1 "$@"; do '
    '  timeout 3 bash -c "</dev/tcp/$h/5432" 2>/dev/null && echo "OPEN $h:5432"; '
    '  timeout 3 bash -c "</dev/tcp/$h/443" 2>/dev/null && echo "OPEN $h:443"; '
    "  c() { curl -s -o /dev/null -m 10 --noproxy '' \"$@\"; }; "
    '  echo "VIA $(c -p -w "%{http_connect}" "http://$h:5432/") CONNECT-$h:5432"; '
    '  echo "VIA $(c -w "%{http_connect}" "https://$h/") CONNECT-$h:443"; '
    '  echo "VIA $(c -w "%{http_code}" "http://$h/") GET-$h:80"; '
    "done"
)


async def test_sandbox_network_is_internal_and_proxy_refuses_private_destinations(
    workspace: DockerWorkspace, tmp_path: Path
) -> None:
    ws = workspace
    net = _run_network(ws)
    assert net == f"{PREFIX}-run-999999-{ws.name.rsplit('-', 1)[1]}"  # its own network, nothing else
    assert _docker_out("network", "inspect", "-f", "{{.Internal}}", net) == "true"
    env = (await ws.exec("env")).stdout
    proxy = _proxy(ws)
    assert proxy.startswith(PROXY_PREFIX)
    assert f"HTTPS_PROXY=http://{proxy}:3128" in env and "https_proxy=" in env and "JAVA_TOOL_OPTIONS=" in env

    # No default route and no external DNS: direct connections can't leave the run network.
    route = (await ws.exec("cat /proc/net/route")).stdout.splitlines()[1:]
    assert not [line for line in route if line.split()[1] == "00000000"]
    direct = await ws.exec("curl -sS -m 5 --noproxy '*' https://pypi.org/simple/ -o /dev/null; echo rc=$?")
    assert "rc=0" not in direct.stdout

    proxy_ip = _docker_out("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", proxy)
    # The egress bridge's gateway is the Docker host as seen from the proxy: refused by its rules.
    egress_gw = _docker_out("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Gateway}}{{end}}",
                            f"{PREFIX}-sandbox-egress")  # fmt: skip
    targets = f"{proxy_ip} {proxy} {egress_gw} localhost 127.0.0.1 169.254.169.254"
    out = (await ws.exec(f"set -- {targets}; " + _PROBE, timeout=300)).stdout
    assert "OPEN" not in out, out
    via = [line.split() for line in out.splitlines() if line.startswith("VIA ")]
    assert len(via) == 3 * (4 + len(targets.split())), out
    # every request reached the proxy and was refused by its rules (never a tunnel or a response)
    assert all(code == "403" for _, code, _ in via), out
    # Disallowed destination port, even to a public name (refused before any DNS/connect).
    ssh = await ws.exec('curl -s -o /dev/null -m 10 -p -w "%{http_code}" http://example.com:22/')
    assert ssh.stdout in ("403", "000")
    # The proxy's cache manager is not reachable either: asked directly (``--noproxy '*'``; without
    # ``deny manager`` this answers 200) or as a proxied URL.
    for flag in ("--noproxy '*'", ""):
        mgr = await ws.exec(
            f'curl -s -o /dev/null -m 10 {flag} -w "%{{http_code}}" http://{proxy}:3128/squid-internal-mgr/info'
        )
        assert mgr.stdout == "403", (flag, mgr)
    # IPv4-mapped IPv6 literals are matched by the IPv4 ranges (Squid stores IPv4 in that form)
    for url in ["http://[::ffff:127.0.0.1]/", "http://[::ffff:7f00:1]:443/", "http://[::ffff:172.17.0.1]/"]:
        code = (await ws.exec(f'curl -s -o /dev/null -m 10 --noproxy "" -w "%{{http_code}}" "{url}"')).stdout
        assert code == "403", (url, code)

    # The proxy itself: hardened, non-root, config copied in (no mounts), on the egress network.
    info = _docker_out(
        "inspect", "-f",
        "{{.Config.User}}|{{.HostConfig.CapDrop}}|{{.HostConfig.SecurityOpt}}|{{len .Mounts}}|{{.HostConfig.Binds}}",
        proxy,
    )  # fmt: skip
    user, caps, secopt, mounts, binds = info.split("|")
    forward = subprocess.run(["docker", "exec", proxy, "cat", "/proc/sys/net/ipv4/ip_forward"],
                             capture_output=True, text=True, check=True).stdout  # fmt: skip
    assert forward.strip() == "0"  # the proxy never routes between run networks and the egress bridge
    assert user == "proxy" and "ALL" in caps and "no-new-privileges" in secopt
    assert binds in ("[]", "<no value>")  # anonymous image volumes only, never a host path
    assert int(mounts) <= 2


async def test_sandboxes_cannot_reach_each_other_and_destroy_keeps_the_proxy(
    workspace: DockerWorkspace, tmp_path: Path
) -> None:
    # An HTTP server on port 80 (an allowed proxy port, so only the blocked-CIDR rule can refuse
    # it). Background jobs are killed after their exec, so it runs inside a long exec.
    server = (
        "perl -MIO::Socket::INET -e '$s=IO::Socket::INET->new(LocalPort=>80,Listen=>5,ReuseAddr=>1) or die $!;"
        ' alarm 50; while($c=$s->accept){print $c "HTTP/1.0 200 OK\\r\\n\\r\\nsecret\\n"; close $c}\''
    )  # stopped with pkill once the probes are done (the alarm is only a backstop)
    serving = asyncio.create_task(workspace.exec(server, timeout=60))
    await asyncio.sleep(2)
    local = await workspace.exec("curl -s -m 5 http://127.0.0.1:80/")
    assert "secret" in local.stdout, local  # it works inside the sandbox itself
    staging = tmp_path / "staging2"
    staging.mkdir()
    other = await _create(tmp_path / "origin", staging)
    other_net = _run_network(other)
    try:
        assert other_net != _run_network(workspace)
        ip = _docker_out("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", workspace.name)
        probe = (
            f"timeout 5 bash -c 'exec 3<>/dev/tcp/{ip}/80 && echo hi >&3 && cat <&3'; "
            f"timeout 5 bash -c 'exec 3<>/dev/tcp/{workspace.name}/80 && echo hi >&3 && cat <&3'; "
            f"for u in http://{ip}/ http://{workspace.name}/; do "
            f'  echo "GET $(curl -s -m 10 --noproxy \'\' -w " %{{http_code}}" $u)"; '
            f"  echo \"CONNECT $(curl -s -o /dev/null -m 10 --noproxy '' -p -w %{{http_connect}} $u)\"; done"
        )
        out = await other.exec(probe, timeout=60)
        assert "secret" not in out.stdout + out.stderr, out
        assert out.stdout.count("GET ") == 2 and out.stdout.count(" 403") == 4, out  # refused by the proxy
    finally:
        await other.destroy()
        await workspace.exec("pkill -f IO::Socket::INET || true")
        await serving
    assert not _container_exists(other.name)
    assert subprocess.run(["docker", "network", "inspect", other_net], capture_output=True).returncode != 0
    # The shared proxy keeps running and still serves the remaining run.
    assert _docker_out("inspect", "-f", "{{.State.Running}}", _proxy(workspace)) == "true"
    assert f"{PREFIX}-run-" in _run_network(workspace)
    assert _docker_out("inspect", "-f", "{{range $k, $v := .Containers}}{{$v.Name}} {{end}}", _run_network(workspace))


@pytest.mark.online
@pytest.mark.skipif(not _online(), reason="no internet access")
async def test_public_https_works_through_the_proxy_but_private_names_do_not(workspace: DockerWorkspace) -> None:
    ws = workspace
    res = await ws.exec('curl -sS -o /dev/null -m 60 -w "%{http_code}" https://pypi.org/simple/six/')
    assert res.stdout == "200", res.stderr
    git = await ws.exec("git ls-remote https://gitlab.com/gitlab-org/gitlab-foss.git HEAD", timeout=120)
    assert git.ok and len(git.stdout.split()[0]) == 40, git.stderr
    # Public DNS names that resolve to private addresses are refused after resolution (dst ACL).
    for url in ["http://localtest.me/", "http://127.0.0.1.nip.io/", "http://192.168.65.254.nip.io/",
                "http://169.254.169.254.nip.io/latest/meta-data/"]:  # fmt: skip
        code = (await ws.exec(f'curl -s -o /dev/null -m 20 -w "%{{http_code}}" {url}')).stdout
        assert code != "200", url
    codes = [(await ws.exec(f'curl -s -o /dev/null -m 20 -w "%{{http_code}}" {u}')).stdout
             for u in ["http://localtest.me/", "http://127.0.0.1.nip.io/"]]  # fmt: skip
    assert "403" in codes, codes


# ---------------------------------------------------------------------------------------------
# Review fixes: C1 (no gateway into the host), H1 (proxy per configuration), M3 (every rule), M4
# ---------------------------------------------------------------------------------------------

_HOST_LISTENER = (
    'perl -MIO::Socket::INET -e \'$s=IO::Socket::INET->new(LocalAddr=>"0.0.0.0",LocalPort=>shift,Listen=>5,'
    'ReuseAddr=>1) or die $!; alarm 30; while($c=$s->accept){print $c "HOST-NETNS-REACHED\\n"; close $c}\''
)


def _host_netns_listener(port: int) -> str:
    """A listener in the Docker host's network namespace (on Docker Desktop: the VM's), where the
    bridges' gateway addresses live. Returns its container name."""
    name = f"{PREFIX}-hostlistener-{uuid.uuid4().hex[:8]}"
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "--label", f"{PREFIX}.test=true",
                    "--network", "host", IMAGE, "sh", "-c", _HOST_LISTENER + " " + str(port)],
                   check=True, capture_output=True)  # fmt: skip
    return name


def _probe_targets(network: str) -> list[str]:
    """The network's IPAM gateway (if Docker reports one) and the subnet's first address."""
    gateway = _docker_out("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Gateway}}{{end}}", network)
    subnet = _docker_out("network", "inspect", "-f", "{{range .IPAM.Config}}{{.Subnet}}{{end}}", network)
    first = subnet.split("/")[0].rsplit(".", 1)[0] + ".1"
    return sorted({t for t in (gateway, first) if t.count(".") == 3 and t.replace(".", "").isdigit()})


def _tcp_probe(hosts: list[str], port: int) -> str:
    return "; ".join(
        f"timeout 3 bash -c 'exec 3<>/dev/tcp/{h}/{port} && head -1 <&3' 2>/dev/null; echo tried {h}" for h in hosts
    )


async def test_run_network_has_no_gateway_into_the_host(workspace: DockerWorkspace) -> None:
    """C1: an ``--internal`` bridge still gives the host an address (the IPAM gateway) on the run
    network, and a host listener on 0.0.0.0 answered there. Run networks inhibit the bridge's IPv4
    address, so nothing in the host's network namespace is reachable from the sandbox."""
    port = 20000 + uuid.uuid4().int % 20000
    net = _run_network(workspace)
    listener = _host_netns_listener(port)
    control = f"{PREFIX}-c1control-{uuid.uuid4().hex[:8]}"
    try:
        # Control: the same probe from a plain --internal network reaches the host listener, so a
        # miss below means the run network is closed, not that the probe can't work here.
        subprocess.run(["docker", "network", "create", "--internal", "--label", f"{PREFIX}.test=true", control],
                       check=True, capture_output=True)  # fmt: skip
        await asyncio.sleep(1)
        reached = subprocess.run(
            ["docker", "run", "--rm", "--network", control, IMAGE, "bash", "-c",
             _tcp_probe(_probe_targets(control), port)],
            capture_output=True, text=True, timeout=60,
        ).stdout  # fmt: skip
        if "HOST-NETNS-REACHED" not in reached:
            pytest.skip("this Docker host does not expose the host network namespace to bridges")
        targets = _probe_targets(net)
        assert targets, "no address to probe"
        out = await workspace.exec(_tcp_probe(targets, port) + "; true", timeout=60)
        assert out.stdout.count("tried ") == len(targets), out
        assert "HOST-NETNS-REACHED" not in out.stdout, (targets, out.stdout)
        # Still a working run network: the proxy (attached to it) is reachable by name.
        via = await workspace.exec(f'curl -s -o /dev/null -m 10 -w "%{{http_code}}" http://{_proxy(workspace)}:3128/')
        assert via.stdout in ("400", "403"), via  # Squid answered (an invalid proxy request)
    finally:
        subprocess.run(["docker", "rm", "-f", listener], capture_output=True)
        subprocess.run(["docker", "network", "rm", control], capture_output=True)


def _cleanup_prefix(prefix: str) -> None:
    ids = _docker_out("ps", "-aq", "--filter", f"label={prefix}.proxy=true").split()
    if ids:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True)
    subprocess.run(["docker", "network", "rm", f"{prefix}-sandbox-egress"], capture_output=True)


async def test_concurrent_proxy_creation_and_differing_configs_coexist(tmp_path: Path) -> None:
    """H1: three workers (separate instances, separate locks) creating the proxy at once all
    succeed with the same proxy; a worker with other proxy settings gets its own proxy and never
    replaces the first."""
    prefix = "odintc" + uuid.uuid4().hex[:6]
    try:
        boxes = [_sandbox(tmp_path, sandbox_label_prefix=prefix) for _ in range(3)]
        names = await asyncio.gather(*(b.networks.ensure_proxy() for b in boxes))
        assert len(set(names)) == 1 and names[0] and names[0].startswith(f"{prefix}-sandbox-proxy-")
        first = names[0]
        first_id = _docker_out("inspect", "-f", "{{.Id}}", first)
        other = _sandbox(tmp_path, sandbox_label_prefix=prefix, sandbox_proxy_allowed_ports=[443])
        second = await other.networks.ensure_proxy()
        assert second and second != first
        # both run; the first one is the very same container (not replaced)
        assert _docker_out("inspect", "-f", "{{.State.Running}} {{.Id}}", first) == f"true {first_id}"
        assert _docker_out("inspect", "-f", "{{.State.Running}}", second) == "true"
        assert await boxes[0].networks.ensure_proxy() == first  # and the first config keeps using it
        # The sweep removes idle proxies past the grace period only.
        assert await boxes[0].networks.sweep_proxies(time.time()) == 0
        assert await boxes[0].networks.sweep_proxies(time.time() + 7200) == 2
        assert not _container_exists(first) and not _container_exists(second)
    finally:
        _cleanup_prefix(prefix)


async def test_blocked_names_and_manager_rules_alone(tmp_path: Path) -> None:
    """M3: with the CIDR list shrunk to an unrelated range, only ``odin_blocked_names`` can refuse
    ``localhost``: 403 here, while the IP literal (not a name) is no longer refused by the proxy.
    With the proxy's own port allowed, only ``deny manager`` keeps the cache manager closed."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "f").write_text("x\n")
    write_odin_env(origin)
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "init")
    staging = tmp_path / "staging"
    staging.mkdir()
    ws = await _create(
        origin, staging, sandbox_proxy_blocked_cidrs=["198.51.100.0/24"], sandbox_proxy_allowed_ports=[80, 443, 3128]
    )
    try:
        code = 'curl -s -o /dev/null -m 15 --noproxy "" -w "%{http_code}" '
        assert (await ws.exec(code + "http://localhost/")).stdout == "403"
        assert (await ws.exec(code + "http://x.localhost/")).stdout == "403"
        assert (await ws.exec(code + "http://gateway.docker.internal:443/")).stdout == "403"
        # control: the same destination by IP is not refused by any rule now (nothing listens: 503)
        assert (await ws.exec(code + "http://127.0.0.1/")).stdout not in ("403", "200")
        mgr = f"curl -s -o /dev/null -m 10 --noproxy '*' -w \"%{{http_code}}\" http://{_proxy(ws)}:3128/squid-internal-mgr/"
        assert (await ws.exec(mgr + "info")).stdout == "403"
        assert (await ws.exec(mgr + "menu")).stdout == "403"
    finally:
        await ws.destroy()


@pytest.mark.online
@pytest.mark.skipif(not _online(), reason="no internet access")
async def test_port_rules_refuse_public_destinations(workspace: DockerWorkspace) -> None:
    """M3: a public, non-blocked IP is refused on a port outside ALLOWED_PORTS (``deny
    !odin_ports``, plain HTTP so only that rule applies), and a CONNECT tunnel to an allowed port
    that is not a CONNECT port is refused (``deny odin_connect !odin_connect_ports``)."""
    get = await workspace.exec('curl -s -o /dev/null -m 15 -w "%{http_code}" http://1.1.1.1:22/')
    assert get.stdout == "403", get
    tunnel = await workspace.exec('curl -s -o /dev/null -m 15 -p -w "%{http_connect}" http://1.1.1.1:80/')
    assert tunnel.stdout == "403", tunnel
    # controls: the same public IP is reachable on allowed ports in the allowed way
    plain = await workspace.exec('curl -s -o /dev/null -m 15 -w "%{http_code}" http://1.1.1.1/')
    assert plain.stdout not in ("403", "000"), plain
    https = await workspace.exec('curl -s -o /dev/null -m 15 -w "%{http_connect}" https://1.1.1.1/')
    assert https.stdout == "200", https


@pytest.mark.parametrize("command", ["kill 1", "kill -9 -1"])
async def test_command_that_kills_its_container_is_not_retried(tmp_path: Path, command: str) -> None:
    """M4: the command started, then its container died: not transient (no retry loop)."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "f").write_text("x\n")
    write_odin_env(origin)
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "init")
    staging = tmp_path / "staging"
    staging.mkdir()
    ws = await _create(origin, staging)
    try:
        with pytest.raises(SandboxInfraError) as exc:
            await ws.exec(command + "; sleep 5")
        assert exc.value.transient is False, exc.value
        assert "stopped while a command ran" in str(exc.value)
    finally:
        await ws.destroy()


async def test_environment_comes_from_the_default_branch_and_is_cached(tmp_path: Path) -> None:
    """Decision 31 against real Docker: the image is built from the default branch's ``.odin/``
    only; the working branch's edits to the Dockerfile or checks are ignored; a second sandbox
    reuses the image (same content hash) and the image carries Odin's label."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "README.md").write_text("hello\n")
    marker = uuid.uuid4().hex  # unique content, so this test builds its own image
    write_odin_env(origin, dockerfile=f"FROM {IMAGE}\nCOPY marker.txt /odin-env-marker\n")
    (origin / ".odin" / "marker.txt").write_text(f"default {marker}\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "init")
    _git(origin, "checkout", "-q", "-b", "odin/issue-5")
    write_odin_env(origin, checks={"tests": "true"}, dockerfile=f"FROM {IMAGE}\nRUN echo branch > /odin-env-marker\n")
    (origin / ".odin" / "marker.txt").write_text("branch\n")
    _git(origin, "commit", "-q", "-am", "the agent's branch edits the environment")
    _git(origin, "checkout", "-q", "main")
    staging = tmp_path / "staging"
    staging.mkdir()
    first = await _create(origin, staging)
    try:
        assert first.environment.built and first.environment.checks == DEFAULT_CHECKS
        res = await first.exec("cat /odin-env-marker; git rev-parse --abbrev-ref HEAD")
        assert res.stdout.splitlines() == [f"default {marker}", "odin/issue-5"], res.stderr
        label = subprocess.run(
            ["docker", "image", "inspect", "--format", f'{{{{index .Config.Labels "{PREFIX}.env"}}}}',
             first.environment.tag],
            capture_output=True, text=True, check=True,
        ).stdout.strip()  # fmt: skip
        assert label == "true"
    finally:
        await first.destroy()
    second = await _create(origin, staging)
    try:
        assert not second.environment.built and second.environment.tag == first.environment.tag
    finally:
        await second.destroy()
