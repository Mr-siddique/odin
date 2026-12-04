"""Docker side of the per-run LLM gateway (ADR-0016): start, collect usage, remove.

The gateway (``odin.gateway.server``) runs in its own hardened container per task run, attached
**only** to the run's internal network (the sandbox reaches it by name, other runs can't reach it)
and reaching the upstream only through the run's egress proxy. So it adds no network position a
sandbox doesn't already have: a sandbox that compromised the gateway would sit on the same run
network, behind the same Squid rules.

The Anthropic key is never in an environment variable, argv, label or the sandbox: it is written
into the *gateway* container with ``docker cp`` (an in-memory tar, file mode 0400, owned by the
gateway's uid, in a 0700 directory) before the container starts, and the gateway deletes the file
once it has read it. The sandbox gets only ``ANTHROPIC_BASE_URL=http://<gateway>:<port>`` and a
dummy ``ANTHROPIC_API_KEY``.

Usage records are appended by the gateway to a JSON-lines file in the container (and printed to
its stdout); ``read_usage`` copies the file out (``docker cp`` → tar parsed in memory), which works
on a running or stopped container and does not depend on the Docker log driver. A request the
gateway admitted but never settled (it died mid-request) is billed at its reservation; if the file
can't be read the caller charges the run's whole LLM budget (``spend_unknown``, QA-6a F3). Every
record carries ``run_id`` and ``seq``, so reporting the same records twice is harmless (the
worker's recorder skips what it already has, ``services.budget.record_usage``).

A gateway is never removed before its records are handed to a ``GatewayUsageSink``
(``LlmGateways.drain``: stop, read, record, remove): the startup sweep and ``create``'s removal of
a leftover use it, so a worker crash no longer loses a run's spend (review M3).
"""

import asyncio
import dataclasses
import importlib.resources
import io
import json
import math
import tarfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from pydantic import SecretStr

from odin.agents.usage import AgentUsage
from odin.config import Settings
from odin.domain.pricing import ModelPrice, price_for
from odin.redaction import printable
from odin.sandbox.archive import single_regular_file
from odin.sandbox.errors import SandboxError, SandboxInfraError
from odin.sandbox.network import ensure_image, log_opts
from odin.sandbox.process import ProcResult

log = structlog.get_logger()

APP_DIR = "/opt/odin-gateway"
RUN_DIR = "/run/odin-gateway"
CONFIG_PATH = f"{RUN_DIR}/config.json"
KEY_PATH = f"{RUN_DIR}/key"
USAGE_PATH = f"{RUN_DIR}/usage.jsonl"
SCRIPT_PATH = f"{APP_DIR}/odin_gateway.py"
# Sent by the sandbox; the gateway drops it and uses the real key. Not a secret.
DUMMY_API_KEY = "odin-llm-gateway-dummy-key"
# ``log_events``: the gateway's own log (``server.LOG_KEY``); accounting kinds are read from the
# usage file instead (``read_usage``).
LOG_KIND_KEY = "odin_gateway"
ACCOUNTING_LOG_KINDS = frozenset({"started", "usage", "unbilled", "budget_stop"})
BUDGET_STOP_KIND = "budget_stop"
LOG_EVENTS_TAIL = 2000
LOG_EVENTS_BYTES = 4 * 1024 * 1024
# ~200k records. The gateway stops admitting before its file reaches it (``usage_file_limit``).
MAX_USAGE_BYTES = 64 * 1024 * 1024


def gateway_dockerfile() -> bytes:
    return importlib.resources.files("odin.gateway").joinpath("Dockerfile").read_bytes()


def gateway_sources() -> dict[str, bytes]:
    """The files copied into every gateway container (stdlib-only modules of this package)."""
    return {
        "odin_gateway.py": importlib.resources.files("odin.gateway").joinpath("server.py").read_bytes(),
        "odin_pricing.py": importlib.resources.files("odin.domain").joinpath("pricing.py").read_bytes(),
    }


