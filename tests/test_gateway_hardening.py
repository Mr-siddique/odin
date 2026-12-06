# ruff: noqa: ASYNC110
"""Chunk 6a dev round 2 (QA-6a F1-F8 and nits, ADR-0016): strict request parsing, strict JSON,
worst-case admission, conservative billing of cut streams and unsettled requests, usage collection
that never reports an unknown spend as zero, and the repository update route. Fake upstreams only.
"""

import asyncio
import contextlib
import json
import math
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from odin.config import Settings
from odin.domain.pricing import MAX_TOKENS_PER_FIELD, TokenUsage, cost_usd, usage_from_api
from odin.gateway import server as gw
from odin.sandbox.errors import SandboxError
from odin.sandbox.gateway import SPEND_UNKNOWN, UNSETTLED, parse_usage_lines
from odin.services.budget import event_cost
from tests.conftest import API_TOKEN
from tests.test_gateway import (
    GW_NAME,
    KEY,
    PRICES,
    SONNET,
    STREAM,
    USAGE,
    Capture,
    Rig,
    Upstream,
    _gateway_runner,
    _sb,
    _serve,
    _usage_lines,
    body,
    cfg,
    rig,
)
from tests.test_sandbox import ok, origin, spec

assert rig is not None and origin is not None  # fixtures


async def _raw(rig: Rig, data: bytes) -> bytes:
    host, port = rig.url.removeprefix("http://").split(":")
    reader, writer = await asyncio.open_connection(host, int(port))
    writer.write(data)
    await writer.drain()
    out = await reader.read()
    writer.close()
    return out


def _post(target: str, extra_head: bytes, payload: bytes) -> bytes:
    return (
        f"POST {target} HTTP/1.1\r\n".encode()
        + extra_head
        + f"content-length: {len(payload)}\r\n\r\n".encode()
        + payload
    )


async def _gateway(upstream: Upstream, **kw: Any) -> tuple[gw.Gateway, list[asyncio.Server], str]:
    up_srv, up_port = await _serve(upstream.handle)
    config = cfg(
        upstream=gw.Upstream.parse(f"http://127.0.0.1:{up_port}", allow_insecure=True),
        listen_host="127.0.0.1",
        port=0,
        **kw,
    )
    g = gw.Gateway(config, KEY)
    srv = await g.serve()
    return g, [up_srv, srv], f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}"


# -- F1: strict heads, clean forwarded headers ------------------------------------------------------


@pytest.mark.parametrize(
    "head",
    [
        b"user-agent: a\nx-api-key: mine\r\n",  # bare LF inside a value
        b"user-agent: a\rb\r\n",  # bare CR
        b"user-agent: a\x00b\r\n",  # NUL
        b"user-agent: a\x0bb\r\n",  # other control character
        b"user-agent: a\x7fb\r\n",  # DEL
        b"user-agent: a\r\n folded\r\n",  # obs-fold
        b"user-agent: a\r\n\tfolded\r\n",
        b"x-bad\x01name: a\r\n",
    ],
)
async def test_request_heads_with_control_characters_are_refused(rig: Rig, head: bytes) -> None:
    out = await _raw(rig, _post("/v1/messages", head, body()))
    assert out.startswith(b"HTTP/1.1 400"), out[:40]
    assert rig.upstream.requests == []


async def test_tab_and_obs_text_in_received_values_are_parsed_but_not_forwarded(rig: Rig) -> None:
    out = await _raw(rig, _post("/v1/messages", b"user-agent: a\tb\r\n", body()))
    assert out.startswith(b"HTTP/1.1 200")
    assert rig.upstream.requests[-1][2]["user-agent"] == "a\tb"
    out = await _raw(rig, _post("/v1/messages", "user-agent: caf\xe9\r\n".encode("latin-1"), body()))
    assert out.startswith(b"HTTP/1.1 400")  # not printable ASCII: never written upstream


