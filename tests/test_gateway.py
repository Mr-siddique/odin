# ruff: noqa: ASYNC110
"""Per-run LLM gateway (ADR-0016): pricing, SSE metering, request policy, and the gateway served
in-process against a fake upstream (plain HTTP on localhost, optionally through a fake CONNECT
proxy). No real Anthropic call is ever made. Docker integration lives in ``test_gateway_docker.py``.
"""

import asyncio
import contextlib
import io
import json
import math
import tarfile
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from odin.agents.usage import AgentUsage
from odin.config import DEFAULT_MODEL_PRICES, Settings
from odin.domain.pricing import ModelPrice, TokenUsage, UnknownModelPrice, cost_usd, price_for, usage_from_api
from odin.gateway import server as gw
from odin.sandbox.errors import SandboxInfraError
from odin.sandbox.gateway import (
    DUMMY_API_KEY,
    GatewayConfig,
    _gateway_tar,
    gateway_sources,
    parse_budget_stop,
    parse_usage_lines,
)
from tests.test_sandbox import (
    CONFIG,
    FakeRunner,
    _flag_values,
    ok,
    origin,  # noqa: F401 - fixture used by the DockerSandbox tests below
    sandbox,
    spec,
)

Capture = pytest.CaptureFixture[str]
KEY = "sk-ant-api03-" + "K" * 40 + "-realkey"
PRICES = {m: ModelPrice.from_mapping(p) for m, p in DEFAULT_MODEL_PRICES.items()}
SONNET = "claude-sonnet-5-5"
OPUS = "claude-opus-5-5"
# 1000 input, 500 output (thinking included), 2000 cache writes of which 1000 at the 1-hour TTL,
# 10000 cache reads. Sonnet 5.5: 1000*2 + 500*10 + 1000*2.5 + 1000*4 + 10000*0.1 = 14500 -> $0.0145.
USAGE = {
    "input_tokens": 1000,
    "output_tokens": 500,
    "cache_creation_input_tokens": 2000,
    "cache_read_input_tokens": 10000,
    "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 1000},
}
COST = 0.0145


# -- pricing --------------------------------------------------------------------------------------


def test_default_prices_match_the_pricing_page() -> None:
    # platform.claude.com/docs/en/about-claude/pricing (2026-12-04); skill shared/models.md.
    assert PRICES[OPUS] == ModelPrice(input=4, output=20, cache_write_5m=5, cache_write_1h=8, cache_read=0.2)
    assert PRICES[SONNET] == ModelPrice(input=2, output=10, cache_write_5m=2.5, cache_write_1h=4, cache_read=0.1)


def test_cost_counts_every_token_kind() -> None:
    tokens = usage_from_api(USAGE)
    assert tokens == TokenUsage(1000, 500, 2000, 1000, 10000)
    assert cost_usd(tokens, PRICES[SONNET]) == pytest.approx(COST)
    # Opus: 1000*4 + 500*20 + 1000*5 + 1000*8 + 10000*0.2 = 29000
    assert cost_usd(tokens, PRICES[OPUS]) == pytest.approx(0.029)
    # Without the TTL breakdown every cache write is priced at the 5-minute rate.
    assert cost_usd(usage_from_api({**USAGE, "cache_creation": None}), PRICES[SONNET]) == pytest.approx(0.013)


def test_usage_from_api_ignores_garbage() -> None:
    assert usage_from_api(None) == TokenUsage()
    assert usage_from_api({"input_tokens": "9", "output_tokens": -5, "cache_read_input_tokens": True}) == TokenUsage()


def test_price_lookup_exact_dated_and_unknown() -> None:
    assert price_for(SONNET, PRICES) is PRICES[SONNET]
    assert price_for(SONNET + "-20261201", PRICES) is PRICES[SONNET]
    for model in ("claude-sonnet-5", "claude-haiku-4-5", "claude-sonnet-5-55", ""):
        with pytest.raises(UnknownModelPrice):
            price_for(model, PRICES)


@pytest.mark.parametrize(
    "bad",
    [
        {"input": 1, "output": 1, "cache_write_5m": 1, "cache_write_1h": 1},
        {"input": 1, "output": 1, "cache_write_5m": 1, "cache_write_1h": 1, "cache_read": 1, "x": 1},
        {"input": -1, "output": 1, "cache_write_5m": 1, "cache_write_1h": 1, "cache_read": 1},
        {"input": "1", "output": 1, "cache_write_5m": 1, "cache_write_1h": 1, "cache_read": 1},
        {"input": True, "output": 1, "cache_write_5m": 1, "cache_write_1h": 1, "cache_read": 1},
    ],
)
def test_model_price_validation(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ModelPrice.from_mapping(bad)


# -- SSE metering -----------------------------------------------------------------------------------


def sse(*events: tuple[str, dict[str, Any]]) -> bytes:
    return b"".join(f"event: {e}\ndata: {json.dumps(d)}\n\n".encode() for e, d in events)


START_USAGE = {**USAGE, "output_tokens": 1}
STREAM = sse(
    ("message_start", {"type": "message_start", "message": {"id": "msg_1", "model": SONNET, "usage": START_USAGE}}),
    ("ping", {"type": "ping"}),
    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 200}}),
    ("message_delta", {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 500}}),
    ("message_stop", {"type": "message_stop"}),
)


@pytest.mark.parametrize("size", [1, 7, 64, len(STREAM)])
def test_stream_meter_any_chunking(size: int) -> None:
    meter = gw.StreamMeter()
    for i in range(0, len(STREAM), size):
        meter.feed(STREAM[i : i + size])
    assert meter.started and meter.finished and meter.stop_reason == "end_turn"
    assert meter.tokens() == TokenUsage(1000, 500, 2000, 1000, 10000)  # cumulative output from the last delta