@dataclass(frozen=True)
class GatewayConfig:
    """Everything operational from ``Settings`` (``ODIN_GATEWAY_*``, ``ODIN_DEVELOPER_*``,
    ``ODIN_MODEL_PRICES``, ``ODIN_ANTHROPIC_BASE_URL``)."""

    image: str
    build: bool
    uid: int
    gid: int
    port: int
    memory: str
    cpus: float
    pids_limit: int
    ready_timeout_seconds: float
    max_concurrent: int
    max_open_requests: int
    max_request_bytes: int
    max_output_tokens: int
    min_output_tokens: int
    retry_after_seconds: int
    admission_timeout_seconds: float
    upstream_timeout_seconds: float
    drain_timeout_seconds: float
    upstream_url: str
    allowed_models: tuple[str, ...]
    allowed_betas: tuple[str, ...]
    refused_tool_types: tuple[str, ...]
    prices: Mapping[str, ModelPrice]
    # ``--log-opt max-size`` / ``max-file`` of the json-file log driver; empty size = Docker's default.
    log_max_size: str = ""
    log_max_file: int = 3
    # Tests only (a plain-HTTP fake upstream); from_settings never sets it.
    allow_insecure_upstream: bool = False

    def __post_init__(self) -> None:
        if not self.upstream_url.startswith("https://") and not self.allow_insecure_upstream:
            raise ValueError("ODIN_ANTHROPIC_BASE_URL must be https for the LLM gateway")
        for model in self.allowed_models:
            price_for(model, self.prices)

    @classmethod
    def from_settings(cls, settings: Settings) -> "GatewayConfig":
        return cls(
            image=settings.gateway_image,
            build=settings.gateway_build,
            uid=settings.gateway_uid,
            gid=settings.gateway_gid,
            port=settings.gateway_port,
            memory=settings.gateway_memory,
            cpus=settings.gateway_cpus,
            pids_limit=settings.gateway_pids_limit,
            ready_timeout_seconds=settings.gateway_ready_timeout_seconds,
            max_concurrent=settings.gateway_max_concurrent_requests,
            max_open_requests=settings.gateway_max_open_requests,
            max_request_bytes=settings.gateway_max_request_bytes,
            max_output_tokens=settings.gateway_max_output_tokens,
            min_output_tokens=settings.gateway_min_output_tokens,
            retry_after_seconds=settings.gateway_retry_after_seconds,
            admission_timeout_seconds=settings.gateway_admission_timeout_seconds,
            upstream_timeout_seconds=settings.gateway_upstream_timeout_seconds,
            drain_timeout_seconds=settings.gateway_drain_timeout_seconds,
            upstream_url=settings.anthropic_base_url,
            allowed_models=settings.developer_models(),
            allowed_betas=settings.gateway_allowed_betas,
            refused_tool_types=settings.gateway_refused_tool_types,
            prices=settings.price_table(),
            log_max_size=settings.gateway_log_max_size,
            log_max_file=settings.gateway_log_max_file,
        )

    def runtime_config(self, *, budget_usd: float, proxy: str, run_id: str) -> dict[str, Any]:
        """The JSON the gateway reads at startup. No key in it."""
        return {
            "upstream": self.upstream_url,
            "allow_insecure_upstream": self.allow_insecure_upstream,
            "proxy": proxy,
            "budget_usd": budget_usd,
            "prices": {m: p.as_dict() for m, p in self.prices.items()},
            "allowed_models": list(self.allowed_models),
            "allowed_betas": list(self.allowed_betas),
            "refused_tool_types": list(self.refused_tool_types),
            "max_concurrent": self.max_concurrent,
            "max_open_requests": self.max_open_requests,
            "max_request_bytes": self.max_request_bytes,
            "max_output_tokens": self.max_output_tokens,
            "min_output_tokens": self.min_output_tokens,
            "retry_after_seconds": self.retry_after_seconds,
            "admission_timeout": self.admission_timeout_seconds,
            "upstream_timeout": self.upstream_timeout_seconds,
            "drain_timeout": self.drain_timeout_seconds,
            "port": self.port,
            "usage_file": USAGE_PATH,
            "usage_file_limit": MAX_USAGE_BYTES,
            "key_file": KEY_PATH,
            "run_id": run_id,
        }


# ``GatewayUsage.basis``: how its cost was established. The first three come from the gateway.
METERED = "metered"  # the API's usage
CONSERVATIVE = "conservative"  # sent, usage never arrived: input + max_tokens output
STREAM_ERROR = "stream_error"  # the stream ended in an SSE error event: billed like conservative
UNSETTLED = "unsettled"  # admitted, never settled (gateway died, or still in flight): its reservation
SPEND_UNKNOWN = "spend_unknown"  # records unreadable: the run's whole LLM budget, one record (seq 0)
GATEWAY_BASES = frozenset({METERED, CONSERVATIVE, STREAM_ERROR})
# Stand-ins that real records replace when they arrive later (``services.budget.record_usage``).
PROVISIONAL_BASES = frozenset({UNSETTLED, SPEND_UNKNOWN})


