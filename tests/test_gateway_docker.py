# ruff: noqa: S603, S607, S108, ASYNC221
"""Docker integration tests for the per-run LLM gateway (ADR-0016). Marked ``docker``; excluded by
default, run with ``uv run pytest -q -m "docker or online"``. Skipped unless ``docker info`` works.

**No real Anthropic call is ever made.** The gateway's upstream is a fake Messages API: a small
Python server in its own container on a test network that only the (test) egress proxy is attached
to, reached exactly like the real API (CONNECT through Squid). For that, the test proxy allows port
8080 and blocks only an unrelated range (TEST-NET-3), since the fake has a private Docker address.
The isolation test uses the default proxy rules and a gateway whose upstream is never called.

Builds ``odin-llm-gateway:py3.12-trixie`` (needs Docker Hub + Debian mirrors) if it is missing.
"""

import dataclasses
import io
import json
import subprocess
import tarfile
import textwrap
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from odin.config import Settings
from odin.sandbox.clone import CloneSource
from odin.sandbox.detect import SandboxOverrides
from odin.sandbox.docker import DockerSandbox, DockerWorkspace, SandboxConfig
from odin.sandbox.gateway import DUMMY_API_KEY, GatewayConfig
from odin.sandbox.protocols import WorkspaceSpec
from tests.test_sandbox_docker import IMAGE, PREFIX, _docker_available, _git

pytestmark = [pytest.mark.docker, pytest.mark.skipif(not _docker_available(), reason="Docker is not available")]

KEY = "sk-ant-api03-odintest-" + uuid.uuid4().hex + "-not-a-real-key"
SONNET = "claude-sonnet-5-5"
USAGE = {
    "input_tokens": 1000,
    "output_tokens": 500,
    "cache_creation_input_tokens": 2000,
    "cache_read_input_tokens": 10000,
    "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 1000},
}
COST = 0.0145  # Sonnet 5.5 prices, see test_gateway.py

FAKE_UPSTREAM = textwrap.dedent(
    """
    import json, sys, time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    USAGE = json.loads(sys.argv[1])

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            print(json.dumps({"path": self.path, "x_api_key": self.headers.get("x-api-key"),
                              "authorization": self.headers.get("authorization"),
                              "beta": self.headers.get("anthropic-beta")}), flush=True)
            if (body.get("metadata") or {}).get("user_id") == "slow":
                time.sleep(60)  # a request in flight while the test kills the gateway
            if body.get("stream"):
                start = {"type": "message_start", "message": {"id": "m", "usage": dict(USAGE, output_tokens=1)}}
                events = [("message_start", start),
                          ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                                             "usage": {"output_tokens": USAGE["output_tokens"]}}),
                          ("message_stop", {"type": "message_stop"})]
                data = "".join(f"event: {e}\\ndata: {json.dumps(d)}\\n\\n" for e, d in events).encode()
                ctype = "text/event-stream"
            else:
                data = json.dumps({"id": "m", "type": "message", "stop_reason": "end_turn", "usage": USAGE,
                                   "content": [{"type": "text", "text": "hello from fake"}]}).encode()
                ctype = "application/json"
            self.send_response(200)
            self.send_header("content-type", ctype)
            self.send_header("request-id", "req_fake")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
    """
)


def _docker(*args: str, check: bool = True) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check).stdout.strip()


def _origin(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "README.md").write_text("hello\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "init")
    return origin


def _settings(tmp_path: Path, **kw: Any) -> Settings:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        sandbox_tmp_dir=str(staging),
        sandbox_memory="512m",
        sandbox_cpus=1.0,
        sandbox_pids_limit=128,
        sandbox_label_prefix=PREFIX,
        # Pinned: these tests were written for the pre-chunk-7 defaults (Sonnet, $1).
        **({"default_model": "claude-sonnet-5-5", "task_budget_usd": 1.0} | kw),
    )


def _spec(origin: Path, budget: float | None, task_id: int = 999_998) -> WorkspaceSpec:
    return WorkspaceSpec(
        task_id=task_id,
        run_id="g" + uuid.uuid4().hex[:12],
        issue_number=5,
        default_branch="main",
        source=CloneSource(url=origin.as_uri()),
        overrides=SandboxOverrides(image=IMAGE),
        llm_budget_usd=budget,
    )


@dataclasses.dataclass
class FakeUpstream:
    name: str
    network: str

    def requests(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in _docker("logs", self.name).splitlines() if line.startswith("{")]