def test_request_bytes_recheck_every_header_before_writing() -> None:
    g = gw.Gateway(cfg(), KEY)
    good = gw.decide("POST", "/v1/messages", [("user-agent", "x")], body(), cfg())
    assert isinstance(good, gw.Forward)
    head = g._request_bytes(good).split(b"\r\n\r\n", 1)[0].decode()
    assert "content-type: application/json" in head and head.count("\r\n") == 7
    for bad in ([("user-agent", "a\nb")], [("x\nx", "a")], [("user-agent", "caf\xe9")]):
        with pytest.raises(ValueError):
            g._request_bytes(gw.Forward(**{**vars(good), "headers": bad}))
    with pytest.raises(ValueError):
        g._request_bytes(gw.Forward(**{**vars(good), "path": "/v1/messages HTTP/1.1\r\nx: y"}))


def test_client_content_type_is_replaced() -> None:
    d = gw.decide("POST", "/v1/messages", [("Content-Type", "text/evil")], body(), cfg())
    assert isinstance(d, gw.Forward) and "content-type" not in dict(d.headers)


# -- F2 / F6: strict JSON --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b'{"model":"claude-sonnet-5-5","model":"claude-sonnet-5-5","max_tokens":1,"messages":[]}',
        b'{"model":"claude-sonnet-5-5","max_tokens":1,"messages":[{"a":1,"a":2}]}',
        b'{"model":"claude-sonnet-5-5","max_tokens":1,"messages":[],"x":NaN}',
        b'{"model":"claude-sonnet-5-5","max_tokens":1,"messages":[],"x":-Infinity}',
        b'{"model":"claude-sonnet-5-5","max_tokens":1,"messages":[],"x":' + b"[" * 64 + b"]" * 64 + b"}",
        b'{"model":"claude-sonnet-5-5","max_tokens":1,"messages":[],"x":' + b"[" * 5000 + b"]" * 5000 + b"}",
    ],
)
def test_ambiguous_or_hostile_json_is_refused(raw: bytes) -> None:
    d = gw.decide("POST", "/v1/messages", [], raw, cfg())
    assert isinstance(d, gw.Refusal) and d.reason == "json" and d.status == 400


def test_json_depth_and_value_limits() -> None:
    ok_depth = b"[" * 63 + b"]" * 63
    assert gw.parse_json(b'{"x":' + ok_depth + b"}", 10**6)
    with pytest.raises(ValueError, match="too many"):
        gw.parse_json(b"[" + b"0," * 200 + b"0]", 1000)  # 201 values > 1000 // 8
    assert gw.parse_json(b"[" + b"0," * 100 + b"0]", 1000)


def test_forwarded_body_is_compact_utf8_and_survives_lone_surrogates() -> None:
    d = gw.decide("POST", "/v1/messages", [], body(messages=[{"role": "user", "content": "héllo ✓"}]), cfg())
    assert isinstance(d, gw.Forward) and "héllo ✓".encode() in d.body
    d = gw.decide("POST", "/v1/messages", [], body()[:-1] + b',"x":"\\ud800"}', cfg())
    assert isinstance(d, gw.Forward) and b"\\ud800" in d.body


# -- F5: price-changing fields -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "allowed"),
    [
        ({"speed": "fast"}, False),
        ({"speed": "standard"}, True),
        ({"inference_geo": "us"}, False),
        ({"inference_geo": "global"}, True),
        ({"service_tier": "priority"}, False),
        ({"service_tier": "auto"}, True),
        ({"service_tier": "standard_only"}, True),
    ],
)
def test_price_changing_fields(extra: dict[str, Any], allowed: bool) -> None:
    d = gw.decide("POST", "/v1/messages", [], body(**extra), cfg())
    assert isinstance(d, gw.Forward) is allowed
    if not allowed:
        assert isinstance(d, gw.Refusal) and d.reason == next(iter(extra))