@dataclass(frozen=True)
class GatewayUsage:
    """One metered request, as reported by the gateway (or a conservative stand-in for records
    that could not be read: ``estimated`` and ``basis`` say so)."""

    seq: int
    model: str
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int
    cache_creation_1h_input_tokens: int
    cache_read_input_tokens: int
    cost_usd: float
    total_usd: float
    status: int
    complete: bool
    stop_reason: str | None
    request_id: str | None
    estimated: bool = False
    basis: str = METERED
    run_id: str = ""

    def as_agent_usage(self, role: str = "developer") -> AgentUsage:
        """For ``agents.usage.report_usage`` (the worker writes the ``agent.usage`` event)."""
        return AgentUsage(
            role=role,
            model=self.model,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens,
            cache_creation_1h_input_tokens=self.cache_creation_1h_input_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens,
            stop_reason=self.stop_reason,
            request_id=self.request_id,
            cost_usd=self.cost_usd,
            estimated=self.estimated,
            estimate_basis=None if self.basis == METERED and not self.estimated else self.basis,
            run_id=self.run_id or None,
            seq=self.seq,
            basis=self.basis,
        )

    @classmethod
    def stand_in(cls, model: str, cost_usd: float, basis: str, run_id: str = "") -> "GatewayUsage":
        """A conservative record standing in for usage that could not be read."""
        return cls(
            seq=0, model=model, input_tokens=0, output_tokens=0, cache_creation_input_tokens=0,
            cache_creation_1h_input_tokens=0, cache_read_input_tokens=0, cost_usd=cost_usd, total_usd=cost_usd,
            status=0, complete=False, stop_reason=None, request_id=None, estimated=True, basis=basis, run_id=run_id,
        )  # fmt: skip


# Hands a gateway's records to whoever records them (the worker: ``agent.usage`` events), as
# ``(task_id, run_id, records)``. Must raise if they were not recorded: the gateway is then kept.
GatewayUsageSink = Callable[[int, str, Sequence[GatewayUsage]], Awaitable[None]]


def _int(v: object) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _num(v: object) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0 else 0.0


def parse_usage_lines(data: bytes, run_id: str = "") -> list[GatewayUsage]:
    """Usage records from the gateway's JSON-lines output (other lines ignored; dedup by ``seq``),
    attributed to ``run_id`` (Odin's, not whatever the file says).
    A ``started`` request with neither a ``usage`` nor an ``unbilled`` record (the gateway died
    while it was in flight) is billed at its reservation (``basis=unsettled``). The gateway is
    Odin's code, but its container sat on a network with untrusted code: every field is
    type-checked, nothing is trusted beyond numbers and short strings."""
    out: dict[int, GatewayUsage] = {}
    started: dict[int, tuple[str, float]] = {}
    unbilled: set[int] = set()
    for line in data.decode("utf-8", "replace").splitlines():
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("odin_gateway")
        seq = _int(rec.get("seq"))
        model = rec.get("model")
        if kind == "unbilled" and seq:
            unbilled.add(seq)
            continue
        if kind not in ("usage", "started") or not seq or not isinstance(model, str) or len(model) > 100:
            continue
        if kind == "started":
            started[seq] = (model, _num(rec.get("reserve_usd")))
            continue
        stop = rec.get("stop_reason")
        rid = rec.get("request_id")
        basis = rec.get("basis", METERED)  # (a record without one predates the field)
        estimated = rec.get("estimated") is True
        if basis not in GATEWAY_BASES:
            basis, estimated = CONSERVATIVE, True
        out[seq] = GatewayUsage(
            seq=seq,
            model=model,
            input_tokens=_int(rec.get("input_tokens")),
            output_tokens=_int(rec.get("output_tokens")),
            cache_creation_input_tokens=_int(rec.get("cache_creation_input_tokens")),
            cache_creation_1h_input_tokens=_int(rec.get("cache_creation_1h_input_tokens")),
            cache_read_input_tokens=_int(rec.get("cache_read_input_tokens")),
            cost_usd=_num(rec.get("cost_usd")),
            total_usd=_num(rec.get("total_usd")),
            status=_int(rec.get("status")),
            complete=rec.get("complete") is True,
            stop_reason=stop if isinstance(stop, str) and len(stop) <= 40 else None,
            request_id=rid if isinstance(rid, str) and len(rid) <= 128 else None,
            estimated=estimated or basis != METERED,
            basis=basis,
            run_id=run_id,
        )
    for seq, (model, reserve) in started.items():
        if seq not in out and seq not in unbilled:
            out[seq] = dataclasses.replace(GatewayUsage.stand_in(model, reserve, UNSETTLED, run_id), seq=seq)
    return [out[k] for k in sorted(out)]


