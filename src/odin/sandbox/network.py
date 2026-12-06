"""Sandbox networking (ADR-0014 "Network"): per-run internal networks and the egress proxy.

Mode ``proxy`` (default): every task run gets its own ``docker network create --internal``
network with no IPv4 gateway (``com.docker.network.bridge.inhibit_ipv4``: the bridge has no
address in the run network, so the Docker host's own network namespace is not reachable from it).
The sandbox container is attached only to it, so it has no route anywhere and Docker's DNS does
not resolve external names. A Squid container (the "proxy") sits on a normal egress bridge and is
connected to each run network; the sandbox's ``HTTP(S)_PROXY`` point at it. Squid allows only the
configured destination ports (CONNECT only to the CONNECT ports) and refuses destinations whose
*resolved* address is in a blocked CIDR (and some names outright), so the Docker host, Odin's
Postgres, cloud metadata and other sandboxes are out of reach while public package registries
work. HTTPS is tunnelled (CONNECT), never intercepted.

A proxy is named after a hash of everything that defines it, including the image ID
(``<prefix>-sandbox-proxy-<hash>``): workers with different settings, or a rebuilt image, get
their own proxy and never replace one in use. The startup sweep removes proxies that serve no run
network and are older than a grace period.

Mode ``none``: the internal network without the proxy. Mode ``open``: the default bridge (unsafe).

The proxy configuration is generated here from validated settings (and re-checked here) and
copied into the container with ``docker cp`` (never mounted from a host path). The default proxy
image is built from the Dockerfile bundled in this package, read from the package itself and sent
to ``docker build`` on stdin (no build context, no host path a sandbox could influence).
"""

import asyncio
import hashlib
import importlib.resources
import io
import ipaddress
import json
import re
import tarfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

import structlog

from odin.config import DOMAIN_RE, Settings
from odin.sandbox.errors import SandboxInfraError, SandboxSecurityError
from odin.sandbox.process import ProcResult

log = structlog.get_logger()

PROXY_CONFIG_PATH = "/etc/squid/odin.conf"
PROXY_BINARY = "/usr/sbin/squid"
_NO_PROXY = "localhost,127.0.0.1,::1"
# Run networks: no address for the bridge, hence no gateway into the host's network namespace (C1).
NO_GATEWAY_OPT = "com.docker.network.bridge.inhibit_ipv4=true"


def proxy_dockerfile() -> bytes:
    """The bundled Dockerfile of the default proxy image (part of the installed package)."""
    return importlib.resources.files("odin.sandbox").joinpath("proxy/Dockerfile").read_bytes()


@dataclass(frozen=True)
class NetworkConfig:
    mode: str  # "proxy" | "none" | "open"
    proxy_image: str
    proxy_build: bool
    proxy_user: str
    proxy_port: int
    allowed_ports: tuple[int, ...]
    connect_ports: tuple[int, ...]
    blocked_cidrs: tuple[str, ...]
    blocked_domains: tuple[str, ...]
    proxy_memory: str
    proxy_cpus: float
    proxy_pids_limit: int
    proxy_max_filedescriptors: int
    proxy_ready_timeout_seconds: float
    proxy_gc_grace_seconds: float
    # json-file log rotation of the proxy (``--log-opt max-size/max-file``); "" = Docker's default.
    # Applies to proxies created from then on (a running proxy keeps its log options).
    proxy_log_max_size: str = ""
    proxy_log_max_file: int = 3

    @classmethod
    def from_settings(cls, settings: Settings) -> "NetworkConfig":
        return cls(
            mode=settings.sandbox_network_mode,
            proxy_image=settings.sandbox_proxy_image,
            proxy_build=settings.sandbox_proxy_build,
            proxy_user=settings.sandbox_proxy_user,
            proxy_port=settings.sandbox_proxy_port,
            allowed_ports=settings.sandbox_proxy_allowed_ports,
            connect_ports=settings.sandbox_proxy_connect_ports,
            blocked_cidrs=settings.sandbox_proxy_blocked_cidrs,
            blocked_domains=settings.sandbox_proxy_blocked_domains,
            proxy_memory=settings.sandbox_proxy_memory,
            proxy_cpus=settings.sandbox_proxy_cpus,
            proxy_pids_limit=settings.sandbox_proxy_pids_limit,
            proxy_max_filedescriptors=settings.sandbox_proxy_max_filedescriptors,
            proxy_ready_timeout_seconds=settings.sandbox_proxy_ready_timeout_seconds,
            proxy_gc_grace_seconds=settings.sandbox_proxy_gc_grace_seconds,
            proxy_log_max_size=settings.sandbox_proxy_log_max_size,
            proxy_log_max_file=settings.sandbox_proxy_log_max_file,
        )