def test_context_1m_is_not_allowed_by_default() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert not any(gw.beta_allowed("context-1m-2025-08-07", [b]) for b in s.gateway_allowed_betas)
    d = gw.decide("POST", "/v1/messages", [("anthropic-beta", "context-1m-2025-08-07")], body(), cfg())
    assert isinstance(d, gw.Forward) and d.stripped_betas == ("context-1m-2025-08-07",)
    s = Settings(_env_file=None, gateway_allowed_betas=["context-1m-*"])  # type: ignore[call-arg]
    assert s.gateway_allowed_betas == ("context-1m-*",)


# -- F4: worst-case admission ----------------------------------------------------------------------


def test_worst_input_price_and_bounds() -> None:
    p = PRICES[SONNET]
    assert gw.worst_input_price(p, None) == p.input / 1e6
    assert gw.worst_input_price(p, "5m") == p.cache_write_5m / 1e6
    assert gw.worst_input_price(p, "1h") == p.cache_write_1h / 1e6
    plain = body()
    assert gw.cache_write_kind(plain) is None
    five_min = body(system=[{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}])
    assert gw.cache_write_kind(five_min) == "5m"
    one_hour = body(system=[{"type": "text", "text": "s", "cache_control": {"type": "ephemeral", "ttl": "1h"}}])
    assert gw.cache_write_kind(one_hour) == "1h"
    image = body(messages=[{"role": "user", "content": [{"type": "image", "source": {"data": "x"}}]}])
    assert gw.input_token_bound(image.replace(b" ", b"")) >= gw.TOKENS_PER_IMAGE


def test_lower_max_tokens_keeps_a_manual_thinking_budget_below_it() -> None:
    thinking = {"type": "enabled", "budget_tokens": 6000}
    d = gw.decide("POST", "/v1/messages", [], body(max_tokens=8000, thinking=thinking), cfg())
    assert isinstance(d, gw.Forward)
    lowered = gw.lower_max_tokens(d, 3000)
    assert lowered is not None and lowered.max_tokens == 3000
    data = json.loads(lowered.body)
    assert data["max_tokens"] == 3000 and data["thinking"]["budget_tokens"] == 2999
    assert gw.lower_max_tokens(d, 1024) is None  # no valid thinking budget fits
    assert gw.lower_max_tokens(d, 0) is None


async def test_count_tokens_is_not_asked_when_the_byte_bound_fits(rig: Rig) -> None:
    async with AsyncClient(base_url=rig.url) as c:
        assert (await c.post("/v1/messages", content=body())).status_code == 200
    assert [r[1] for r in rig.upstream.requests] == ["/v1/messages"]


async def test_measured_input_that_cannot_fit_is_refused_with_402() -> None:
    upstream = Upstream(count=100_000)  # count_tokens works: the input really doesn't fit
    g, servers, url = await _gateway(upstream, budget_usd=0.0001)
    big = body(messages=[{"role": "user", "content": "y" * 100_000}])  # >= 100k tokens by the bound
    async with AsyncClient(base_url=url) as c:
        r = await c.post("/v1/messages", content=big)
    for s in servers:
        s.close()
    assert r.status_code == 402 and r.headers["x-should-retry"] == "false"
    assert r.json()["error"]["type"] == "billing_error" and "budget" in r.json()["error"]["message"]
    assert [x[1] for x in upstream.requests] == ["/v1/messages/count_tokens"]
    assert g.spent_usd == 0 and g.reserved_usd == 0