@dataclass(frozen=True)
class GatewayLedger:
    """What the gateway's usage file says (``LlmGateways.read_ledger``)."""

    usage: list[GatewayUsage]
    # ``parse_budget_stop``: the gateway's first budget refusal, None if it never refused for budget.
    budget_stop: dict[str, object] | None = None


def parse_budget_stop(data: bytes) -> dict[str, object] | None:
    """The gateway's durable record of its first budget refusal (``budget_stop``, QA-6b F3) as a
    log-style event ``{"event": "budget_stop", "status": 402, "reason": ...}``; None if there is
    none. Type-checked like every other gateway field."""
    for line in data.decode("utf-8", "replace").splitlines():
        if BUDGET_STOP_KIND not in line:
            continue
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(rec, dict) or rec.get(LOG_KIND_KEY) != BUDGET_STOP_KIND:
            continue
        status, reason = rec.get("status"), rec.get("reason")
        if isinstance(status, int) and not isinstance(status, bool) and isinstance(reason, str):
            return {"event": BUDGET_STOP_KIND, "status": status, "reason": printable(reason)[:40]}
    return None


def _gateway_tar(cfg: GatewayConfig, *, runtime: Mapping[str, Any], api_key: str) -> bytes:
    """Scripts (root-owned, read-only), the config and the key (gateway uid, 0400, in a 0700 dir)."""
    buf = io.BytesIO()
    now = int(time.time())

    def add(path: str, data: bytes | None, mode: int, uid: int, gid: int) -> None:
        ti = tarfile.TarInfo(path.lstrip("/"))
        ti.mtime, ti.mode, ti.uid, ti.gid = now, mode, uid, gid
        if data is None:
            ti.type = tarfile.DIRTYPE
            tar.addfile(ti)
        else:
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))

    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        add(APP_DIR, None, 0o755, 0, 0)
        for name, data in gateway_sources().items():
            add(f"{APP_DIR}/{name}", data, 0o444, 0, 0)
        add(RUN_DIR, None, 0o700, cfg.uid, cfg.gid)
        add(CONFIG_PATH, json.dumps(runtime).encode(), 0o400, cfg.uid, cfg.gid)
        add(KEY_PATH, api_key.encode(), 0o400, cfg.uid, cfg.gid)
    return buf.getvalue()


class _Docker(Protocol):
    async def run(
        self,
        args: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout: float | None = None,
        output_limit: int | None = None,
    ) -> ProcResult: ...
    async def check(self, what: str, args: Sequence[str], *, stdin: bytes | None = None) -> ProcResult: ...
    async def remove(self, name: str) -> None: ...


def _err(res: ProcResult) -> str:
    return res.stderr.decode("utf-8", "replace").strip()[-500:]


