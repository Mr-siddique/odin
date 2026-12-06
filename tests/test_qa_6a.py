# ruff: noqa: S603, S607, ASYNC221
"""QA for chunk 6a (ADR-0016): the per-run LLM gateway and the task budget.

Each test demonstrated a defect found in review (as a strict xfail); the defects are fixed and the
markers removed (chunk 6a dev round 2). No real Anthropic call
is ever made: upstreams are local fakes (in-process) or the fake container of
``test_gateway_docker.py``.
"""

import asyncio
import contextlib
import io
import json
import subprocess
import tarfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest

from odin.gateway import server as gw
from odin.sandbox.errors import SandboxError
from tests.test_gateway import (
    GW_NAME,
    KEY,
    OPUS,
    SONNET,
    Upstream,
    _gateway_runner,
    _sb,
    _serve,
    body,
    cfg,
)
from tests.test_gateway_docker import FakeUpstream, _docker, _gateway_sandbox
from tests.test_gateway_docker import fake_upstream as fake_upstream
from tests.test_sandbox import ok, spec
from tests.test_sandbox import origin as origin
from tests.test_sandbox_docker import _docker_available

# -- helpers ----------------------------------------------------------------------------------------


class _Lenient(BaseHTTPRequestHandler):
    """A fake upstream on Python's ``http.server``: like many HTTP/1.1 servers it accepts a bare LF
    as a line terminator (RFC 9112 §2.2 allows recipients to). Records every request it parses."""

    protocol_version = "HTTP/1.1"
    seen: ClassVar[list[tuple[str, str | None, str | None, bytes]]] = []

    def log_message(self, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        data = self.rfile.read(int(self.headers.get("content-length") or 0))
        self.seen.append((self.path, self.headers.get("x-api-key"), self.headers.get("anthropic-beta"), data))
        out = b'{"type":"error","error":{"type":"invalid_request_error","message":"no"}}'
        self.send_response(400)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@contextlib.contextmanager
def _lenient_upstream() -> Iterator[tuple[int, list[tuple[str, str | None, str | None, bytes]]]]:
    seen: list[tuple[str, str | None, str | None, bytes]] = []
    handler = type("H", (_Lenient,), {"seen": seen})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv.server_address[1], seen
    finally:
        srv.shutdown()
        srv.server_close()


async def _raw(port: int, data: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    out = await reader.read()
    writer.close()
    return out


# -- F1: header injection / request smuggling with the real key ---------------------------------------


async def test_bare_lf_in_a_header_value_cannot_smuggle_a_keyed_request() -> None:
    """``_read_head`` splits only on CRLF and forwards allowlisted header values (``user-agent``,
    ``accept``, ``content-type``, ``anthropic-version``, ``x-stainless-*``, ``x-claude-code-*``)
    verbatim, bare LF included. An upstream that accepts bare LF then parses a *second* request that
    carries the gateway's real ``x-api-key``: any path, any beta, any body, never metered."""
    # The smuggled request gets the gateway's own x-api-key/host/content-length lines (they follow
    # the injected value) and the policy-checked body; its path, query and betas are the attacker's,
    # and its response is never read, so it is never metered (unlimited unmetered spend).
    injection = "claude-cli/2.0\n\nPOST /v1/messages/batches HTTP/1.1\nanthropic-beta: mcp-client-2025-04-04\nx-junk: "
    with _lenient_upstream() as (up_port, seen):
        g = gw.Gateway(
            cfg(upstream=gw.Upstream.parse(f"http://127.0.0.1:{up_port}", allow_insecure=True),
                listen_host="127.0.0.1", port=0),
            KEY,
        )  # fmt: skip
        srv = await g.serve()
        port = srv.sockets[0].getsockname()[1]
        b = body()
        head = f"POST /v1/messages HTTP/1.1\r\nuser-agent: {injection}\r\ncontent-length: {len(b)}\r\n\r\n"
        await _raw(port, head.encode("latin-1") + b)
        await asyncio.sleep(0.3)
        srv.close()
    keyed_elsewhere = [s for s in seen if s[1] == KEY and s[0] != "/v1/messages"]
    assert keyed_elsewhere == [], f"smuggled keyed requests: {[(s[0], s[2], s[3][:60]) for s in keyed_elsewhere]}"
    assert g.spent_usd == 0


@pytest.mark.parametrize("value", ["a\nx-api-key: mine", "a\rb", "a\x00b", "a\x0bb"])
def test_control_characters_in_forwarded_header_values_are_refused_or_dropped(value: str) -> None:
    headers = [("user-agent", value), ("x-stainless-lang", value), ("content-type", "application/json")]
    d = gw.decide("POST", "/v1/messages", headers, body(), cfg())
    if isinstance(d, gw.Forward):
        for name, v in d.headers:
            assert not any(ord(c) < 0x20 or ord(c) == 0x7F for c in v), (name, v)


# -- F2: JSON parser differential (duplicate keys) ---------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        # gateway (last key wins) checks Sonnet / 1000 tokens / no tools; a first-wins parser sees the rest
        f'{{"model":"{OPUS}","model":"{SONNET}","max_tokens":1000,"messages":[]}}',
        f'{{"model":"{SONNET}","max_tokens":1000000,"max_tokens":1000,"messages":[]}}',
        f'{{"model":"{SONNET}","max_tokens":10,"tools":[{{"type":"web_search_20250305","name":"w"}}],"tools":[]}}',
    ],
)
def test_forwarded_body_is_exactly_what_was_checked(raw: str) -> None:
    d = gw.decide("POST", "/v1/messages", [], raw.encode(), cfg())
    if isinstance(d, gw.Refusal):
        return  # refusing duplicate keys is a fix too
    assert isinstance(d, gw.Forward)

    def first_wins(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            out.setdefault(k, v)
        return out

    upstream_view = json.loads(d.body, object_pairs_hook=first_wins)
    assert upstream_view == json.loads(d.body)  # no ambiguity left in what is forwarded


# -- F3: usage that can't be collected is silently dropped (fail-open budget) ---------------------------


def _big_usage_tar() -> bytes:
    rec = {"odin_gateway": "usage", "seq": 1, "model": SONNET, "input_tokens": 8, "output_tokens": 1,
           "cache_creation_input_tokens": 0, "cache_creation_1h_input_tokens": 0, "cache_read_input_tokens": 0,
           "cost_usd": 2.6e-05, "total_usd": 0.5, "budget_usd": 2.0, "status": 200, "stream": True,
           "complete": True, "stop_reason": "max_tokens", "request_id": "req_011CVabcdefghijklmnopqrs"}  # fmt: skip
    lines = []
    for i in range(1, 48_001):  # 48k tiny requests (~$1.25 at Sonnet prices) -> ~17 MiB of records
        rec["seq"], rec["total_usd"] = i, round(i * 2.6e-05, 8)
        lines.append(json.dumps(rec, separators=(",", ":")))
    data = ("\n".join(lines) + "\n").encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo("usage.jsonl")
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize("failure", ["docker_cp_error", "usage_file_over_16mib"])
async def test_unreadable_usage_is_not_silently_lost(origin: Path, tmp_path: Path, failure: str) -> None:
    runner = _gateway_runner()
    inner = runner.handler
    assert inner is not None
    big = _big_usage_tar() if failure == "usage_file_over_16mib" else b""

    def handler(call: Any) -> Any:
        if call.argv[0] == "docker" and call.argv[1] == "cp" and call.argv[2].startswith(f"{GW_NAME}:"):
            if failure == "docker_cp_error":
                return ok(code=1, stderr=b"Error response from daemon: context deadline exceeded")
            return ok(big)
        return inner(call)

    runner.handler = handler
    ws = await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=2.0))
    await ws.destroy()
    gateway_removed = any(c.argv[1] == "rm" and GW_NAME in c.argv for c in runner.docker())
    if failure == "usage_file_over_16mib":
        # Dev round 2: the 16 MiB cap was raised (64 MiB, beyond it the running total stands in),
        # so the 17 MiB file is simply read: every record is kept and the gateway can go. (The
        # original assertion expected an error here, which only held while the cap was 16 MiB.)
        usage = await ws.llm_usage()
        assert gateway_removed and len(usage) == 48_000
        assert sum(u.cost_usd for u in usage) == pytest.approx(48_000 * 2.6e-05)
        return
    # Either the gateway (the only holder of the records) is kept for a retry/the sweep, or the
    # caller learns that the run's spend is unknown.
    if gateway_removed:
        with pytest.raises(SandboxError):
            await ws.llm_usage()
    # Never zero: the run is charged its whole LLM budget until the records can be read.
    (charged,) = await ws.llm_usage()
    assert charged.cost_usd == 2.0 and charged.estimated and charged.basis == "spend_unknown"