async def test_one_hour_cache_writes_are_admitted_at_the_one_hour_price() -> None:
    upstream = Upstream(count=1000)
    # 1000 tokens * 1.05 at $4/MTok (1h write) = $0.0042 input; budget leaves room for 100 output tokens.
    budget = math.ceil(1000 * 1.05) * 4e-6 + 100 * 10e-6
    _, servers, url = await _gateway(upstream, budget_usd=budget, min_output_tokens=1)
    sys_block = [{"type": "text", "text": "s" * 50_000, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    async with AsyncClient(base_url=url) as c:
        r = await c.post("/v1/messages", content=body(system=sys_block, max_tokens=5000))
    for s in servers:
        s.close()
    assert r.status_code == 200
    sent = json.loads(next(x[3] for x in upstream.requests if x[1] == "/v1/messages"))
    assert sent["max_tokens"] in (99, 100)


@pytest.mark.parametrize("rig", [{"concurrency": 2, "budget": 0.02, "min_output": 1}], indirect=True)
async def test_parallel_requests_reserve_their_worst_case(rig: Rig) -> None:
    """Two slots: the second request's admission counts the first one's reservation, so together
    they can't be admitted beyond the budget (it waits for the first to settle, then re-checks)."""
    rig.upstream.hold = asyncio.Event()
    async with AsyncClient(base_url=rig.url, timeout=10) as c:
        a = asyncio.create_task(c.post("/v1/messages", content=body(max_tokens=1500)))  # worst ~$0.015
        while rig.gateway.reserved_usd == 0:
            await asyncio.sleep(0.01)
        b = asyncio.create_task(c.post("/v1/messages", content=body(max_tokens=1500)))
        await asyncio.sleep(0.2)
        assert len([r for r in rig.upstream.requests if r[1] == "/v1/messages"]) == 1  # b waits
        rig.upstream.hold.set()
        ra, rb = await asyncio.gather(a, b)
    assert ra.status_code == 200
    # a cost $0.0145 (the fake's usage): b is then lowered to what is left, never over the budget.
    sent = [json.loads(r[3]) for r in rig.upstream.requests if r[1] == "/v1/messages"]
    assert rb.status_code == 200 and len(sent) == 2 and sent[1]["max_tokens"] < 1500
    assert rig.gateway.reserved_usd == 0


# -- F6: one slot per open request, "started" before forwarding ------------------------------------


async def test_open_request_slots_bound_concurrent_bodies() -> None:
    upstream = Upstream(hold=asyncio.Event())
    _, servers, url = await _gateway(upstream, max_open_requests=1)
    async with AsyncClient(base_url=url, timeout=10) as c:
        first = asyncio.create_task(c.post("/v1/messages", content=body()))
        while not upstream.requests:
            await asyncio.sleep(0.01)
        count = asyncio.create_task(c.post("/v1/messages", content=body()))
        await asyncio.sleep(0.2)
        assert len(upstream.requests) == 1 and not count.done()  # waits for the open slot
        assert upstream.hold is not None
        upstream.hold.set()
        assert (await first).status_code == 200 and (await count).status_code == 200
        assert len(upstream.requests) == 2
    for s in servers:
        s.close()


async def test_an_unsettled_request_is_billed_at_its_reservation(rig: Rig) -> None:
    rig.upstream.hold = asyncio.Event()
    async with AsyncClient(base_url=rig.url, timeout=10) as c:
        task = asyncio.create_task(c.post("/v1/messages", content=body(max_tokens=2000)))
        while not rig.upstream.requests:
            await asyncio.sleep(0.01)
        # The gateway dies now: Odin finds a "started" record without its "usage".
        (unsettled,) = parse_usage_lines(rig.usage_file.read_bytes())
        reserve = rig.gateway.reserved_usd
        assert unsettled.basis == UNSETTLED and unsettled.estimated and unsettled.cost_usd == pytest.approx(reserve)
        assert reserve >= 2000 * 10e-6
        rig.upstream.hold.set()
        await task
    (settled,) = parse_usage_lines(rig.usage_file.read_bytes())
    assert settled.basis == "metered" and not settled.estimated and settled.cost_usd == pytest.approx(0.0145)


async def test_a_usage_file_near_the_collection_limit_stops_admitting(tmp_path: Path) -> None:
    """Simplification 3: no running-total fallback; the gateway keeps its file readable instead
    (it stops admitting before the file reaches what Odin copies out)."""
    upstream = Upstream()
    usage = tmp_path / "u.jsonl"
    limit = 3 * gw.LEDGER_HEADROOM_BYTES
    usage.write_bytes(b"x" * (limit - gw.LEDGER_HEADROOM_BYTES - 300))  # room for about one request
    _, servers, url = await _gateway(upstream, usage_file=str(usage), usage_file_limit=limit)
    async with AsyncClient(base_url=url) as c:
        first = await c.post("/v1/messages", content=body())
        second = await c.post("/v1/messages", content=body())
    for s in servers:
        s.close()
    assert first.status_code == 200
    assert second.status_code == 402 and second.headers["x-should-retry"] == "false"
    assert "usage log is full" in second.json()["error"]["message"]
    assert [r[1] for r in upstream.requests] == ["/v1/messages"] and usage.stat().st_size <= limit


async def test_an_unwritable_ledger_stops_admitting(tmp_path: Path) -> None:
    upstream = Upstream()
    g, servers, url = await _gateway(upstream, usage_file=str(tmp_path / "missing-dir" / "u.jsonl"))
    async with AsyncClient(base_url=url) as c:
        first = await c.post("/v1/messages", content=body())
        second = await c.post("/v1/messages", content=body())
    for s in servers:
        s.close()
    assert g.ledger_failed and first.status_code == second.status_code == 500
    assert second.headers["x-should-retry"] == "false"
    assert upstream.requests == [] and g.reserved_usd == 0  # nothing unrecorded was forwarded


# -- F7: cut streams -------------------------------------------------------------------------------


def _ev(name: str, data: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


async def _cut_stream(after_cut: str, *, drain_timeout: float = 5.0) -> tuple[gw.Gateway, bytes]:
    """A client reads the first content and hangs up; the upstream then does ``after_cut``:
    ``finish`` (sends its usage), ``stall`` (sends nothing more) or ``reset`` (drops)."""
    release = asyncio.Event()
    stall = asyncio.Event()

    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await gw._read_request(reader, 10**8)
        start = {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 10, "output_tokens": 1}}}
        delta = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "lorem " * 50}}
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\r\n" + _ev("message_start", start))
        writer.write(_ev("content_block_delta", delta) * 20)
        await writer.drain()
        await release.wait()
        with contextlib.suppress(Exception):
            for _ in range(20):
                writer.write(_ev("content_block_delta", delta))
                await writer.drain()
                await asyncio.sleep(0.01)
            if after_cut == "finish":
                end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 900}}
                writer.write(_ev("message_delta", end) + _ev("message_stop", {"type": "message_stop"}))
                await writer.drain()
            elif after_cut == "stall":
                await stall.wait()
        if after_cut == "reset":
            writer.transport.abort()
        else:
            writer.close()

    up_srv, up_port = await _serve(upstream)
    config = cfg(
        upstream=gw.Upstream.parse(f"http://127.0.0.1:{up_port}", allow_insecure=True),
        listen_host="127.0.0.1",
        port=0,
        drain_timeout=drain_timeout,
    )
    g = gw.Gateway(config, KEY)
    srv = await g.serve()
    reader, writer = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
    b = body(stream=True, max_tokens=4000)
    writer.write(f"POST /v1/messages HTTP/1.1\r\ncontent-length: {len(b)}\r\n\r\n".encode() + b)
    await writer.drain()
    got = b""
    while got.count(b"event: content_block_delta") < 20:
        got += await reader.read(65536)
    writer.transport.abort()
    release.set()
    for _ in range(300):
        if g.seq:
            break
        await asyncio.sleep(0.02)
    stall.set()
    srv.close()
    up_srv.close()
    return g, got