def test_stream_meter_crlf_and_multiline_data() -> None:
    raw = STREAM.replace(b"\n", b"\r\n")
    meter = gw.StreamMeter()
    meter.feed(raw)
    assert meter.tokens().output_tokens == 500
    parser = gw.SSEParser()
    assert parser.feed(b"event: x\ndata: a\ndata: b\n\n") == [("x", "a\nb")]


def test_stream_meter_delta_may_update_input_fields() -> None:
    meter = gw.StreamMeter()
    meter.feed(
        STREAM.replace(b'"usage": {"output_tokens": 500}', b'"usage": {"output_tokens": 500, "input_tokens": 1200}')
    )
    assert meter.tokens().input_tokens == 1200


def test_stream_meter_without_start_is_not_started() -> None:
    meter = gw.StreamMeter()
    meter.feed(sse(("message_delta", {"usage": {"output_tokens": 5}})))
    assert not meter.started


# -- request policy (pure) ------------------------------------------------------------------------


def cfg(**kw: Any) -> gw.GatewayConfig:
    base = gw.GatewayConfig(
        upstream=gw.Upstream.parse("https://api.anthropic.com"),
        proxy=None,
        budget_usd=1.0,
        prices=PRICES,
        allowed_models=(SONNET,),
        allowed_betas=Settings(_env_file=None).gateway_allowed_betas,  # type: ignore[call-arg]
        refused_tool_types=Settings(_env_file=None).gateway_refused_tool_types,  # type: ignore[call-arg]
    )
    return replace(base, **kw)


def body(**kw: Any) -> bytes:
    return json.dumps(
        {"model": SONNET, "max_tokens": 1000, "messages": [{"role": "user", "content": "x"}], **kw}
    ).encode()


CLIENT_HEADERS = [
    ("Host", "odin-gateway-1-v1:8080"),
    ("X-Api-Key", DUMMY_API_KEY),
    ("Authorization", "Bearer stolen"),
    ("Cookie", "a=b"),
    ("anthropic-workspace-id", "ws"),
    ("Content-Type", "application/json"),
    ("anthropic-version", "2023-06-01"),
    (
        "anthropic-beta",
        "claude-code-20250219, mcp-client-2025-04-04,interleaved-thinking-2025-05-14,files-api-2025-04-14",
    ),
    ("x-claude-code-session-id", "abc"),
    ("X-Forwarded-For", "1.2.3.4"),
]


def test_forward_keeps_only_allowlisted_headers_and_betas() -> None:
    d = gw.decide("POST", "/v1/messages?beta=true", CLIENT_HEADERS, body(), cfg())
    assert isinstance(d, gw.Forward) and d.metered and not d.stream and d.path == "/v1/messages?beta=true"
    names = [k for k, _ in d.headers]
    assert "x-api-key" not in names and "authorization" not in names and "cookie" not in names
    assert "host" not in names and "anthropic-workspace-id" not in names and "x-forwarded-for" not in names
    assert dict(d.headers)["anthropic-beta"] == "claude-code-20250219,interleaved-thinking-2025-05-14"
    assert set(d.stripped_betas) == {"mcp-client-2025-04-04", "files-api-2025-04-14"}
    assert dict(d.headers)["x-claude-code-session-id"] == "abc"


def test_beta_allowlist_exact_and_prefix() -> None:
    assert gw.beta_allowed("effort-2025-11-24", ["effort-*"])
    assert gw.beta_allowed("x-1", ["x-1"]) and not gw.beta_allowed("x-12", ["x-1"])
    assert not gw.beta_allowed("mcp-client-2025-04-04", ["effort-*"])


@pytest.mark.parametrize(
    ("method", "target", "status"),
    [
        ("POST", "/v1/complete", 404),
        ("POST", "/v1/files", 404),
        ("GET", "/v1/messages/batches", 404),
        ("POST", "/v1/messages/batches", 404),
        ("POST", "/v1/skills", 404),
        ("GET", "/v1/organizations/me", 404),
        ("POST", "/v1/messages/../files", 404),
        ("GET", "/v1/messages", 405),
        ("POST", "/v1/messages?foo=bar", 400),
        ("POST", "/v1/messages?beta=true&x=1", 400),
    ],
)
def test_endpoints_outside_the_allowlist_are_refused(method: str, target: str, status: int) -> None:
    d = gw.decide(method, target, [], body(), cfg())
    assert isinstance(d, gw.Refusal) and d.status == status


def test_local_answers() -> None:
    hello = gw.decide("HEAD", "/api/hello", [], b"", cfg())
    assert isinstance(hello, gw.LocalAnswer) and hello.status == 200