# -- F4: a single request's input is not bounded by the remaining budget ---------------------------------


async def test_tiny_remaining_budget_does_not_admit_a_huge_request() -> None:
    """Remaining budget $0.001; a ~2.4 MB prompt (~600k input tokens with ``context-1m``, ~$1.20 on
    Sonnet 5.5) is still forwarded. The ADR's bound ("overshoot by at most one response, about $0.32
    output plus that request's input") hides that the input term dominates: up to ~$2 (Sonnet) or
    ~$8 (Opus, 1-hour cache write of 1M tokens) for a single request on a $1 budget."""
    upstream = Upstream(count=600_000)  # what count_tokens says about this prompt
    up_srv, up_port = await _serve(upstream.handle)
    g = gw.Gateway(
        cfg(upstream=gw.Upstream.parse(f"http://127.0.0.1:{up_port}", allow_insecure=True),
            listen_host="127.0.0.1", port=0, budget_usd=0.001),
        KEY,
    )  # fmt: skip
    srv = await g.serve()
    port = srv.sockets[0].getsockname()[1]
    big = body(messages=[{"role": "user", "content": "word " * 480_000}])
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
        await c.post("/v1/messages", content=big, headers={"anthropic-beta": "context-1m-2025-08-07"})
    srv.close()
    up_srv.close()
    # Dev round 2: only /v1/messages counts as "forwarded"; the gateway asks count_tokens (free)
    # for the real input size before refusing.
    forwarded = [r for r in upstream.requests if r[1].partition("?")[0] == "/v1/messages"]
    assert forwarded == [], "a request far larger than the remaining budget was forwarded"