class LlmGateways:
    """Starts and removes per-run gateway containers for one label prefix."""

    def __init__(
        self,
        cli: _Docker,
        cfg: GatewayConfig,
        *,
        label_prefix: str,
        create_timeout: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cli = cli
        self.cfg = cfg
        self.prefix = label_prefix
        self.create_timeout = create_timeout
        self.clock = clock

    def label(self, name: str) -> str:
        return f"{self.prefix}.{name}"

    def name(self, task_id: int, run_id: str) -> str:
        return f"{self.prefix}-gateway-{task_id}-{run_id}"

    def sandbox_env(self, name: str) -> dict[str, str]:
        """What the sandbox needs to use the gateway. No secret in it."""
        return {"ANTHROPIC_BASE_URL": f"http://{name}:{self.cfg.port}", "ANTHROPIC_API_KEY": DUMMY_API_KEY}

    def create_argv(
        self, name: str, task_id: int, network: str, image_id: str, *, run_id: str = "", budget_usd: float = 0.0
    ) -> list[str]:
        cfg = self.cfg
        # json-file with rotation: a chatty gateway can't fill the Docker host's disk with logs.
        logs = log_opts(cfg.log_max_size, cfg.log_max_file)
        return [
            "create",
            "--name", name,
            "--label", f"{self.label('managed')}=true",
            "--label", f"{self.label('gateway')}=true",
            "--label", f"{self.label('task')}={task_id}",
            # So the sweep can attribute (and, unreadable, conservatively charge) its records.
            "--label", f"{self.label('run')}={run_id}",
            "--label", f"{self.label('budget')}={budget_usd:.8f}",
            "--label", f"{self.label('created')}={int(self.clock())}",
            *logs,
            "--user", f"{cfg.uid}:{cfg.gid}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--pids-limit={cfg.pids_limit}",
            f"--memory={cfg.memory}",
            f"--memory-swap={cfg.memory}",
            f"--cpus={cfg.cpus}",
            "--ulimit=nofile=4096:4096",
            # On the run network only; it must never route anything (defence in depth).
            "--sysctl=net.ipv4.ip_forward=0",
            f"--network={network}",
            "--init",
            "--entrypoint", "python3",
            "--", image_id,
            "-E", "-s", "-B", SCRIPT_PATH, CONFIG_PATH,
        ]  # fmt: skip

    async def _owned(self, name: str) -> bool | None:
        """True: ours (managed + gateway labels); False: someone else's; None: missing."""
        fmt = (
            '{{index .Config.Labels "' + self.label("managed") + '"}} '
            '{{index .Config.Labels "' + self.label("gateway") + '"}}'
        )
        res = await self.cli.run(["inspect", "--type", "container", "--format", fmt, name])
        if res.returncode != 0:
            if b"No such" in res.stderr or b"not found" in res.stderr:
                return None
            raise SandboxInfraError(f"docker inspect (gateway) failed (exit {res.returncode}): {_err(res)}")
        return res.stdout.decode("utf-8", "replace").split() == ["true", "true"]

    async def remove(self, name: str) -> None:
        """Remove the gateway container, only if it carries our labels; missing is fine."""
        owned = await self._owned(name)
        if owned is None:
            return
        if not owned:
            raise SandboxInfraError(
                f"container {name} exists but is not labelled as {self.prefix}'s gateway; refusing to remove it",
                transient=False,
            )
        await self.cli.remove(name)

    async def start(
        self,
        name: str,
        *,
        task_id: int,
        network: str,
        proxy: str,
        proxy_port: int,
        budget_usd: float,
        api_key: SecretStr,
        run_id: str = "",
        sink: GatewayUsageSink | None = None,
    ) -> None:
        """Create, configure and start the gateway, and wait until it listens. On failure nothing
        is left behind."""
        key = api_key.get_secret_value().strip()
        if not key:
            raise SandboxInfraError("the LLM gateway needs ODIN_ANTHROPIC_API_KEY", transient=False)
        image_id = await ensure_image(
            self.cli,
            self.cfg.image,
            build=self.cfg.build,
            dockerfile=gateway_dockerfile,
            timeout=self.create_timeout,
            what="LLM gateway",
        )
        # A leftover from a crashed run with the same name (only if ours): its records first.
        if not await self.drain(name, sink=sink, task_id=task_id, run_id=run_id):
            raise SandboxInfraError(f"leftover LLM gateway {name} could not be collected; not replacing it")
        budget = max(0.0, budget_usd)
        runtime = self.cfg.runtime_config(budget_usd=budget, proxy=f"{proxy}:{proxy_port}", run_id=run_id)
        res = await self.cli.run(self.create_argv(name, task_id, network, image_id, run_id=run_id, budget_usd=budget))
        if res.returncode != 0:
            raise SandboxInfraError(f"docker create (gateway) failed (exit {res.returncode}): {_err(res)}")
        try:
            await self.cli.check(
                "docker cp (gateway files)",
                # Plain ``docker cp`` keeps the tar's owners (root scripts, gateway-owned key and
                # config); ``--archive`` would chown everything to the gateway user (QA-6b F2).
                ["cp", "-", f"{name}:/"],
                stdin=_gateway_tar(self.cfg, runtime=runtime, api_key=key),
            )
            await self.cli.check("docker start (gateway)", ["start", name])
            await self._wait_ready(name)
        except BaseException:
            try:
                await self.cli.remove(name)
            except SandboxError as exc:
                log.warning("sandbox.gateway_cleanup_failed", container=name, error=str(exc))
            raise
        log.info("sandbox.gateway_started", container=name, task_id=task_id, budget_usd=round(budget_usd, 6))

    async def _wait_ready(self, name: str) -> None:
        pattern = f":{self.cfg.port:04X} [0-9A-F]+:[0-9A-F]+ 0A "
        deadline = time.monotonic() + self.cfg.ready_timeout_seconds
        while True:
            res = await self.cli.run(["exec", name, "grep", "-qE", pattern, "/proc/net/tcp", "/proc/net/tcp6"])
            if res.returncode == 0:
                return
            running = await self.cli.run(["inspect", "--type", "container", "--format", "{{.State.Running}}", name])
            if time.monotonic() >= deadline or running.stdout.strip() == b"false":
                logs = await self.cli.run(["logs", "--tail", "20", name])
                tail = (logs.stdout + logs.stderr).decode("utf-8", "replace").strip()[-800:]
                raise SandboxInfraError(f"LLM gateway {name} did not become ready: {tail}")
            await asyncio.sleep(0.2)

    async def _copy_out(self, name: str, path: str, limit: int) -> bytes | None:
        """A file from the gateway container (running or stopped); None if the file does not exist.
        Raises ``SandboxError`` otherwise (container missing, docker failure, too large)."""
        res = await self.cli.run(["cp", f"{name}:{path}", "-"], output_limit=limit + 64 * 1024)
        if res.returncode != 0:
            # Only a missing *file* means "nothing recorded yet"; a missing container is an error
            # (its records are gone, not zero).
            if b"Could not find the file" in res.stderr or b"no such file or directory" in res.stderr:
                return None
            raise SandboxInfraError(f"docker cp (gateway {path}) failed (exit {res.returncode}): {_err(res)}")
        if res.stdout_dropped:
            raise SandboxError(f"gateway file {path} too large", transient=False)
        return single_regular_file(res.stdout, limit)

    async def read_ledger(self, name: str, run_id: str = "") -> GatewayLedger:
        """The gateway's usage file in **one** read (review 6b L5): its usage records so far ([] if
        it made no metered request yet), attributed to ``run_id``, and its ``budget_stop`` record
        (None if it never refused for budget reasons). Raises ``SandboxError`` if the file can't be
        read (docker failure, missing container, too large): the caller charges the run's whole
        budget (``spend_unknown``), never zero."""
        try:
            data = await self._copy_out(name, USAGE_PATH, MAX_USAGE_BYTES)
        except SandboxError as exc:
            log.error("sandbox.gateway_usage_unreadable", container=name, error=str(exc))
            raise
        if data is None:
            return GatewayLedger(usage=[])
        return GatewayLedger(usage=parse_usage_lines(data, run_id), budget_stop=parse_budget_stop(data))

    async def read_usage(self, name: str, run_id: str = "") -> list[GatewayUsage]:
        """``read_ledger``'s usage records."""
        return (await self.read_ledger(name, run_id)).usage

    async def log_events(self, name: str, *, tail: int = LOG_EVENTS_TAIL) -> list[dict[str, object]]:
        """The gateway's non-accounting log events (``refused``, ``betas_stripped``,
        ``max_tokens_lowered``, ``internal_error``, ...) among its last ``tail`` log lines, oldest
        first. Read from ``docker logs`` (the gateway's stdout, which the sandbox cannot write).
        Every field is type-checked: only ints and short strings (lists of them) are kept."""
        res = await self.cli.run(["logs", "--tail", str(tail), name], output_limit=LOG_EVENTS_BYTES)
        if res.returncode != 0:
            raise SandboxInfraError(f"docker logs (gateway) failed (exit {res.returncode}): {_err(res)}")
        events: list[dict[str, object]] = []
        for line in res.stdout.decode("utf-8", "replace").splitlines():
            if not line.startswith("{"):
                continue
            try:
                raw = json.loads(line)
            except ValueError:
                continue
            if not isinstance(raw, dict):
                continue
            kind = raw.get(LOG_KIND_KEY)
            if not isinstance(kind, str) or kind in ACCOUNTING_LOG_KINDS or len(kind) > 40:
                continue
            event: dict[str, object] = {"event": kind}
            for key, value in raw.items():
                if key == LOG_KIND_KEY or not isinstance(key, str) or len(key) > 40:
                    continue
                if isinstance(value, int) and not isinstance(value, bool):
                    event[key] = value
                elif isinstance(value, str):
                    event[key] = printable(value)[:200]
                elif isinstance(value, list):
                    event[key] = [printable(v)[:100] for v in value if isinstance(v, str)][:20]
            events.append(event)
        return events

    def spend_unknown(self, run_id: str, budget_usd: float) -> GatewayUsage:
        """The stand-in for unreadable records: the run's whole LLM budget (QA-6a F3)."""
        return GatewayUsage.stand_in(self.cfg.allowed_models[0], budget_usd, SPEND_UNKNOWN, run_id)

    async def _labels(self, name: str) -> dict[str, str] | None:
        """The container's labels; None if it does not exist."""
        res = await self.cli.run(["inspect", "--type", "container", "--format", "{{json .Config.Labels}}", name])
        if res.returncode != 0:
            if b"No such" in res.stderr or b"not found" in res.stderr:
                return None
            raise SandboxInfraError(f"docker inspect (gateway) failed (exit {res.returncode}): {_err(res)}")
        try:
            labels = json.loads(res.stdout or b"null")
        except ValueError:
            labels = None
        if not isinstance(labels, dict):
            return {}
        return {str(k): str(v) for k, v in labels.items()}

    async def drain(
        self,
        name: str,
        *,
        sink: GatewayUsageSink | None,
        task_id: int | None = None,
        run_id: str | None = None,
    ) -> bool:
        """Retire a gateway without losing its spend (review M3): stop it (no new records, the key
        leaves memory), read its records, hand them to ``sink``, then remove it. ``task_id`` /
        ``run_id`` / the budget come from its labels (the arguments are fallbacks). Unreadable
        records become one ``spend_unknown`` record (the budget label). Returns True if the gateway
        is gone (or never existed); False if it was kept, stopped, because its spend could not be
        recorded (no attributable task, no budget label, or the sink failed): a later sweep
        retries. Without a sink (tests, tools) the records are only logged. Refuses (raises) for a
        container that is not this prefix's gateway."""
        labels = await self._labels(name)
        if labels is None:
            return True
        if labels.get(self.label("managed")) != "true" or labels.get(self.label("gateway")) != "true":
            raise SandboxInfraError(
                f"container {name} exists but is not labelled as {self.prefix}'s gateway; refusing to remove it",
                transient=False,
            )
        task_label = labels.get(self.label("task"), "")
        task = int(task_label) if task_label.isdigit() else task_id
        run = labels.get(self.label("run")) or run_id or ""
        try:
            budget: float | None = float(labels.get(self.label("budget"), ""))
        except ValueError:
            budget = None
        res = await self.cli.run(["stop", "--time", "5", name])
        if res.returncode != 0 and b"No such" not in res.stderr:
            log.warning("sandbox.gateway_stop_failed", container=name, error=_err(res))
        try:
            records = await self.read_usage(name, run)
        except SandboxError as exc:
            if budget is None or not math.isfinite(budget) or budget < 0:
                log.error("sandbox.gateway_kept", container=name, reason="unreadable, no budget label", error=str(exc))
                return False
            records = [self.spend_unknown(run, budget)]
        if records:
            if sink is None:
                total = round(sum(r.cost_usd for r in records), 8)
                log.error("sandbox.gateway_usage_unrecorded", container=name, records=len(records), total_usd=total)
            elif task is None:
                log.error("sandbox.gateway_kept", container=name, reason="no task label")
                return False
            else:
                try:
                    await sink(task, run, records)
                except Exception as exc:
                    log.error("sandbox.gateway_kept", container=name, reason="usage not recorded", error=repr(exc))
                    return False
        await self.cli.remove(name)
        log.info("sandbox.gateway_drained", container=name, task_id=task, run_id=run, records=len(records))
        return True

    async def stop(self, name: str) -> None:
        """Stop the gateway (its process, and the key in its memory, are gone) but keep the
        container, so its files can still be copied out later or by the sweep's operator."""
        res = await self.cli.run(["stop", "--time", "5", name])
        if res.returncode != 0:
            raise SandboxInfraError(f"docker stop (gateway) failed (exit {res.returncode}): {_err(res)}")