def log_opts(max_size: str, max_file: int) -> list[str]:
    """``docker create`` flags for a rotated json-file log (a chatty container can't fill the
    Docker host's disk); none when ``max_size`` is empty (the daemon's default driver)."""
    if not max_size:
        return []
    return ["--log-driver=json-file", f"--log-opt=max-size={max_size}", f"--log-opt=max-file={max_file}"]


def _has_gateway(ipam_config_json: bytes) -> bool:
    """True unless the ``IPAM.Config`` JSON parses and no entry carries a ``Gateway`` (fail closed)."""
    try:
        configs = json.loads(ipam_config_json or b"null")
    except ValueError:
        return True
    if not isinstance(configs, list):
        return True
    return any(not isinstance(c, dict) or c.get("Gateway") for c in configs)


def _ports(values: Sequence[int]) -> str:
    if not values or any(type(p) is not int or not 1 <= p <= 65535 for p in values):
        raise ValueError("invalid port list for the proxy config")
    return " ".join(str(p) for p in values)


def _cidrs(values: Sequence[str]) -> str:
    nets = [ipaddress.ip_network(v, strict=True) for v in values]
    out = [str(n) for n in nets]
    if not out or out != list(values):
        raise ValueError("invalid CIDR list for the proxy config")
    if any(a.version == b.version and a.overlaps(b) for i, a in enumerate(nets) for b in nets[i + 1 :]):
        raise ValueError("overlapping CIDRs in the proxy config (Squid would ignore one)")
    return " ".join(out)


def _domains(values: Sequence[str]) -> str:
    if any(not DOMAIN_RE.fullmatch(v) for v in values):
        raise ValueError("invalid domain list for the proxy config")
    return " ".join(values)


def render_squid_config(cfg: NetworkConfig) -> str:
    """Squid configuration for the egress proxy. Inputs are validated settings, and every value is
    checked again here (ints, normalised CIDRs, plain DNS names), so nothing can inject a
    directive even if a ``NetworkConfig`` is built by hand."""
    lines = [
        "# Generated by Odin (ADR-0014). The proxy is named after a hash of this file.",
        f"http_port {_ports([cfg.proxy_port])}",
        "pid_filename none",
        "cache_log /dev/stderr",
        "logfile_rotate 0",
        "pinger_enable off",
        "cache deny all",
        "cache_mem 0 MB",
        "forwarded_for delete",
        "httpd_suppress_version_string on",
        "shutdown_lifetime 1 seconds",
        f"max_filedescriptors {int(cfg.proxy_max_filedescriptors)}",
        "acl odin_ports port " + _ports(cfg.allowed_ports),
        "acl odin_connect method CONNECT",
        "acl odin_connect_ports port " + _ports(cfg.connect_ports),
        # ``dst`` resolves the requested name and matches if ANY of its addresses is blocked; Squid
        # then connects using the same cached lookup, so a name that resolves to a private address
        # is refused (ADR-0014 notes the TTL-0 rebinding race as a residual risk).
        "acl odin_blocked_dst dst " + _cidrs(cfg.blocked_cidrs),
    ]
    if cfg.blocked_domains:
        # ``-n``: no reverse DNS for IP destinations (a slow PTR lookup per request otherwise).
        lines.append("acl odin_blocked_names dstdomain -n " + _domains(cfg.blocked_domains))
    lines += [
        # ``has response`` first: Squid warns when http_status is checked on a transaction
        # without a response (e.g. a client that hung up).
        "acl odin_has_response has response",
        "acl odin_denied http_status 403",
        "http_access deny manager",
        "http_access deny !odin_ports",
        "http_access deny odin_connect !odin_connect_ports",
    ]
    if cfg.blocked_domains:
        lines.append("http_access deny odin_blocked_names")
    lines += [
        "http_access deny odin_blocked_dst",
        "http_access allow all",
        # Only refused requests are logged (docker logs of the proxy): an audit trail of what
        # sandboxed code tried to reach, without logging every package download.
        "access_log stdio:/dev/stdout squid odin_has_response odin_denied",
    ]
    return "\n".join(lines) + "\n"