async def test_cut_stream_is_drained_to_its_real_usage(capsys: Capture) -> None:
    g, _ = await _cut_stream("finish")
    (rec,) = _usage_lines(capsys)
    assert rec["complete"] is True and rec["estimated"] is False and rec["output_tokens"] == 900
    assert g.spent_usd == pytest.approx((10 * 2 + 900 * 10) / 1e6)


@pytest.mark.parametrize("after_cut", ["stall", "reset"])
async def test_cut_stream_without_usage_is_billed_max_tokens(capsys: Capture, after_cut: str) -> None:
    g, _ = await _cut_stream(after_cut, drain_timeout=0.3)
    (rec,) = _usage_lines(capsys)
    assert rec["complete"] is False and rec["estimated"] is True
    assert rec["input_tokens"] == 10 and rec["output_tokens"] == 4000
    assert g.spent_usd == pytest.approx((10 * 2 + 4000 * 10) / 1e6) and g.reserved_usd == 0


async def test_request_sent_but_no_response_is_billed_conservatively(capsys: Capture) -> None:
    async def upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await gw._read_request(reader, 10**8)
        writer.transport.abort()  # the API got it, then the connection died

    up_srv, up_port = await _serve(upstream)
    g = gw.Gateway(
        cfg(upstream=gw.Upstream.parse(f"http://127.0.0.1:{up_port}", allow_insecure=True),
            listen_host="127.0.0.1", port=0),
        KEY,
    )  # fmt: skip
    srv = await g.serve()
    async with AsyncClient(base_url=f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}") as c:
        r = await c.post("/v1/messages", content=body(max_tokens=700))
    srv.close()
    up_srv.close()
    assert r.status_code == 502
    (rec,) = _usage_lines(capsys)
    assert rec["estimated"] is True and rec["output_tokens"] == 700 and rec["cost_usd"] >= 700 * 10e-6