def test_client_count_tokens_and_models_are_not_served() -> None:
    """Simplification 1: both are optional for Claude Code (code.claude.com llm-gateway-protocol:
    without token counting it falls back to a character estimate; /v1/models is asked only with
    CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1 and falls back to the built-in list)."""
    count = json.dumps({"model": SONNET, "messages": []}).encode()
    for method, target, payload in [
        ("POST", "/v1/messages/count_tokens", count),
        ("POST", "/v1/messages/count_tokens?beta=true", count),
        ("GET", "/v1/models?limit=1000", b""),
        ("GET", "/v1/models", b""),
    ]:
        d = gw.decide(method, target, [], payload, cfg())
        assert isinstance(d, gw.Refusal) and d.status == 404 and d.retry_after is None


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (b"not json", "json"),
        (b"[1]", "json"),
        (body(model=OPUS), "model"),
        (body(model=None), "model"),
        (body(mcp_servers=[{"type": "url", "url": "https://evil.example"}]), "mcp_servers"),
        (body(container="c"), "container"),
        (body(tools=[{"type": "web_search_20250305", "name": "web_search"}]), "server_tool"),
        (body(tools=[{"type": "web_fetch_20250910", "name": "web_fetch"}]), "server_tool"),
        (body(tools=[{"type": "code_execution_20250825", "name": "x"}]), "server_tool"),
        (body(tools="x"), "tools"),
        (body(max_tokens=0), "max_tokens"),
        (body(max_tokens="9"), "max_tokens"),
    ],
)
def test_request_body_policy(payload: bytes, reason: str) -> None:
    d = gw.decide("POST", "/v1/messages", [], payload, cfg())
    assert isinstance(d, gw.Refusal) and d.reason == reason and d.status == 400


def test_client_tools_pass_and_max_tokens_is_capped() -> None:
    tools = [
        {"name": "Bash", "input_schema": {"type": "object"}},
        {"type": "custom", "name": "Edit", "input_schema": {}},
    ]
    d = gw.decide("POST", "/v1/messages", [], body(tools=tools, max_tokens=128000, stream=True), cfg())
    assert isinstance(d, gw.Forward) and d.stream
    assert json.loads(d.body)["max_tokens"] == 32000
    same = body(max_tokens=100)
    d2 = gw.decide("POST", "/v1/messages", [], same, cfg())
    # Always the re-serialised checked object (QA-6a F2), equal in content when nothing was capped.
    assert isinstance(d2, gw.Forward) and d2.body != same and json.loads(d2.body) == json.loads(same)


def test_config_refuses_unpriced_model_and_http_upstream() -> None:
    with pytest.raises(UnknownModelPrice):
        cfg(allowed_models=("claude-unknown-9",))
    with pytest.raises(ValueError, match="https"):
        gw.Upstream.parse("http://api.anthropic.com")
    with pytest.raises(ValueError):
        gw.Upstream.parse("https://user:pw@api.anthropic.com")
    assert gw.Upstream.parse("https://gw.example:8443/anthropic/") == gw.Upstream(
        "https", "gw.example", 8443, "/anthropic"
    )


def test_gateway_repr_hides_key() -> None:
    g = gw.Gateway(cfg(), KEY)
    assert KEY not in repr(g) and KEY not in str(vars(g).get("cfg"))
    with pytest.raises(ValueError):
        gw.Gateway(cfg(), "")
    with pytest.raises(ValueError):
        gw.Gateway(cfg(), "a\r\nx-evil: 1")


def test_read_key_deletes_the_file(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(KEY + "\n")
    assert gw.read_key(str(key_file)) == KEY
    assert not key_file.exists()


# -- in-process gateway against a fake upstream ----------------------------------------------------


@dataclass
class Upstream:
    """A fake Messages API on localhost (plain HTTP). Never the real API."""

    requests: list[tuple[str, str, dict[str, str], bytes]] = field(default_factory=list)
    status: int = 200
    stream_body: bytes = STREAM
    hold: asyncio.Event | None = None
    port: int = 0
    # What count_tokens answers (input_tokens); None = answer like /v1/messages (not a count).
    count: int | None = 50
    # count_tokens answers this status (with an API error body) when not 200.
    count_status: int = 200
    # Whether ``hold`` also holds count_tokens requests.
    hold_count: bool = True

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        method, target, headers, req_body = await gw._read_request(reader, 10**8)
        self.requests.append((method, target, {k.lower(): v for k, v in headers}, req_body))
        if self.hold is not None and (self.hold_count or not target.partition("?")[0].endswith("/count_tokens")):
            await self.hold.wait()
        data = json.loads(req_body or b"{}")
        is_count = target.partition("?")[0].endswith("/count_tokens")
        if is_count and self.count_status != 200:
            payload = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "x"}}).encode()
            writer.write(f"HTTP/1.1 {self.count_status} X\r\ncontent-type: application/json\r\ncontent-length: "
                         f"{len(payload)}\r\n\r\n".encode() + payload)  # fmt: skip
        elif is_count and self.count is not None and self.status == 200:
            payload = json.dumps({"input_tokens": self.count}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                         + f"content-length: {len(payload)}\r\n\r\n".encode() + payload)  # fmt: skip
        elif self.status != 200:
            payload = json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}).encode()
            writer.write(f"HTTP/1.1 {self.status} X\r\ncontent-type: application/json\r\ncontent-length: "
                         f"{len(payload)}\r\n\r\n".encode() + payload)  # fmt: skip
        elif data.get("stream"):
            # chunked, as the real API does
            chunks = [self.stream_body[i : i + 50] for i in range(0, len(self.stream_body), 50)]
            framed = b"".join(f"{len(c):x}\r\n".encode() + c + b"\r\n" for c in chunks) + b"0\r\n\r\n"
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\nrequest-id: req_stream1\r\n"
                         b"transfer-encoding: chunked\r\n\r\n" + framed)  # fmt: skip
        else:
            payload = json.dumps({"id": "msg_1", "type": "message", "model": SONNET, "stop_reason": "end_turn",
                                  "content": [{"type": "text", "text": "ok"}], "usage": USAGE}).encode()  # fmt: skip
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\nrequest-id: req_1\r\n"
                         b"anthropic-organization-id: org-secret\r\n"
                         + f"content-length: {len(payload)}\r\n\r\n".encode() + payload)  # fmt: skip
        await writer.drain()
        writer.close()