def proxy_env(proxy_host: str, port: int, no_proxy: Sequence[str] = ()) -> dict[str, str]:
    """Environment that points the usual tools at the proxy: curl/git/pip/npm/go read the
    ``*_proxy`` variables; JVM tools (Gradle, the Maven wrapper) read the system properties, and
    Maven's resolver only uses them with ``aether.connector.http.useSystemProperties``."""
    url = f"http://{proxy_host}:{port}"
    bypass = ",".join([_NO_PROXY, *no_proxy])
    java_bypass = "|".join(["localhost", "127.0.0.1", *no_proxy])
    java = (
        f"-Dhttp.proxyHost={proxy_host} -Dhttp.proxyPort={port} "
        f"-Dhttps.proxyHost={proxy_host} -Dhttps.proxyPort={port} "
        f"-Dhttp.nonProxyHosts={java_bypass} -Daether.connector.http.useSystemProperties=true"
    )
    return {
        "HTTP_PROXY": url,
        "HTTPS_PROXY": url,
        "http_proxy": url,
        "https_proxy": url,
        "NO_PROXY": bypass,
        "no_proxy": bypass,
        "JAVA_TOOL_OPTIONS": java,
    }


def _config_tar(text: str) -> bytes:
    buf = io.BytesIO()
    data = text.encode()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        ti = tarfile.TarInfo(PROXY_CONFIG_PATH.lstrip("/"))
        ti.size, ti.mode, ti.mtime = len(data), 0o644, int(time.time())
        tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class _Docker(Protocol):
    """The subset of ``docker.DockerCli`` used here (avoids an import cycle)."""

    async def run(
        self, args: Sequence[str], *, stdin: bytes | None = None, timeout: float | None = None
    ) -> ProcResult: ...
    async def check(self, what: str, args: Sequence[str], *, stdin: bytes | None = None) -> ProcResult: ...
    async def remove(self, name: str) -> None: ...


def _err(res: ProcResult) -> str:
    return res.stderr.decode("utf-8", "replace").strip()[-500:]


def _missing(res: ProcResult) -> bool:
    return b"No such" in res.stderr or b"not found" in res.stderr


_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


async def image_id(cli: _Docker, image: str) -> str | None:
    """The local image's ID, None if it is missing."""
    res = await cli.run(["image", "inspect", "--format", "{{.Id}}", image])
    if res.returncode != 0:
        if _missing(res):
            return None
        raise SandboxInfraError(f"docker image inspect failed (exit {res.returncode}): {_err(res)}")
    found = res.stdout.decode("utf-8", "replace").strip()
    if not _IMAGE_ID_RE.fullmatch(found):
        raise SandboxInfraError(f"unexpected image ID for {image}: {found[:80]!r}")
    return found