async def test_upstream_unreachable_before_sending_is_not_billed(tmp_path: Path, capsys: Capture) -> None:
    srv, port = await _serve(lambda r, w: w.close())
    srv.close()
    await srv.wait_closed()
    usage = tmp_path / "u.jsonl"
    g = gw.Gateway(cfg(upstream=gw.Upstream.parse(f"http://127.0.0.1:{port}", allow_insecure=True),
                       listen_host="127.0.0.1", port=0, usage_file=str(usage)), KEY)  # fmt: skip
    g_srv = await g.serve()
    async with AsyncClient(base_url=f"http://127.0.0.1:{g_srv.sockets[0].getsockname()[1]}") as c:
        assert (await c.post("/v1/messages", content=body())).status_code == 502
    g_srv.close()
    assert _usage_lines(capsys) == [] and g.spent_usd == 0 and g.reserved_usd == 0
    assert parse_usage_lines(usage.read_bytes()) == []  # started + unbilled: nothing to bill


# -- nits: token counts and old events -----------------------------------------------------------


def test_huge_negative_and_non_integer_token_counts_are_clamped_and_marked() -> None:
    t = usage_from_api({"input_tokens": 10**400, "output_tokens": 5})
    assert t.input_tokens == MAX_TOKENS_PER_FIELD and t.suspect
    assert cost_usd(t, PRICES[SONNET]) > 1000  # conservative, and no OverflowError
    assert usage_from_api({"input_tokens": -3}).suspect and usage_from_api({"input_tokens": 1.5}).suspect
    assert not usage_from_api({"input_tokens": None, "output_tokens": 3}).suspect
    assert cost_usd(TokenUsage(input_tokens=10**400), PRICES[SONNET]) == MAX_TOKENS_PER_FIELD * 2 / 1e6


async def test_absurd_usage_from_the_upstream_is_recorded_as_estimated(rig: Rig, capsys: Capture) -> None:
    rig.upstream.stream_body = STREAM.replace(b'"output_tokens": 500', b'"output_tokens": ' + b"9" * 500)
    async with AsyncClient(base_url=rig.url) as c, c.stream("POST", "/v1/messages", content=body(stream=True)) as r:
        await r.aread()
    (rec,) = _usage_lines(capsys)
    assert rec["estimated"] is True and rec["output_tokens"] == MAX_TOKENS_PER_FIELD