@dataclass
class ConnectProxy:
    targets: list[str] = field(default_factory=list)
    port: int = 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line, _ = await gw._read_head(reader)
        method, target, _ = line.split(" ")
        self.targets.append(f"{method} {target}")
        host, _, port = target.rpartition(":")
        up_r, up_w = await asyncio.open_connection(host, int(port))
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()

        async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            with contextlib.suppress(Exception):
                while data := await r.read(65536):
                    w.write(data)
                    await w.drain()
            with contextlib.suppress(Exception):
                w.close()

        await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))


async def _serve(handler: Callable[..., Any]) -> tuple[asyncio.Server, int]:
    srv = await asyncio.start_server(handler, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


@dataclass
class Rig:
    gateway: gw.Gateway
    upstream: Upstream
    proxy: ConnectProxy | None
    url: str
    usage_file: Path


@pytest.fixture
async def rig(tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[Rig]:
    params: dict[str, Any] = getattr(request, "param", {})
    upstream = Upstream()
    up_srv, up_port = await _serve(upstream.handle)
    proxy = ConnectProxy() if params.get("proxy") else None
    servers = [up_srv]
    proxy_pair = None
    if proxy is not None:
        p_srv, p_port = await _serve(proxy.handle)
        servers.append(p_srv)
        proxy_pair = ("127.0.0.1", p_port)
    usage_file = tmp_path / "usage.jsonl"
    config = cfg(
        upstream=gw.Upstream.parse(f"http://127.0.0.1:{up_port}", allow_insecure=True),
        proxy=proxy_pair,
        budget_usd=params.get("budget", 1.0),
        listen_host="127.0.0.1",
        port=0,
        usage_file=str(usage_file),
        max_concurrent=params.get("concurrency", 1),
        min_output_tokens=params.get("min_output", 2048),
    )
    gateway = gw.Gateway(config, KEY)
    g_srv = await gateway.serve()
    servers.append(g_srv)
    port = g_srv.sockets[0].getsockname()[1]
    try:
        yield Rig(gateway, upstream, proxy, f"http://127.0.0.1:{port}", usage_file)
    finally:
        for s in servers:
            s.close()


def _client(rig: Rig) -> httpx.AsyncClient:
    headers = {"x-api-key": DUMMY_API_KEY, "anthropic-version": "2023-06-01", "authorization": "Bearer nope"}
    return httpx.AsyncClient(base_url=rig.url, headers=headers, timeout=10)


def _usage_lines(capsys: Capture) -> list[dict[str, Any]]:
    out = capsys.readouterr().out
    assert KEY not in out  # never the key in the gateway's output
    return [r for r in map(json.loads, out.splitlines()) if r.get("odin_gateway") == "usage"]


async def test_non_streaming_request_gets_the_real_key_and_is_metered(rig: Rig, capsys: Capture) -> None:
    async with _client(rig) as c:
        r = await c.post("/v1/messages?beta=true", content=body())
    assert r.status_code == 200 and r.json()["usage"] == USAGE
    assert KEY not in r.text and "anthropic-organization-id" not in r.headers
    assert r.headers["request-id"] == "req_1"
    ((method, target, headers, _),) = rig.upstream.requests
    assert (method, target) == ("POST", "/v1/messages?beta=true")
    assert headers["x-api-key"] == KEY and "authorization" not in headers
    assert headers["accept-encoding"] == "identity"
    (rec,) = _usage_lines(capsys)
    assert rec["cost_usd"] == pytest.approx(COST) and rec["total_usd"] == pytest.approx(COST)
    assert rec["request_id"] == "req_1" and rec["stop_reason"] == "end_turn" and rec["complete"] is True
    assert rig.gateway.spent_usd == pytest.approx(COST)
    # the same record in the usage file Odin copies out
    (from_file,) = parse_usage_lines(rig.usage_file.read_bytes())
    assert from_file.cost_usd == pytest.approx(COST) and from_file.cache_creation_1h_input_tokens == 1000


async def test_streaming_passes_through_byte_for_byte_and_is_metered(rig: Rig, capsys: Capture) -> None:
    async with _client(rig) as c, c.stream("POST", "/v1/messages", content=body(stream=True)) as r:
        got = b"".join([chunk async for chunk in r.aiter_raw()])
    assert r.status_code == 200 and r.headers["content-type"] == "text/event-stream"
    assert got == STREAM
    (rec,) = _usage_lines(capsys)
    assert rec["stream"] is True and rec["output_tokens"] == 500 and rec["cost_usd"] == pytest.approx(COST)
    assert rec["request_id"] == "req_stream1"


@pytest.mark.parametrize("rig", [{"proxy": True}], indirect=True)
async def test_upstream_is_reached_through_a_connect_tunnel(rig: Rig, capsys: Capture) -> None:
    async with _client(rig) as c:
        r = await c.post("/v1/messages", content=body())
    assert r.status_code == 200
    assert rig.proxy is not None and rig.proxy.targets == [f"CONNECT 127.0.0.1:{rig.gateway.cfg.upstream.port}"]
    assert rig.upstream.requests[0][2]["x-api-key"] == KEY
    assert len(_usage_lines(capsys)) == 1


@pytest.mark.parametrize("rig", [{"budget": 0.02, "min_output": 1}], indirect=True)
async def test_budget_exhausted_refuses_with_402_and_no_retry(rig: Rig, capsys: Capture) -> None:
    async with _client(rig) as c:
        first = await c.post("/v1/messages", content=body())
        second = await c.post("/v1/messages", content=body())  # 0.0145 < 0.02: allowed, overshoots
        third = await c.post("/v1/messages", content=body(stream=True))
    assert (first.status_code, second.status_code, third.status_code) == (200, 200, 402)
    assert third.headers["x-should-retry"] == "false"
    assert third.json()["error"]["type"] == "billing_error" and "budget" in third.json()["error"]["message"]
    messages = [json.loads(r[3]) for r in rig.upstream.requests if r[1] == "/v1/messages"]
    assert len(messages) == 2  # the refused request never left the gateway
    # The second one's worst case (input + 1000 output tokens = $0.0102) did not fit the $0.0055
    # left: the gateway asked count_tokens and lowered max_tokens to fit (QA-6a F4).
    counts = [r for r in rig.upstream.requests if r[1] == "/v1/messages/count_tokens"]
    assert len(counts) == 1 and messages[0]["max_tokens"] == 1000
    assert messages[1]["max_tokens"] == (0.02 - COST - math.ceil(50 * 1.05) * 2e-6) // 1e-5
    assert rig.gateway.spent_usd == pytest.approx(2 * COST)  # the fake bills more than was asked for
    out = capsys.readouterr().out
    assert '"reason":"budget_exhausted"' in out


@pytest.mark.parametrize("rig", [{"budget": 0.0}], indirect=True)
async def test_the_first_budget_refusal_is_recorded_durably_once(
    rig: Rig, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QA-6b F3: the budget stop goes to the usage file (which the sandbox can't flood), once; the
    log keeps at most MAX_LOGGED_REFUSALS refusal lines."""
    monkeypatch.setattr(gw, "MAX_LOGGED_REFUSALS", 3)
    async with _client(rig) as c:
        statuses = [(await c.post("/v1/messages", content=body())).status_code for _ in range(2)]
        statuses += [(await c.post("/v1/messages", content=b"{")).status_code for _ in range(4)]
    assert statuses == [402, 402, 400, 400, 400, 400]
    stops = [json.loads(line) for line in rig.usage_file.read_text().splitlines()]
    assert stops == [{"odin_gateway": "budget_stop", "run_id": rig.gateway.cfg.run_id, "status": 402,
                      "reason": "budget_exhausted"}]  # fmt: skip
    assert parse_budget_stop(rig.usage_file.read_bytes()) == {
        "event": "budget_stop", "status": 402, "reason": "budget_exhausted"
    }  # fmt: skip
    assert parse_usage_lines(rig.usage_file.read_bytes()) == []  # not a usage record
    logged = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    refused = [r for r in logged if r.get("odin_gateway") == "refused"]
    assert len(refused) == 3 and refused[0]["reason"] == "budget_exhausted"
    assert [r for r in logged if r.get("odin_gateway") == "refusals_not_logged"] == [
        {"odin_gateway": "refusals_not_logged", "after": 3}
    ]
    assert rig.gateway.refusals == 6


def test_parse_budget_stop_type_checks_every_field() -> None:
    lines = [
        b"not json budget_stop",
        b'{"odin_gateway":"budget_stop","status":"402","reason":"budget_exhausted"}',
        b'{"odin_gateway":"refused","status":402,"reason":"budget_stop"}',
        b'{"odin_gateway":"budget_stop","status":402,"reason":"ledger\\u001b[2J_full\\n' + b"x" * 100 + b'"}',
    ]
    got = parse_budget_stop(b"\n".join(lines))
    assert got is not None and got["status"] == 402
    assert isinstance(got["reason"], str) and got["reason"].isprintable() and len(got["reason"]) == 40
    assert parse_budget_stop(b"") is None


@pytest.mark.parametrize("rig", [{"budget": 0.0}], indirect=True)
async def test_zero_budget_refuses_everything_metered(rig: Rig) -> None:
    async with _client(rig) as c:
        r = await c.post("/v1/messages", content=body())
    assert r.status_code == 402 and rig.upstream.requests == []


@pytest.mark.parametrize("rig", [{"budget": 0.02, "min_output": 1}], indirect=True)
async def test_queued_request_rechecks_budget_after_waiting(rig: Rig) -> None:
    rig.upstream.hold = asyncio.Event()
    async with _client(rig) as c:
        a = asyncio.create_task(c.post("/v1/messages", content=body()))
        b = asyncio.create_task(c.post("/v1/messages", content=body()))
        c2 = asyncio.create_task(c.post("/v1/messages", content=body()))
        while len(rig.upstream.requests) < 1:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert len(rig.upstream.requests) == 1  # one slot: the others wait
        rig.upstream.hold.set()
        results = sorted([r.status_code for r in await asyncio.gather(a, b, c2)])
    assert results == [200, 200, 402]


async def test_refusals_never_reach_the_upstream(rig: Rig) -> None:
    async with _client(rig) as c:
        for path, payload in [
            ("/v1/messages", body(model=OPUS)),
            ("/v1/messages", body(mcp_servers=[])),
            ("/v1/files", b"{}"),
            ("/v1/messages/batches", body()),
        ]:
            r = await c.post(path, content=payload)
            assert r.status_code in (400, 404) and r.headers["x-should-retry"] == "false"
        assert (await c.get("/v1/models")).status_code == 404
        assert (await c.post("/v1/messages/count_tokens", content=body())).status_code == 404
        assert (await c.head("/api/hello")).status_code == 200
    assert rig.upstream.requests == []


async def test_upstream_errors_are_forwarded_and_not_billed(rig: Rig, capsys: Capture) -> None:
    rig.upstream.status = 529
    async with _client(rig) as c:
        r = await c.post("/v1/messages", content=body())
    assert r.status_code == 529 and r.json()["error"]["type"] == "overloaded_error"
    assert _usage_lines(capsys) == [] and rig.gateway.spent_usd == 0


async def test_unreachable_upstream_is_502(tmp_path: Path) -> None:
    srv, port = await _serve(lambda r, w: w.close())
    srv.close()
    await srv.wait_closed()
    g = gw.Gateway(cfg(upstream=gw.Upstream.parse(f"http://127.0.0.1:{port}", allow_insecure=True),
                       listen_host="127.0.0.1", port=0), KEY)  # fmt: skip
    g_srv = await g.serve()
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{g_srv.sockets[0].getsockname()[1]}") as c:
        r = await c.post("/v1/messages", content=body())
    g_srv.close()
    assert r.status_code == 502 and KEY not in r.text


async def test_malformed_and_oversized_requests(rig: Rig) -> None:
    host, port = rig.url.removeprefix("http://").split(":")

    async def raw(data: bytes) -> bytes:
        reader, writer = await asyncio.open_connection(host, int(port))
        writer.write(data)
        await writer.drain()
        out = await reader.read()
        writer.close()
        return out

    assert (await raw(b"GARBAGE\r\n\r\n")).startswith(b"HTTP/1.1 400")
    assert (await raw(b"POST /v1/messages HTTP/1.1\r\nHost: x\r\n\r\n")).startswith(b"HTTP/1.1 411")
    both = b"POST /v1/messages HTTP/1.1\r\ncontent-length: 2\r\ntransfer-encoding: chunked\r\n\r\n{}"
    assert (await raw(both)).startswith(b"HTTP/1.1 400")
    rig.gateway.cfg = replace(rig.gateway.cfg, max_request_bytes=2000)
    big = body(messages=[{"role": "user", "content": "x" * 5000}])
    head = f"POST /v1/messages HTTP/1.1\r\ncontent-length: {len(big)}\r\n\r\n".encode()
    assert (await raw(head + big)).startswith(b"HTTP/1.1 413")
    # chunked request bodies are accepted
    small = body()
    chunked = b"POST /v1/messages HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n" + f"{len(small):x}\r\n".encode()
    assert (await raw(chunked + small + b"\r\n0\r\n\r\n")).startswith(b"HTTP/1.1 200")
    assert json.loads(rig.upstream.requests[-1][3]) == json.loads(small)


async def test_stream_cut_before_its_usage_is_billed_conservatively(rig: Rig, capsys: Capture) -> None:
    # A stream that never finishes: message_start, then the upstream ends it (QA-6a F7): the input
    # side from message_start, and max_tokens (1000) of output, marked estimated.
    rig.upstream.stream_body = STREAM.split(b"event: message_delta")[0]
    async with _client(rig) as c, c.stream("POST", "/v1/messages", content=body(stream=True)) as r:
        await r.aread()
    (rec,) = _usage_lines(capsys)
    assert rec["complete"] is False and rec["estimated"] is True
    assert rec["input_tokens"] == 1000 and rec["output_tokens"] == 1000
    assert rec["cost_usd"] == pytest.approx(COST - 500 * 10e-6 + 1000 * 10e-6)


# -- what gets copied into the gateway container -------------------------------------------------------


def _gw_config(**kw: Any) -> GatewayConfig:
    settings = Settings(_env_file=None, developer_model="claude-sonnet-5-5", qa_model="claude-sonnet-5-5")  # type: ignore[call-arg]
    return replace(GatewayConfig.from_settings(settings), **kw)


def test_gateway_tar_layout_and_permissions() -> None:
    config = _gw_config()
    runtime = config.runtime_config(budget_usd=0.5, proxy="odin-sandbox-proxy-abc:3128", run_id="v3")
    assert KEY not in json.dumps(runtime) and runtime["upstream"] == "https://api.anthropic.com"
    data = _gateway_tar(config, runtime=runtime, api_key=KEY)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = {m.name: m for m in tar.getmembers()}
        key = members["run/odin-gateway/key"]
        assert (key.mode, key.uid, key.gid) == (0o400, 10001, 10001)
        assert tar.extractfile(key).read() == KEY.encode()  # type: ignore[union-attr]
        run_dir = members["run/odin-gateway"]
        assert run_dir.isdir() and run_dir.mode == 0o700 and run_dir.uid == 10001
        script = members["opt/odin-gateway/odin_gateway.py"]
        assert (script.uid, script.mode) == (0, 0o444)
        assert set(members) >= {"opt/odin-gateway/odin_pricing.py", "run/odin-gateway/config.json"}


def test_gateway_script_runs_without_the_odin_package(tmp_path: Path) -> None:
    """The container has no ``odin`` package: the two copied files must import on their own
    (``-S``: no site-packages, so the installed ``odin`` is invisible here too)."""
    import subprocess
    import sys

    for name, data in gateway_sources().items():
        (tmp_path / name).write_bytes(data)
    code = "import odin_gateway as g; print(g.cost_usd.__module__)"
    res = subprocess.run(  # noqa: S603
        [sys.executable, "-E", "-S", "-B", "-c", code], cwd=tmp_path, capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin"},
    )  # fmt: skip
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "odin_pricing"


def test_gateway_config_requires_https_and_priced_models() -> None:
    with pytest.raises(ValueError, match="https"):
        _gw_config(upstream_url="http://api.anthropic.com")
    with pytest.raises(UnknownModelPrice):
        _gw_config(allowed_models=("claude-nope-1",))


def test_parse_usage_lines_is_defensive() -> None:
    good = {"odin_gateway": "usage", "seq": 1, "model": SONNET, "input_tokens": 5, "cost_usd": 0.5, "status": 200}
    data = "\n".join(
        [
            json.dumps(good),
            json.dumps({**good, "seq": 1}),  # duplicate seq: once
            json.dumps({**good, "seq": 0}),
            json.dumps({**good, "seq": 2, "model": 3}),
            json.dumps({**good, "seq": 3, "input_tokens": -4, "cost_usd": "9", "stop_reason": "x" * 99}),
            "not json",
            json.dumps({"odin_gateway": "refused"}),
        ]
    ).encode()
    recs = parse_usage_lines(data)
    assert [r.seq for r in recs] == [1, 3]
    assert recs[1].input_tokens == 0 and recs[1].cost_usd == 0 and recs[1].stop_reason is None
    usage = recs[0].as_agent_usage()
    assert isinstance(usage, AgentUsage) and usage.role == "developer" and usage.cost_usd == 0.5


def test_settings_secret_is_not_in_the_runtime_config() -> None:
    s = Settings(
        _env_file=None,
        anthropic_api_key=SecretStr(KEY),
        developer_model="claude-sonnet-5-5",
        qa_model="claude-sonnet-5-5",
    )  # type: ignore[call-arg]
    runtime = GatewayConfig.from_settings(s).runtime_config(budget_usd=1, proxy="p:1", run_id="v3")
    assert KEY not in json.dumps(runtime)


# -- DockerSandbox with a gateway (fake docker runner) ------------------------------------------------


GW_NAME = "odin-gateway-42-v3"


def _usage_tar(lines: list[dict[str, Any]]) -> bytes:
    data = "".join(json.dumps(line) + "\n" for line in lines).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo("usage.jsonl")
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _gateway_runner(usage: list[dict[str, Any]] | None = None) -> FakeRunner:
    state: dict[str, Any] = {"created": False}

    def handler(call: Any) -> Any:
        argv = call.argv
        if argv[0] != "docker":
            return None
        if argv[1] == "create" and GW_NAME in argv:
            state["created"] = True
            state["labels"] = _flag_values(list(argv), "--label")
            return ok(b"cafe\n")
        if argv[1] == "inspect" and argv[-1] == GW_NAME:
            if not state["created"]:
                return ok(code=1, stderr=b"Error: No such object: " + GW_NAME.encode())
            if "json .Config.Labels" in argv[-2]:
                labels = dict(v.split("=", 1) for v in state["labels"])
                return ok(json.dumps(labels).encode())
            return ok(b"true true\n" if "Labels" in argv[-2] else b"true\n")
        if argv[1] == "rm" and GW_NAME in argv:
            state["created"] = False
            return ok()
        if argv[1] == "cp" and argv[2].startswith(f"{GW_NAME}:"):
            return ok(_usage_tar(usage or []))
        return None

    return FakeRunner(handler=handler)


def _sb(runner: FakeRunner, tmp_path: Path, key: str | None = KEY, **cfg_kw: Any) -> Any:
    sb = sandbox(runner, tmp_path, **cfg_kw)
    sb._anthropic_api_key = SecretStr(key) if key is not None else None
    return sb


async def test_create_with_gateway_wires_sandbox_to_it_without_the_key(origin: Path, tmp_path: Path) -> None:  # noqa: F811
    runner = _gateway_runner()
    ws = await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=0.75))
    assert ws.llm_gateway == GW_NAME
    (gw_create,) = [c for c in runner.docker("create") if GW_NAME in c.argv]
    argv = gw_create.argv
    hardening = ["--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=64", "--memory=256m",
                 "--memory-swap=256m", "--sysctl=net.ipv4.ip_forward=0", "--network=odin-run-42-v3"]  # fmt: skip
    for flag in [*hardening, "--init"]:
        assert flag in argv, flag
    assert _flag_values(argv, "--user") == ["10001:10001"]
    assert set(_flag_values(argv, "--label")) == {
        "odin.managed=true",
        "odin.gateway=true",
        "odin.task=42",
        "odin.run=v3",
        "odin.budget=0.75000000",
        "odin.created=1700000000",
    }
    assert "--log-driver=json-file" in argv and "--log-opt=max-size=10m" in argv and "--log-opt=max-file=3" in argv
    assert "--env" not in argv and "-v" not in argv and "--mount" not in argv and "-p" not in argv
    # The key is in no argv and no environment of any docker call; only in the gateway's cp stdin.
    for call in runner.calls:
        assert KEY not in " ".join(call.argv) and KEY not in json.dumps(call.env)
    key_carriers = [c for c in runner.calls if isinstance(c.stdin, bytes) and KEY.encode() in c.stdin]
    assert [c.argv[1:] for c in key_carriers] == [["cp", "-", f"{GW_NAME}:/"]]
    with tarfile.open(fileobj=io.BytesIO(key_carriers[0].stdin)) as tar:  # type: ignore[arg-type]
        runtime = json.loads(tar.extractfile("run/odin-gateway/config.json").read())  # type: ignore[union-attr]
    assert runtime["budget_usd"] == 0.75 and runtime["proxy"].startswith("odin-sandbox-proxy-")
    assert runtime["proxy"].endswith(":3128") and runtime["allowed_models"] == [
        "claude-haiku-5-5"
    ]  # decision 27 default
    # The sandbox: base URL and a dummy key; the gateway bypasses the proxy.
    (sb_create,) = [c for c in runner.docker("create") if "odin-task-42-v3" in c.argv]
    envs = dict(e.split("=", 1) for e in _flag_values(sb_create.argv, "--env"))
    assert envs["ANTHROPIC_BASE_URL"] == f"http://{GW_NAME}:8080"
    assert envs["ANTHROPIC_API_KEY"] == DUMMY_API_KEY
    assert GW_NAME in envs["NO_PROXY"].split(",") and GW_NAME in envs["no_proxy"].split(",")
    assert GW_NAME in envs["JAVA_TOOL_OPTIONS"]
    # order: run network (and proxy) first, then the gateway (started, ready), then the sandbox
    order = [" ".join(c.argv[1:3]) for c in runner.docker()]
    gw_i = next(i for i, c in enumerate(runner.docker()) if c.argv[1] == "create" and GW_NAME in c.argv)
    sb_i = next(i for i, c in enumerate(runner.docker()) if c.argv[1] == "create" and "odin-task-42-v3" in c.argv)
    assert order.index("network create") < gw_i < sb_i
    assert any(c.argv[1:3] == ["start", GW_NAME] for c in runner.docker())


async def test_key_is_never_logged_by_odin(origin: Path, tmp_path: Path) -> None:  # noqa: F811
    from structlog.testing import capture_logs

    def failing_start(call: Any) -> Any:
        if call.argv[0] == "docker" and call.argv[1:3] == ["start", GW_NAME]:
            return ok(code=1, stderr=b"failed: " + KEY.encode())  # even if docker echoed it
        return inner(call)

    runner = _gateway_runner()
    inner = runner.handler
    assert inner is not None
    with capture_logs() as logs:
        ws = await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=0.5))
        await ws.destroy()
        runner.handler = failing_start
        with pytest.raises(SandboxInfraError) as ei:
            await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=0.5))
    assert KEY not in repr(logs) and KEY not in str(ei.value)


async def test_destroy_collects_usage_then_removes_gateway_and_network(origin: Path, tmp_path: Path) -> None:  # noqa: F811
    rec = {"odin_gateway": "usage", "seq": 1, "model": SONNET, "input_tokens": 10, "cost_usd": 0.01, "status": 200}
    runner = _gateway_runner([rec])
    ws = await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=0.5))
    assert [u.cost_usd for u in await ws.llm_usage()] == [0.01]
    runner.calls.clear()
    await ws.destroy()
    steps = [c.argv[1:3] for c in runner.docker()]
    i_cp = steps.index(["cp", f"{GW_NAME}:/run/odin-gateway/usage.jsonl"])
    i_rm_gw = next(i for i, c in enumerate(runner.docker()) if c.argv[1] == "rm" and GW_NAME in c.argv)
    i_net = steps.index(["network", "rm"])
    assert i_cp < i_rm_gw < i_net
    assert [u.seq for u in await ws.llm_usage()] == [1]  # cached after destroy
    assert ws.llm_gateway is None


async def test_gateway_needs_a_key_and_the_proxy_mode(origin: Path, tmp_path: Path) -> None:  # noqa: F811
    runner = _gateway_runner()
    with pytest.raises(SandboxInfraError, match="ODIN_ANTHROPIC_API_KEY") as ei:
        await _sb(runner, tmp_path, key=None).create(spec(origin, llm_budget_usd=0.5))
    assert ei.value.transient is False and runner.docker() == []
    network = replace(CONFIG.network, mode="none")
    with pytest.raises(SandboxInfraError, match="NETWORK_MODE=proxy"):
        await _sb(runner, tmp_path, network=network).create(spec(origin, llm_budget_usd=0.5))
    assert runner.docker() == []


async def test_no_gateway_without_a_budget(origin: Path, tmp_path: Path) -> None:  # noqa: F811
    runner = _gateway_runner()
    ws = await _sb(runner, tmp_path).create(spec(origin))
    assert ws.llm_gateway is None and await ws.llm_usage() == []
    assert not any(GW_NAME in " ".join(c.argv) for c in runner.calls)
    (sb_create,) = [c for c in runner.docker("create") if "odin-task-42-v3" in c.argv]
    assert not any(e.startswith("ANTHROPIC_") for e in _flag_values(sb_create.argv, "--env"))


async def test_gateway_start_failure_leaves_nothing(origin: Path, tmp_path: Path) -> None:  # noqa: F811
    base = _gateway_runner()
    inner = base.handler
    assert inner is not None

    def handler(call: Any) -> Any:
        if call.argv[0] == "docker" and call.argv[1:3] == ["start", GW_NAME]:
            return ok(code=1, stderr=b"boom")
        return inner(call)

    base.handler = handler
    with pytest.raises(SandboxInfraError, match="gateway"):
        await _sb(base, tmp_path).create(spec(origin, llm_budget_usd=0.5))
    removed = [c.argv[-1] for c in base.docker("rm")]
    assert GW_NAME in removed
    assert any(c.argv[1:3] == ["network", "rm"] for c in base.docker())


async def test_foreign_container_with_the_gateway_name_is_not_removed(origin: Path, tmp_path: Path) -> None:  # noqa: F811
    def handler(call: Any) -> Any:
        if call.argv[0] == "docker" and call.argv[1] == "inspect" and call.argv[-1] == GW_NAME:
            return ok(b" \n")  # exists, without our labels
        return None

    runner = FakeRunner(handler=handler)
    with pytest.raises(SandboxInfraError, match="refusing"):
        await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=0.5))
    assert not any(c.argv[1] == "rm" and GW_NAME in c.argv for c in runner.docker())