# -- F5: billing multipliers the sandbox can switch on are not refused -----------------------------------


@pytest.mark.parametrize("extra", [{"inference_geo": "us"}, {"speed": "fast"}])
def test_body_fields_that_change_the_price_are_refused(extra: dict[str, Any]) -> None:
    d = gw.decide("POST", "/v1/messages", [], body(**extra), cfg())
    assert isinstance(d, gw.Refusal)


# -- Docker: the sandbox against its real gateway container ---------------------------------------------

OOM_SCRIPT = r"""
printf '{"model":"claude-sonnet-5-5","messages":[],"x":[' > /tmp/b
yes '0,' | head -c 30000000 | tr -d '\n' >> /tmp/b
printf '0]}' >> /tmp/b
for i in 1 2 3 4; do
  curl -s -m 120 -o /dev/null -H 'content-type: application/json' --data-binary @/tmp/b \
    "$ANTHROPIC_BASE_URL/v1/messages/count_tokens" &
done
wait
"""


@pytest.mark.docker
@pytest.mark.skipif(not _docker_available(), reason="Docker is not available")
async def test_sandbox_cannot_oom_kill_its_gateway(tmp_path: Path, fake_upstream: FakeUpstream) -> None:
    """Bodies are buffered whole (up to 32 MiB each) and parsed by ``json.loads`` before any slot is
    taken; ``count_tokens`` has no concurrency limit at all. A 20 MB array of zeros costs ~200 MB of
    Python objects, so a few in parallel exceed the 256m limit: the kernel kills the gateway. Any
    metered request in flight at that moment is billed by Anthropic but never recorded (the usage
    line is written only when a response ends), and the run loses its LLM access."""
    _, ws = await _gateway_sandbox(tmp_path, fake_upstream, budget=0.5)
    gateway = ws.llm_gateway
    assert gateway is not None
    try:
        await ws.exec(OOM_SCRIPT, timeout=300)
        state = _docker("inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}}", gateway)
        assert state == "true false", state
    finally:
        await ws.destroy()