@pytest.fixture
async def fake_upstream(tmp_path: Path) -> AsyncIterator[FakeUpstream]:
    """A fake Messages API container on its own test network (no real API, ever)."""
    settings = _settings(tmp_path)
    image = settings.gateway_image  # has python3; built by Odin if missing
    sb = DockerSandbox(SandboxConfig.from_settings(settings), worker_id="pytest")
    assert sb.gateways is not None
    from odin.sandbox.gateway import gateway_dockerfile
    from odin.sandbox.network import ensure_image

    await ensure_image(sb.cli, image, build=True, dockerfile=gateway_dockerfile, timeout=900, what="test")
    suffix = uuid.uuid4().hex[:8]
    name = network = f"{PREFIX}-fakeup-{suffix}"
    _docker("network", "create", "--label", f"{PREFIX}.test=true", network)
    _docker("create", "--name", name, "--label", f"{PREFIX}.test=true", "--network", network,
            "--entrypoint", "python3", image, "-u", "/tmp/fake.py", json.dumps(USAGE))  # fmt: skip
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        data = FAKE_UPSTREAM.encode()
        ti = tarfile.TarInfo("tmp/fake.py")
        ti.size, ti.mode = len(data), 0o644
        tar.addfile(ti, io.BytesIO(data))
    subprocess.run(["docker", "cp", "-", f"{name}:/"], input=buf.getvalue(), check=True, capture_output=True)
    _docker("start", name)
    try:
        yield FakeUpstream(name, network)
    finally:
        _docker("rm", "-f", name, check=False)
        for proxy in _docker("network", "inspect", "-f", "{{range .Containers}}{{.Name}} {{end}}", network).split():
            _docker("network", "disconnect", "-f", network, proxy, check=False)
        _docker("network", "rm", network, check=False)


async def _gateway_sandbox(
    tmp_path: Path, fake: FakeUpstream, *, budget: float
) -> tuple[DockerSandbox, DockerWorkspace]:
    settings = _settings(
        tmp_path,
        sandbox_proxy_allowed_ports=[80, 443, 8080],
        sandbox_proxy_connect_ports=[443, 8080],
        sandbox_proxy_blocked_cidrs=["203.0.113.0/24"],
        anthropic_api_key=SecretStr(KEY),
    )
    config = SandboxConfig.from_settings(settings)
    gw_cfg = dataclasses.replace(
        GatewayConfig.from_settings(settings),
        upstream_url=f"http://{fake.name}:8080",
        allow_insecure_upstream=True,
    )
    sb = DockerSandbox(dataclasses.replace(config, gateway=gw_cfg), worker_id="pytest:gw",
                       anthropic_api_key=settings.anthropic_api_key)  # fmt: skip
    proxy = await sb.networks.ensure_proxy()
    assert proxy is not None
    _docker("network", "connect", fake.network, proxy)  # the fake sits "on the internet side"
    ws = await sb.create(_spec(_origin(tmp_path), budget))
    return sb, ws


CURL = (
    'curl -sS -m 30 -o /tmp/out -w "%{http_code}" -H "x-api-key: $ANTHROPIC_API_KEY" '
    '-H "anthropic-version: 2023-06-01" -H "content-type: application/json" '
    '-H "anthropic-beta: claude-code-20250219,mcp-client-2025-04-04" '
)


def _post(path: str, body: dict[str, Any]) -> str:
    return CURL + f"--data '{json.dumps(body)}' \"$ANTHROPIC_BASE_URL{path}\"; echo; cat /tmp/out"