def test_event_cost_prices_top_level_one_hour_cache_writes() -> None:
    payload = {"model": SONNET, "input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 1000,
               "cache_creation_1h_input_tokens": 1000, "cache_read_input_tokens": 0}  # fmt: skip
    assert event_cost(payload, PRICES) == pytest.approx(1000 * 4 / 1e6)
    nested = {"model": SONNET, **USAGE}
    assert event_cost(nested, PRICES) == pytest.approx(0.0145)


def test_read_key_fails_if_the_key_file_cannot_be_deleted(tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text(KEY)
    tmp_path.chmod(0o500)  # the directory: no deleting
    try:
        with pytest.raises(SystemExit, match="cannot delete"):
            gw.read_key(str(key_file))
    finally:
        tmp_path.chmod(0o700)


# -- F3: collection never reports an unknown spend as zero -----------------------------------------


def _usage_tar_bytes(data: bytes, name: str) -> bytes:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo(name)
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def test_parse_usage_lines_settles_started_records() -> None:
    lines = [
        {"odin_gateway": "started", "seq": 1, "model": SONNET, "reserve_usd": 0.3},
        {"odin_gateway": "usage", "seq": 1, "model": SONNET, "cost_usd": 0.01, "status": 200},
        {"odin_gateway": "started", "seq": 2, "model": SONNET, "reserve_usd": 0.4},
        {"odin_gateway": "unbilled", "seq": 2, "status": 529},
        {"odin_gateway": "started", "seq": 3, "model": SONNET, "reserve_usd": 0.5},
        {"odin_gateway": "usage", "seq": 4, "model": SONNET, "cost_usd": 0.2, "estimated": True},
    ]
    recs = parse_usage_lines("\n".join(json.dumps(x) for x in lines).encode())
    assert [(r.seq, r.cost_usd, r.estimated, r.basis) for r in recs] == [
        (1, 0.01, False, "metered"),
        (3, 0.5, True, UNSETTLED),
        (4, 0.2, True, "metered"),
    ]
    agent = recs[1].as_agent_usage()
    assert agent.estimated and agent.estimate_basis == UNSETTLED and agent.cost_usd == 0.5
    assert recs[0].as_agent_usage().estimate_basis is None


async def test_unreadable_usage_is_the_whole_run_budget(origin: Path, tmp_path: Path) -> None:
    runner = _gateway_runner()
    inner = runner.handler
    assert inner is not None

    def handler(call: Any) -> Any:
        cp = call.argv[2] if call.argv[0] == "docker" and call.argv[1] == "cp" else ""
        if cp == f"{GW_NAME}:/run/odin-gateway/usage.jsonl":
            return ok(code=1, stderr=b"Error response from daemon: i/o timeout")
        return inner(call)

    runner.handler = handler
    ws = await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=2.0))
    (rec,) = await ws.llm_usage()
    assert rec.basis == SPEND_UNKNOWN and rec.estimated and rec.cost_usd == 2.0 and rec.run_id == "v3"


async def test_a_missing_gateway_is_not_zero_spend(origin: Path, tmp_path: Path) -> None:
    runner = _gateway_runner()
    inner = runner.handler
    assert inner is not None

    def handler(call: Any) -> Any:
        if call.argv[0] == "docker" and call.argv[1] == "cp" and call.argv[2].startswith(f"{GW_NAME}:"):
            return ok(code=1, stderr=b"Error response from daemon: No such container: " + GW_NAME.encode())
        return inner(call)

    runner.handler = handler
    ws = await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=1.5))
    with pytest.raises(SandboxError):
        await ws._gateways.read_usage(GW_NAME)
    (rec,) = await ws.llm_usage()
    assert rec.basis == "spend_unknown" and rec.cost_usd == 1.5