@pytest.mark.docker
@pytest.mark.skipif(not _docker_available(), reason="Docker is not available")
async def test_gateway_position_and_request_target_tricks(tmp_path: Path, fake_upstream: FakeUpstream) -> None:
    """Sound (no defect): no shared namespaces or restart policy; the gateway reaches neither the
    host nor the internet directly; path/absolute-URI/CONNECT tricks never reach the upstream."""
    _, ws = await _gateway_sandbox(tmp_path, fake_upstream, budget=0.5)
    gateway = ws.llm_gateway
    assert gateway is not None
    try:
        fmt = "{{.HostConfig.PidMode}}|{{.HostConfig.IpcMode}}|{{.HostConfig.RestartPolicy.Name}}"
        assert _docker("inspect", "-f", fmt, gateway) == "|private|no"
        probe = (
            "import socket\n"
            "for h, p in [('host.docker.internal', 8000), ('172.17.0.1', 22), ('1.1.1.1', 443)]:\n"
            "    try:\n        socket.create_connection((h, p), 3); print(h, 'OPEN')\n"
            "    except Exception as e:\n        print(h, type(e).__name__)\n"
        )
        out = subprocess.run(["docker", "exec", gateway, "python3", "-c", probe], capture_output=True, text=True)
        assert "OPEN" not in out.stdout, out.stdout
        for target in ["/v1/messages/../v1/files", "//evil.example/v1/messages", "/v1/messages%2f..",
                       "/V1/messages", "/v1/messages?beta=true&x=1", "/v1/messages/batches"]:  # fmt: skip
            r = await ws.exec(
                f'curl -s --path-as-is -o /dev/null -w "%{{http_code}}" -X POST '
                f"-H 'content-type: application/json' -d '{{}}' \"$ANTHROPIC_BASE_URL{target}\""
            )
            assert r.stdout in ("400", "404"), (target, r.stdout)
        r = await ws.exec('curl -s -m 10 -o /dev/null -w "%{http_code}" -x "$ANTHROPIC_BASE_URL" https://example.com/')
        assert r.stdout == "000"  # CONNECT to the gateway is refused
        r = await ws.exec(
            'printf "POST http://evil.example/v1/messages HTTP/1.1\\r\\nHost: evil\\r\\n'
            'content-length: 2\\r\\n\\r\\n{}" | curl -s -m 5 telnet://${ANTHROPIC_BASE_URL#http://} ; true'
        )
        assert r.stdout.startswith("HTTP/1.1 400"), r.stdout[:80]
        assert fake_upstream.requests() == []
    finally:
        await ws.destroy()


# -- F7: output tokens of a stream cut by the client are not billed -------------------------------------


def _ev(name: str, data: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


async def test_client_that_cuts_the_stream_still_pays_for_the_output_it_received() -> None:
    """Output usage only arrives in the final ``message_delta``; a client that reads the content and
    closes the connection before it is billed the ``message_start`` usage (output_tokens = 1). It
    still received every content delta the gateway forwarded. Repeating this gets ~32k output tokens
    per request for the price of the input (Sonnet: ~$0.32 unmetered per request)."""
    release = asyncio.Event()

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await gw._read_request(reader, 10**8)
        start = {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 10, "output_tokens": 1}}}
        delta = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lorem " * 50}}
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n" + _ev("message_start", start))
        for _ in range(200):  # ~60 KB of content the client receives
            writer.write(_ev("content_block_delta", delta))
        await writer.drain()
        await release.wait()  # the client has its content and hangs up
        with contextlib.suppress(Exception):
            for _ in range(50):
                writer.write(_ev("content_block_delta", delta))
                await writer.drain()
                await asyncio.sleep(0.01)
            end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 20000}}
            writer.write(_ev("message_delta", end) + _ev("message_stop", {"type": "message_stop"}))
            await writer.drain()
        writer.close()

    up_srv, up_port = await _serve(upstream)
    g = gw.Gateway(
        cfg(upstream=gw.Upstream.parse(f"http://127.0.0.1:{up_port}", allow_insecure=True),
            listen_host="127.0.0.1", port=0),
        KEY,
    )  # fmt: skip
    srv = await g.serve()
    port = srv.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    b = body(stream=True)
    writer.write(f"POST /v1/messages HTTP/1.1\r\ncontent-length: {len(b)}\r\n\r\n".encode() + b)
    await writer.drain()
    got = b""
    while got.count(b"event: content_block_delta") < 200:
        got += await reader.read(65536)
    writer.transport.abort()  # hang up with the content in hand
    release.set()
    for _ in range(200):
        if g.seq:
            break
        await asyncio.sleep(0.02)
    srv.close()
    up_srv.close()
    assert g.seq == 1
    received_chars = got.count(b"lorem ") * 6
    # ~4 characters per token: the client walked away with ~60k chars (~15k tokens) of output.
    assert g.spent_usd >= (received_chars / 4) * 10 / 1_000_000, f"billed ${g.spent_usd:.6f} for {received_chars} chars"