async def ensure_image(
    cli: _Docker, image: str, *, build: bool, dockerfile: Callable[[], bytes], timeout: float, what: str
) -> str:
    """The ID of ``image``. A missing image is built from ``dockerfile()`` (sent on stdin: no build
    context, no host path) when ``build`` is true, else pulled."""
    found = await image_id(cli, image)
    if found is not None:
        return found
    if build:
        log.info("sandbox.image_build", image=image, what=what)
        res = await cli.run(["build", "--pull", "--tag", image, "-"], stdin=dockerfile(), timeout=timeout)
        how = "could not be built from the bundled Dockerfile"
    else:
        res = await cli.run(["pull", image], timeout=timeout)
        how = "could not be pulled"
    if res.returncode != 0 or res.timed_out:
        raise SandboxInfraError(
            f"{what} image {image} is missing and {how} "
            f"(exit {res.returncode}{', timed out' if res.timed_out else ''}): {_err(res)}"
        )
    found = await image_id(cli, image)
    if found is None:
        raise SandboxInfraError(f"{what} image {image} is still missing after build/pull")
    return found


@dataclass(frozen=True)
class _ProxyState:
    id: str
    owned: bool
    status: str  # docker's State.Status: created, running, restarting, exited, dead, …


class SandboxNetworks:
    """Creates and removes run networks and keeps a proxy for the current configuration running."""

    def __init__(
        self,
        cli: _Docker,
        cfg: NetworkConfig,
        *,
        label_prefix: str,
        create_timeout: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cli = cli
        self.cfg = cfg
        # ``docker build``/``pull`` of the proxy image.
        self.create_timeout = create_timeout
        self.clock = clock
        self.prefix = label_prefix
        self.proxy_prefix = f"{label_prefix}-sandbox-proxy-"
        self.egress_name = f"{label_prefix}-sandbox-egress"
        self._lock = asyncio.Lock()
        self.squid_config = render_squid_config(cfg)
        # Everything that defines a proxy: its config and its full ``docker create`` argv (user,
        # limits, hardening flags, network), so a change in settings *or in Odin's code* gets a new
        # proxy instead of silently reusing an old one. The image ID is added per call.
        self._ident = "\n".join([self.squid_config, *self._proxy_create_argv("", "", "", created=0)])

    def label(self, name: str) -> str:
        return f"{self.prefix}.{name}"

    def run_network_name(self, task_id: int, run_id: str) -> str:
        return f"{self.prefix}-run-{task_id}-{run_id}"

    def config_hash(self, image_id: str) -> str:
        return hashlib.sha256(f"{self._ident}\n{image_id}".encode()).hexdigest()[:16]

    def proxy_name(self, config_hash: str) -> str:
        return self.proxy_prefix + config_hash

    def sandbox_env(self, proxy: str | None, no_proxy: Sequence[str] = ()) -> dict[str, str]:
        """Proxy variables for a sandbox; ``no_proxy`` hosts (the run's LLM gateway) are reached
        directly on the run network, never through the proxy."""
        return proxy_env(proxy, self.cfg.proxy_port, no_proxy) if self.cfg.mode == "proxy" and proxy else {}

    async def get_label(self, kind: str, name: str, label: str) -> str | None:
        """The value of ``label`` on container/network ``name`` ("" if unset); None if ``name``
        does not exist."""
        labels = ".Config.Labels" if kind == "container" else ".Labels"
        fmt = "{{index " + labels + ' "' + label + '"}}'
        res = await self.cli.run(["inspect", "--type", kind, "--format", fmt, name])
        if res.returncode != 0:
            if _missing(res):
                return None
            raise SandboxInfraError(f"docker inspect {kind} failed (exit {res.returncode}): {_err(res)}")
        value = res.stdout.decode("utf-8", "replace").strip()
        return "" if value == "<no value>" else value

    # -- run networks -------------------------------------------------------------------------

    async def prepare_run_network(self, name: str, task_id: int, created: int) -> str | None:
        """Ensure the proxy (mode ``proxy``), (re)create the run's internal network and attach the
        proxy. Returns the proxy's name (for the sandbox's proxy variables), None without one."""
        proxy = await self.ensure_proxy()
        await self.remove_run_network(name, missing_ok=True)  # a leftover is replaced only if ours
        labels = [
            f"{self.label('managed')}=true",
            f"{self.label('task')}={task_id}",
            f"{self.label('created')}={created}",
        ]
        if proxy is not None:
            labels.append(f"{self.label('proxy-config')}={proxy.removeprefix(self.proxy_prefix)}")
        argv = ["network", "create", "--internal", "--opt", NO_GATEWAY_OPT]
        for label in labels:
            argv += ["--label", label]
        await self.cli.check("docker network create", [*argv, name])
        # C1 depends on the bridge having no IPv4 gateway on the host. A daemon that ignored the
        # option would silently reopen it, so verify and refuse (re-review N5).
        # JSON, not ``{{.Gateway}}``: Docker renders a missing gateway as the text "invalid IP".
        gw = await self.cli.run(["network", "inspect", "--format", "{{json .IPAM.Config}}", name])
        if gw.returncode != 0 or _has_gateway(gw.stdout):
            await self.remove_run_network(name, missing_ok=True)
            raise SandboxSecurityError(f"run network {name} has an IPv4 gateway on the host; refusing to use it")
        if proxy is not None:
            res = await self._connect(name, proxy)
            if res.returncode != 0 and _missing(res):
                # Swept by another worker between ensure and connect: start it again, once.
                proxy = await self.ensure_proxy() or proxy
                res = await self._connect(name, proxy)
            if res.returncode != 0 and b"already exists" not in res.stderr:
                raise SandboxInfraError(f"docker network connect failed (exit {res.returncode}): {_err(res)}")
        return proxy

    async def _connect(self, network: str, proxy: str) -> ProcResult:
        return await self.cli.run(["network", "connect", network, proxy])

    async def remove_run_network(self, name: str, *, missing_ok: bool = True) -> None:
        managed = await self.get_label("network", name, self.label("managed"))
        if managed is None:
            return
        if managed != "true":
            raise SandboxInfraError(
                f"network {name} exists but is not labelled {self.label('managed')}; refusing to remove it",
                transient=False,
            )
        # Detach whichever of our proxies is attached (any mode: the setting may have changed).
        res = await self.cli.run(["network", "inspect", "--format", "{{range .Containers}}{{.Name}} {{end}}", name])
        for attached in res.stdout.decode("utf-8", "replace").split():
            if attached.startswith(self.proxy_prefix):
                await self.cli.run(["network", "disconnect", "--force", name, attached])
        res = await self.cli.run(["network", "rm", name])
        if res.returncode != 0 and not _missing(res):
            raise SandboxInfraError(f"docker network rm failed (exit {res.returncode}): {_err(res)}")

    async def _list_networks(self, *filters: str) -> list[tuple[str, str]]:
        """``(name, created label)`` of this prefix's run networks matching the label filters."""
        argv = ["network", "ls", "--filter", f"label={self.label('managed')}=true"]
        for f in filters:
            argv += ["--filter", f"label={f}"]
        argv += ["--format", '{{.Name}}\t{{.Label "' + self.label("created") + '"}}']
        res = await self.cli.check("docker network ls", argv)
        out = []
        for line in res.stdout.decode("utf-8", "replace").splitlines():
            name, _, created = line.partition("\t")
            if name.strip():
                out.append((name.strip(), created.strip()))
        return out

    async def list_run_networks(self) -> list[tuple[str, str]]:
        return await self._list_networks()

    async def sweep(self, cutoff: float) -> int:
        """Remove this prefix's run networks created before ``cutoff``. Never touches the egress
        network, a proxy or networks without this prefix's ``managed`` label."""
        removed = 0
        for name, created in await self.list_run_networks():
            if not created.isdigit() or int(created) > cutoff:
                continue
            try:
                await self.remove_run_network(name)
                removed += 1
            except SandboxInfraError as exc:
                log.warning("sandbox.network_sweep_failed", network=name, error=str(exc))
        return removed

    # -- proxy --------------------------------------------------------------------------------

    async def ensure_proxy(self) -> str | None:
        """Make sure a proxy for the current configuration and image runs; returns its name.
        Idempotent and safe against other workers doing the same concurrently."""
        if self.cfg.mode != "proxy":
            return None
        async with self._lock:
            image_id = await self._ensure_image()
            config_hash = self.config_hash(image_id)
            name = self.proxy_name(config_hash)
            await self._ensure_egress_network()
            state = await self._proxy_state(name)
            if state is not None:
                if not state.owned:
                    raise SandboxInfraError(
                        f"container {name} exists but is not labelled {self.label('proxy')}; refusing to use it",
                        transient=False,
                    )
                if state.status in ("created", "running", "restarting"):
                    # Running, restarting, or just created by another worker that is copying the
                    # config in: wait for it to listen.
                    try:
                        await self._wait_ready(name)
                        return name
                    except SandboxInfraError as exc:
                        log.warning("sandbox.proxy_unhealthy", container=name, error=str(exc))
                # Stopped or broken: remove exactly this instance (by ID, never a fresh one another
                # worker may have created meanwhile under the same name), then create it again.
                await self.cli.remove(state.id)
            await self._create_proxy(name, config_hash, image_id)
            return name

    async def _ensure_image(self) -> str:
        """The proxy image's ID, building (bundled Dockerfile) or pulling the image if missing."""
        return await ensure_image(
            self.cli,
            self.cfg.proxy_image,
            build=self.cfg.proxy_build,
            dockerfile=proxy_dockerfile,
            timeout=self.create_timeout,
            what="sandbox proxy",
        )

    async def _proxy_state(self, name: str) -> _ProxyState | None:
        fmt = '{{.Id}}\t{{index .Config.Labels "' + self.label("proxy") + '"}}\t{{.State.Status}}'
        res = await self.cli.run(["inspect", "--type", "container", "--format", fmt, name])
        if res.returncode != 0:
            if _missing(res):
                return None
            raise SandboxInfraError(f"docker inspect container failed (exit {res.returncode}): {_err(res)}")
        cid, owned, status = [*res.stdout.decode("utf-8", "replace").strip().split("\t"), "", "", ""][:3]
        return _ProxyState(cid, owned == "true", status)

    async def _ensure_egress_network(self) -> None:
        owner = await self.get_label("network", self.egress_name, self.label("egress"))
        if owner == "true":
            return
        if owner is not None:
            raise SandboxInfraError(
                f"network {self.egress_name} exists but is not labelled {self.label('egress')}; refusing to use it",
                transient=False,
            )
        res = await self.cli.run(
            ["network", "create", "--label", f"{self.label('egress')}=true",
             "--opt", "com.docker.network.bridge.enable_icc=false", self.egress_name]
        )  # fmt: skip
        if res.returncode != 0 and b"already exists" not in res.stderr:
            raise SandboxInfraError(f"docker network create (egress) failed (exit {res.returncode}): {_err(res)}")

    def _proxy_create_argv(self, name: str, config_hash: str, image_id: str, *, created: int) -> list[str]:
        cfg = self.cfg
        nofile = cfg.proxy_max_filedescriptors
        return [
            "create",
            "--name", name,
            "--label", f"{self.label('proxy')}=true",
            "--label", f"{self.label('proxy-config')}={config_hash}",
            "--label", f"{self.label('created')}={created}",
            "--user", cfg.proxy_user,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--pids-limit={cfg.proxy_pids_limit}",
            f"--memory={cfg.proxy_memory}",
            f"--memory-swap={cfg.proxy_memory}",
            f"--cpus={cfg.proxy_cpus}",
            f"--ulimit=nofile={nofile}:{nofile}",
            # The proxy sits on every run network and the egress bridge: never route between them
            # (sandboxes can't add routes anyway, they have no CAP_NET_ADMIN; defence in depth).
            # (IPv6 forwarding is left alone: its sysctl is missing on hosts with IPv6 disabled.)
            "--sysctl=net.ipv4.ip_forward=0",
            "--restart=unless-stopped",
            *log_opts(cfg.proxy_log_max_size, cfg.proxy_log_max_file),
            "--network", self.egress_name,
            "--entrypoint", PROXY_BINARY,
            "--", image_id,
            "-f", PROXY_CONFIG_PATH, "-N",
        ]  # fmt: skip

    async def _create_proxy(self, name: str, config_hash: str, image_id: str) -> None:
        res = await self.cli.run(self._proxy_create_argv(name, config_hash, image_id, created=int(self.clock())))
        if res.returncode != 0:
            if b"is already in use" in res.stderr:
                # Another worker process creates the same proxy concurrently: wait until it runs
                # and listens (it may still be copying the config in).
                await self._wait_ready(name)
                return
            raise SandboxInfraError(f"docker create (proxy) failed (exit {res.returncode}): {_err(res)}")
        cid = res.stdout.decode("utf-8", "replace").strip() or name
        try:
            await self.cli.check(
                "docker cp (proxy config)", ["cp", "-", f"{cid}:/"], stdin=_config_tar(self.squid_config)
            )
            await self.cli.check("docker start (proxy)", ["start", cid])
            await self._wait_ready(name)
        except BaseException:
            try:
                await self.cli.remove(cid)
            except SandboxInfraError as exc:
                log.warning("sandbox.proxy_cleanup_failed", error=str(exc))
            raise
        # A proxy that crashed and was recreated lost its run-network connections: restore them.
        for network, _ in await self._list_networks(f"{self.label('proxy-config')}={config_hash}"):
            res = await self._connect(network, name)
            if res.returncode != 0 and b"already exists" not in res.stderr:
                log.warning("sandbox.proxy_reconnect_failed", network=network, error=_err(res))
        log.info("sandbox.proxy_started", container=name, image=self.cfg.proxy_image, image_id=image_id)

    async def _listening(self, name: str) -> bool:
        """True once Squid listens on its port (read from /proc/net, no extra tool needed)."""
        pattern = f":{self.cfg.proxy_port:04X} [0-9A-F]+:[0-9A-F]+ 0A "
        res = await self.cli.run(["exec", name, "grep", "-qE", pattern, "/proc/net/tcp", "/proc/net/tcp6"])
        return res.returncode == 0

    async def _wait_ready(self, name: str) -> None:
        """Poll until the proxy runs and listens, for up to the ready timeout. A container that is
        not (yet) running is waited for too: another worker may be between create and start."""
        deadline = time.monotonic() + self.cfg.proxy_ready_timeout_seconds
        while True:
            if await self._listening(name):
                return
            if time.monotonic() >= deadline:
                logs = await self.cli.run(["logs", "--tail", "20", name])
                tail = (logs.stdout + logs.stderr).decode("utf-8", "replace").strip()[-800:]
                raise SandboxInfraError(f"sandbox proxy {name} did not become ready: {tail}")
            await asyncio.sleep(0.25)

    async def sweep_proxies(self, now: float) -> int:
        """Remove this prefix's proxies that serve no run network and were created more than the
        grace period ago (any configuration: e.g. superseded by a settings change or a rebuilt
        image). Failures are logged per proxy; the sweep goes on."""
        res = await self.cli.check(
            "docker ps (proxies)",
            ["ps", "--all", "--filter", f"label={self.label('proxy')}=true",
             "--format", '{{.ID}}\t{{.Names}}\t{{.Label "' + self.label("created") + '"}}'],
        )  # fmt: skip
        removed = 0
        for line in res.stdout.decode("utf-8", "replace").splitlines():
            cid, name, created = [*line.split("\t"), "", "", ""][:3]
            if not name.startswith(self.proxy_prefix) or not created.isdigit():
                continue
            if int(created) > now - self.cfg.proxy_gc_grace_seconds:
                continue
            nets = await self.cli.run(
                ["inspect", "--type", "container", "--format",
                 "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}", cid]
            )  # fmt: skip
            if nets.returncode != 0 or [n for n in nets.stdout.decode().split() if n != self.egress_name]:
                continue  # serving a run (or gone)
            try:
                await self.cli.remove(cid)
                removed += 1
                log.info("sandbox.proxy_removed", container=name, reason="idle")
            except SandboxInfraError as exc:
                log.warning("sandbox.proxy_sweep_failed", container=name, error=str(exc))
        return removed