MSG = {"model": SONNET, "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}


async def test_gateway_injects_key_meters_and_enforces_budget(tmp_path: Path, fake_upstream: FakeUpstream) -> None:
    _, ws = await _gateway_sandbox(tmp_path, fake_upstream, budget=0.02)
    gateway = ws.llm_gateway
    assert gateway is not None
    try:
        # 1. A request from the sandbox reaches the fake upstream with the real key injected.
        r = await ws.exec(_post("/v1/messages?beta=true", MSG))
        assert r.ok, r.stderr
        status, _, out = r.stdout.partition("\n")
        assert status == "200" and "hello from fake" in out and KEY not in out
        (seen,) = fake_upstream.requests()
        assert seen["x_api_key"] == KEY and seen["authorization"] is None
        assert seen["path"] == "/v1/messages?beta=true" and seen["beta"] == "claude-code-20250219"

        # 2. Streaming through the gateway.
        r = await ws.exec(_post("/v1/messages", {**MSG, "stream": True}))
        status, _, out = r.stdout.partition("\n")
        assert status == "200" and "event: message_stop" in out

        # 3. Budget: 2 x $0.0145 >= $0.02, so the third request is refused and never forwarded.
        r = await ws.exec(_post("/v1/messages", MSG))
        status, _, out = r.stdout.partition("\n")
        assert status == "402" and json.loads(out)["error"]["type"] == "billing_error"
        assert len(fake_upstream.requests()) == 2

        # 4. Other endpoints and models are refused at the gateway.
        r = await ws.exec(_post("/v1/files", MSG))
        assert r.stdout.startswith("404")
        r = await ws.exec(_post("/v1/messages", {**MSG, "model": "claude-opus-5-5"}))
        assert r.stdout.startswith("400")
        assert len(fake_upstream.requests()) == 2

        usage = await ws.llm_usage()
        assert [u.seq for u in usage] == [1, 2]
        assert usage[0].cost_usd == pytest.approx(COST) and usage[1].total_usd == pytest.approx(2 * COST)
        assert usage[0].request_id == "req_fake" and usage[1].output_tokens == 500

        # 5. The sandbox cannot read the key: not in its env, any process environment, its files,
        #    or what Docker knows about it.
        env = await ws.exec("env; cat /proc/*/environ 2>/dev/null | tr '\\0' '\\n'")
        assert KEY not in env.stdout and f"ANTHROPIC_API_KEY={DUMMY_API_KEY}" in env.stdout
        grep = await ws.exec(f"grep -rl -e '{KEY}' /etc /home /workspace /tmp /run /var 2>/dev/null; true")
        assert grep.stdout.strip() == ""
        assert KEY not in _docker("inspect", ws.name)
        # Nor is it visible from the gateway's own metadata, logs or filesystem afterwards.
        assert KEY not in _docker("inspect", gateway)
        assert KEY not in _docker("logs", gateway)
        files = _docker("exec", gateway, "ls", "-la", "/run/odin-gateway")
        assert " key" not in files and "config.json" in files
        assert _docker("exec", gateway, "id", "-u") == "10001"
        caps = _docker("exec", gateway, "grep", "-E", "^(CapEff|NoNewPrivs)", "/proc/1/status")
        assert "CapEff:\t0000000000000000" in caps and "NoNewPrivs:\t1" in caps
        # The gateway sits on the run network only (no egress bridge, no host network).
        nets = _docker("inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}", gateway)
        assert nets.split() == [f"{PREFIX}-run-999998-{ws.name.rsplit('-', 1)[1]}"]
    finally:
        await ws.destroy()
    # 6. Teardown removes the gateway and the run network; the usage collected stays available.
    assert subprocess.run(["docker", "inspect", gateway], capture_output=True).returncode != 0
    assert [u.seq for u in await ws.llm_usage()] == [1, 2]
    assert _docker("network", "ls", "-q", "--filter", f"name={PREFIX}-run-999998-") == ""


async def test_gateway_is_unreachable_from_other_runs(tmp_path: Path) -> None:
    """Default proxy rules. Run B can reach its own gateway but not run A's: not directly (separate
    networks, no DNS) and not through the proxy (private destination refused). The gateways'
    upstream (the default https API URL) is never called: only /api/hello, answered locally."""
    settings = _settings(tmp_path, anthropic_api_key=SecretStr(KEY))
    sb = DockerSandbox(SandboxConfig.from_settings(settings), worker_id="pytest:iso",
                       anthropic_api_key=settings.anthropic_api_key)  # fmt: skip
    origin = _origin(tmp_path)
    a = await sb.create(_spec(origin, 0.5, task_id=999_996))
    b = await sb.create(_spec(origin, 0.5, task_id=999_997))
    try:
        assert a.llm_gateway and b.llm_gateway and a.llm_gateway != b.llm_gateway
        own = await b.exec('curl -sS -m 10 -o /dev/null -w "%{http_code}" "$ANTHROPIC_BASE_URL/api/hello"')
        assert own.stdout == "200", own.stderr
        direct = await b.exec(
            f'curl -sS -m 10 --noproxy "*" -o /dev/null -w "%{{http_code}}" http://{a.llm_gateway}:8080/api/hello'
        )
        assert direct.exit_code != 0 and direct.stdout in ("", "000")
        via_proxy = await b.exec(
            f'curl -s -m 15 --noproxy "" -o /dev/null -w "%{{http_code}}" http://{a.llm_gateway}:8080/api/hello'
        )
        assert via_proxy.stdout in ("403", "000"), via_proxy.stdout  # Squid refuses (port and private address)
        # A's sandbox can't read B's key either way: there is none in any sandbox.
        assert KEY not in _docker("inspect", a.name) + _docker("inspect", b.name)
    finally:
        gateway_a = a.llm_gateway
        await a.destroy()
        await b.destroy()
    assert gateway_a is not None
    assert subprocess.run(["docker", "inspect", gateway_a], capture_output=True).returncode != 0


async def test_startup_sweep_removes_a_leftover_gateway(tmp_path: Path, fake_upstream: FakeUpstream) -> None:
    """A worker crash leaves the gateway (and its network) behind. The sweep *drains* it (review
    M3): stops it, reads its records, hands them to the usage sink, and only then removes it."""
    sb, ws = await _gateway_sandbox(tmp_path, fake_upstream, budget=0.5)
    gateway = ws.llm_gateway
    assert gateway is not None
    run_id = ws.name.rsplit("-", 1)[1]
    recorded: list[tuple[int, str, list[Any]]] = []

    async def sink(task_id: int, run: str, records: Any) -> None:
        # Called before the removal, with the gateway already stopped (the key out of memory).
        assert _docker("inspect", "-f", "{{.State.Running}}", gateway) == "false"
        recorded.append((task_id, run, list(records)))

    try:
        r = await ws.exec(_post("/v1/messages", MSG))
        assert r.stdout.startswith("200"), r.stdout
        sweeper = DockerSandbox(sb.config, worker_id="pytest:sweep2", gateway_usage_sink=sink)
        removed = await sweeper.sweep(max_age_seconds=0)
        assert removed >= 3  # sandbox, gateway, run network
        assert subprocess.run(["docker", "inspect", gateway], capture_output=True).returncode != 0
        assert subprocess.run(["docker", "inspect", ws.name], capture_output=True).returncode != 0
        ((task_id, run, records),) = recorded
        assert (task_id, run) == (999_998, run_id)
        assert [(u.seq, u.run_id, u.basis) for u in records] == [(1, run_id, "metered")]
        assert records[0].cost_usd == pytest.approx(COST)
    finally:
        await ws.destroy()


BIG_BODIES = r"""
# Bodies just under the 8 MiB limit, shaped for the most Python objects per byte the gateway's JSON
# value cap still admits ("abcde", = 8 bytes per value), plus one over the cap. Sent to
# /v1/messages without max_tokens: each is read and parsed in full, then refused (400) before
# anything is forwarded (the client's count_tokens is no longer served, review simplification 1).
printf '{"model":"claude-sonnet-5-5","messages":[],"x":[' > /tmp/s
yes '"abcde",' | head -c 9337500 | tr -d '\n' >> /tmp/s
printf '"z"]}' >> /tmp/s
printf '{"model":"claude-sonnet-5-5","messages":[],"x":[' > /tmp/d
yes '{"a":0},' | head -c 9337500 | tr -d '\n' >> /tmp/d
printf '{}]}' >> /tmp/d
for f in s s s d s s; do
  curl -s -m 120 -o /dev/null -w "%{http_code} " -H 'content-type: application/json' --data-binary @/tmp/$f \
    "$ANTHROPIC_BASE_URL/v1/messages" &
done
wait
"""


async def test_gateway_survives_the_largest_bodies_it_admits(tmp_path: Path, fake_upstream: FakeUpstream) -> None:
    """QA-6a F6 at the limit: six parallel ~8.3 MB bodies (four open slots, the others wait) of
    the worst shape the JSON value cap admits, under the default 256m memory limit."""
    _, ws = await _gateway_sandbox(tmp_path, fake_upstream, budget=0.5)
    gateway = ws.llm_gateway
    assert gateway is not None
    try:
        r = await ws.exec(BIG_BODIES, timeout=300)
        codes = sorted(r.stdout.split())
        assert codes == ["400"] * 6, r.stdout
        reasons = sorted(
            json.loads(line)["reason"] for line in _docker("logs", gateway).splitlines() if '"refused"' in line
        )
        assert reasons == ["json"] + ["max_tokens"] * 5  # parsed in full; the dict-shaped one: too many values
        state = _docker("inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}}", gateway)
        assert state == "true false", state
    finally:
        await ws.destroy()


async def test_a_gateway_killed_mid_request_still_bills_it(tmp_path: Path, fake_upstream: FakeUpstream) -> None:
    """QA-6a F6/F3: the "started" record is written before forwarding, so a request in flight when
    the gateway dies is billed at its worst-case reservation, from the stopped container's file."""
    import asyncio

    _, ws = await _gateway_sandbox(tmp_path, fake_upstream, budget=0.5)
    gateway = ws.llm_gateway
    assert gateway is not None
    try:
        slow = asyncio.create_task(ws.exec(_post("/v1/messages", {**MSG, "metadata": {"user_id": "slow"}})))
        for _ in range(100):
            if fake_upstream.requests():
                break
            await asyncio.sleep(0.2)
        assert len(fake_upstream.requests()) == 1
        _docker("kill", gateway)
        await slow
        (rec,) = await ws.llm_usage()
        assert rec.basis == "unsettled" and rec.estimated and rec.seq == 1
        assert rec.cost_usd >= 100 * 10 / 1e6  # at least max_tokens of output
    finally:
        await ws.destroy()
    assert subprocess.run(["docker", "inspect", gateway], capture_output=True).returncode != 0
    (after,) = await ws.llm_usage()
    assert after.basis == "unsettled"