async def test_destroy_keeps_and_stops_a_gateway_whose_usage_is_unreadable(origin: Path, tmp_path: Path) -> None:
    runner = _gateway_runner([{"odin_gateway": "usage", "seq": 1, "model": SONNET, "cost_usd": 0.25, "status": 200}])
    inner = runner.handler
    assert inner is not None
    broken = {"on": True}

    def handler(call: Any) -> Any:
        is_cp = call.argv[0] == "docker" and call.argv[1] == "cp"
        if broken["on"] and is_cp and call.argv[2].startswith(f"{GW_NAME}:"):
            return ok(code=1, stderr=b"Error response from daemon: context deadline exceeded")
        return inner(call)

    runner.handler = handler
    ws = await _sb(runner, tmp_path).create(spec(origin, llm_budget_usd=2.0))
    runner.calls.clear()
    await ws.destroy()
    steps = [c.argv[1:3] for c in runner.docker()]
    assert ["stop", "--time"] in steps
    assert not any(c.argv[1] == "rm" and GW_NAME in c.argv for c in runner.docker())
    assert ["network", "rm"] not in steps  # the gateway is still attached
    assert ws.llm_gateway == GW_NAME
    (unknown,) = await ws.llm_usage()
    assert unknown.basis == "spend_unknown" and unknown.cost_usd == 2.0
    broken["on"] = False  # docker recovers: the stopped gateway's records are still there
    assert [u.cost_usd for u in await ws.llm_usage()] == [0.25]


# -- F8: repository update route --------------------------------------------------------------------


async def test_repository_patch_updates_overrides(client: AsyncClient) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    created = (await client.post("/api/repositories", json={"full_name": "acme/p"}, headers=auth)).json()
    url = f"/api/repositories/{created['id']}"
    r = await client.patch(url, json={"budget_usd": 3.5, "checks": {"tests": "  make test  "}}, headers=auth)
    assert r.status_code == 200 and r.json()["budget_usd"] == 3.5 and r.json()["checks"] == {"tests": "make test"}
    assert r.json()["trigger_label"] == "agent" and r.json()["full_name"] == "acme/p"
    r = await client.patch(url, json={"trigger_label": " odin "}, headers=auth)
    assert r.status_code == 200 and r.json()["checks"] == {"tests": "make test"}  # untouched
    assert r.json()["trigger_label"] == "odin" and r.json()["budget_usd"] == 3.5  # untouched
    r = await client.patch(url, json={"budget_usd": None, "checks": None}, headers=auth)
    assert r.status_code == 200 and r.json()["budget_usd"] is None and not r.json()["checks"]
    listed = (await client.get("/api/repositories", headers=auth)).json()
    assert next(x for x in listed if x["id"] == created["id"])["trigger_label"] == "odin"


@pytest.mark.parametrize(
    "bad",
    [
        {"budget_usd": -1},
        {"budget_usd": 10_001},
        {"sandbox_image": "python:3.12"},  # removed field (ADR-0021)
        {"checks": {"install": "make deps"}},
        {"trigger_label": None},
        {"trigger_label": ""},
        {"trigger_label": "x" * 51},
        {"trigger_label": "a\nb"},
        {"full_name": "other/repo"},
        {"enabled": None},  # ``enabled`` is patchable since decision 32 (ADR-0022), but never null
        {"enabled": "maybe"},
    ],
)
async def test_repository_patch_validates_like_create(client: AsyncClient, bad: dict[str, Any]) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    created = (await client.post("/api/repositories", json={"full_name": "acme/v"}, headers=auth)).json()
    r = await client.patch(f"/api/repositories/{created['id']}", json=bad, headers=auth)
    assert r.status_code == 422


async def test_repository_patch_needs_auth_and_an_existing_repository(client: AsyncClient) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    assert (await client.patch("/api/repositories/999999", json={"budget_usd": 1}, headers=auth)).status_code == 404
    created = (await client.post("/api/repositories", json={"full_name": "acme/w"}, headers=auth)).json()
    r = await client.patch(f"/api/repositories/{created['id']}", json={"budget_usd": 1})
    assert r.status_code == 401
