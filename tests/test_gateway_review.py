# ruff: noqa: ASYNC110
"""Chunk 6a senior review (ADR-0016): H1, M1-M6, simplifications 1/3/4 and the nits. Each test
fails without its fix. Fake upstreams and fake docker runners only; never the real API.
"""

import asyncio
import dataclasses
import io
import json
import random
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from odin.agents.usage import AgentUsage
from odin.config import Settings
from odin.db.models import Repository, TaskEvent
from odin.domain.pricing import UnknownModelPrice, price_for
from odin.gateway import server as gw
from odin.sandbox.gateway import SPEND_UNKNOWN, UNSETTLED, GatewayUsage, parse_usage_lines
from odin.sandbox.network import log_opts
from odin.services.budget import REPLACED, record_usage, task_spend
from odin.worker import cli
from odin.worker.runner import gateway_usage_recorder
from tests.conftest import API_TOKEN
from tests.test_budget import _seed
from tests.test_gateway import GW_NAME, PRICES, SONNET, USAGE, Capture, Rig, Upstream, _sb, body, cfg, rig, sse
from tests.test_gateway_hardening import _gateway, _post, _raw
from tests.test_sandbox import FakeRunner, ok, origin, sandbox, spec

assert rig is not None and origin is not None  # fixtures

Sessionmaker = async_sessionmaker[AsyncSession]


def _records(capsys: Capture) -> list[dict[str, Any]]:
    return [r for r in map(json.loads, capsys.readouterr().out.splitlines()) if r.get("odin_gateway") == "usage"]


def _big(**kw: Any) -> bytes:
    """~400k bytes of cached system prompt and max_tokens 32000 on Sonnet: the byte bound ($1 of
    5-minute writes + $0.32 output) does not fit a fresh $1 budget, so count_tokens is asked."""
    system = [{"type": "text", "text": "z" * 400_000, "cache_control": {"type": "ephemeral"}}]
    return body(max_tokens=32000, system=system, **kw)


# -- H1: an unmeasurable request is retryable, never "budget exhausted" -----------------------------


@pytest.mark.parametrize(("count", "count_status"), [(None, 200), (50, 429), (50, 503), (50, 529)])
async def test_count_tokens_failure_on_a_fresh_budget_is_a_retryable_503(count: int | None, count_status: int) -> None:
    upstream = Upstream(count=count, count_status=count_status)
    g, servers, url = await _gateway(upstream, budget_usd=1.0)
    async with AsyncClient(base_url=url, timeout=10) as c:
        r = await c.post("/v1/messages", content=_big())
    for s in servers:
        s.close()
    assert r.status_code == 503, r.text
    assert r.headers["retry-after"] == "10" and r.headers["x-should-retry"] == "true"
    assert r.json()["error"]["type"] != "billing_error" and "budget exhausted" not in r.text
    assert [x[1] for x in upstream.requests] == ["/v1/messages/count_tokens"]  # never forwarded
    assert g.spent_usd == 0 and g.in_flight == 0 and g.reserved_usd == 0


async def test_count_tokens_timeout_is_a_retryable_503(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gw, "COUNT_TOKENS_TIMEOUT", 0.2)
    upstream = Upstream(hold=asyncio.Event())
    _, servers, url = await _gateway(upstream, budget_usd=1.0, retry_after_seconds=7)
    async with AsyncClient(base_url=url, timeout=10) as c:
        r = await c.post("/v1/messages", content=_big())
    assert upstream.hold is not None
    upstream.hold.set()
    for s in servers:
        s.close()
    assert r.status_code == 503 and r.headers["retry-after"] == "7"


async def test_count_tokens_rejecting_the_request_is_a_final_400() -> None:
    upstream = Upstream(count_status=400)
    _, servers, url = await _gateway(upstream, budget_usd=1.0)
    async with AsyncClient(base_url=url, timeout=10) as c:
        r = await c.post("/v1/messages", content=_big())
    for s in servers:
        s.close()
    assert r.status_code == 400 and r.headers["x-should-retry"] == "false"
    assert [x[1] for x in upstream.requests] == ["/v1/messages/count_tokens"]


async def test_a_measured_request_that_fits_is_forwarded_after_count_tokens() -> None:
    upstream = Upstream(count=100_000)  # the real size: 100k tokens, fits $1
    _, servers, url = await _gateway(upstream, budget_usd=1.0)
    async with AsyncClient(base_url=url, timeout=10) as c:
        r = await c.post("/v1/messages", content=_big())
    for s in servers:
        s.close()
    assert r.status_code == 200
    assert [x[1] for x in upstream.requests] == ["/v1/messages/count_tokens", "/v1/messages"]


def test_retryable_refusal_settings_are_bounded() -> None:
    with pytest.raises(ValueError):
        cfg(retry_after_seconds=61)  # Claude Code gives up at once above 60
    with pytest.raises(ValueError):
        cfg(min_output_tokens=40_000)  # above max_output_tokens
    with pytest.raises(ValueError):
        Settings(_env_file=None, gateway_min_output_tokens=40_000)  # type: ignore[call-arg]


# -- M1 + simplification 4: in-flight count, admission timeout --------------------------------------


def _forward() -> gw.Forward:
    d = gw.decide("POST", "/v1/messages", [], body(), cfg())
    assert isinstance(d, gw.Forward)
    return d


def test_reservations_are_exactly_zero_when_nothing_is_in_flight() -> None:
    """The reviewer's residue repro: with ``reserved -= r`` (clamped at 0) about 23 % of
    overlapping pairs left a tiny positive residue, and an idle gateway then waited forever for a
    settle that never came. The in-flight count resets the sum to exactly 0."""
    g = gw.Gateway(cfg(max_concurrent=2), "k")
    fwd = _forward()
    rnd = random.Random(1)  # noqa: S311 - the reviewer's seeded repro, not crypto
    for _ in range(2000):
        a = rnd.randint(1000, 400000) * 2.5 / 1e6 + rnd.randint(1000, 32000) * 10 / 1e6
        b = rnd.randint(1000, 400000) * 2.5 / 1e6 + rnd.randint(1000, 32000) * 10 / 1e6
        ra, rb = g._reserve(fwd, a, 1), g._reserve(fwd, b, 1)
        assert isinstance(ra, gw._Admitted) and isinstance(rb, gw._Admitted) and g.in_flight == 2
        g._release(ra)
        g._release(rb)
        assert g.reserved_usd == 0.0 and g.in_flight == 0


async def test_an_idle_gateway_never_waits_for_a_settle(rig: Rig) -> None:
    """Admission waits on the in-flight count, not on the float sum: even a residue in the sum
    can't make a request wait (it used to hang until the client timed out)."""
    rig.gateway.reserved_usd = 2.7755575615628914e-17  # what 0.1 + 0.2 - 0.1 - 0.2 left behind
    rig.gateway.spent_usd = 0.999
    rig.upstream.count = 10_000_000
    async with AsyncClient(base_url=rig.url, timeout=10) as c:
        r = await asyncio.wait_for(c.post("/v1/messages", content=body(max_tokens=32000)), 5)
    assert r.status_code == 402 and r.json()["error"]["type"] == "billing_error"


@pytest.mark.parametrize("rig", [{"concurrency": 2, "budget": 0.02}], indirect=True)
async def test_admission_wait_times_out_with_a_retryable_503(rig: Rig) -> None:
    rig.gateway.cfg = dataclasses.replace(rig.gateway.cfg, admission_timeout=0.3)
    rig.upstream.hold = asyncio.Event()
    rig.upstream.hold_count = False
    async with AsyncClient(base_url=rig.url, timeout=10) as c:
        a = asyncio.create_task(c.post("/v1/messages", content=body(max_tokens=1500)))  # reserves ~$0.0152
        while rig.gateway.in_flight == 0:
            await asyncio.sleep(0.01)
        b = await c.post("/v1/messages", content=body(max_tokens=1500))  # doesn't fit next to a
        assert b.status_code == 503 and b.headers["x-should-retry"] == "true" and "retry-after" in b.headers
        rig.upstream.hold.set()
        assert (await a).status_code == 200
    assert rig.gateway.in_flight == 0 and rig.gateway.reserved_usd == 0.0


# -- M2: the max_tokens cap keeps a manual thinking budget below it --------------------------------


def test_max_tokens_cap_lowers_the_thinking_budget_too() -> None:
    payload = body(max_tokens=32000, thinking={"type": "enabled", "budget_tokens": 31999})
    d = gw.decide("POST", "/v1/messages", [], payload, cfg(max_output_tokens=16000))
    assert isinstance(d, gw.Forward) and d.max_tokens == 16000
    data = json.loads(d.body)
    assert data["max_tokens"] == 16000 and data["thinking"]["budget_tokens"] == 15999
    small = gw.decide("POST", "/v1/messages", [], payload, cfg(max_output_tokens=1024, min_output_tokens=1))
    assert isinstance(small, gw.Refusal) and small.status == 400 and small.reason == "thinking"


# -- M6 (d): a floor for lowering max_tokens -------------------------------------------------------


@pytest.mark.parametrize(("room", "status"), [(1000, 402), (3000, 200)])
async def test_max_tokens_is_not_lowered_below_the_floor(room: int, status: int) -> None:
    upstream = Upstream(count=10)
    input_cost = 11 * 2e-6  # ceil(10 * 1.05) tokens at $2/MTok
    _, servers, url = await _gateway(upstream, budget_usd=input_cost + room * 10e-6)
    async with AsyncClient(base_url=url, timeout=10) as c:
        r = await c.post("/v1/messages", content=body(max_tokens=32000))
    for s in servers:
        s.close()
    assert r.status_code == status
    if status == 402:
        assert r.json()["error"]["type"] == "billing_error" and r.headers["x-should-retry"] == "false"
        assert [x[1] for x in upstream.requests] == ["/v1/messages/count_tokens"]
    else:
        sent = json.loads(upstream.requests[-1][3])
        assert 2048 <= sent["max_tokens"] <= room


# -- M5: a stream that ends in an error event has its own basis ------------------------------------

START = {"type": "message_start", "message": {"id": "m", "model": SONNET, "usage": {**USAGE, "output_tokens": 1}}}
TEXT = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "partial"}}


async def test_a_stream_ending_in_an_error_event_is_billed_conservatively_as_stream_error(
    rig: Rig, capsys: Capture
) -> None:
    rig.upstream.stream_body = sse(
        ("message_start", START),
        ("content_block_delta", TEXT),
        ("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}),
    )
    async with AsyncClient(base_url=rig.url, timeout=10) as c:
        r = await c.post("/v1/messages", content=body(stream=True))
    assert r.status_code == 200 and b"overloaded_error" in r.content  # relayed as is
    (rec,) = _records(capsys)
    assert rec["basis"] == "stream_error" and rec["estimated"] and not rec["complete"]
    assert rec["input_tokens"] == 1000 and rec["output_tokens"] == 1000  # max_tokens of output
    (parsed,) = parse_usage_lines(rig.usage_file.read_bytes(), "r1")
    assert parsed.basis == "stream_error" and parsed.as_agent_usage().basis == "stream_error"


async def test_a_stream_without_a_delta_usage_is_not_metered(rig: Rig, capsys: Capture) -> None:
    """Nit: ``message_start`` + ``message_stop`` without a parsed ``message_delta`` usage used to
    count as metered (billing the 1 output token of message_start)."""
    rig.upstream.stream_body = sse(("message_start", START), ("message_stop", {"type": "message_stop"}))
    async with AsyncClient(base_url=rig.url, timeout=10) as c:
        await c.post("/v1/messages", content=body(stream=True))
    (rec,) = _records(capsys)
    assert rec["basis"] == "conservative" and rec["estimated"] and rec["output_tokens"] == 1000


# -- nits: framing, drain failure, prices, logs, repository listing ---------------------------------


@pytest.mark.parametrize(
    ("head", "status"),
    [
        (b"content-length: 5\r\n", 400),  # a second, different Content-Length
        (b"transfer-encoding: chunked\r\ntransfer-encoding: chunked\r\n", 400),
    ],
)
async def test_ambiguous_framing_is_refused(rig: Rig, head: bytes, status: int) -> None:
    out = await _raw(rig, _post("/v1/messages", head, body()))
    assert out.startswith(f"HTTP/1.1 {status}".encode()), out[:40]
    assert rig.upstream.requests == []


async def test_identical_duplicate_content_length_is_fine(rig: Rig) -> None:
    payload = body()
    out = await _raw(rig, _post("/v1/messages", f"content-length: {len(payload)}\r\n".encode(), payload))
    assert out.startswith(b"HTTP/1.1 200")


@pytest.mark.parametrize("size", [b"0x{n}", b"+{n}", b"{n_}", b" {n}", b"-0"])
async def test_non_hex_chunk_sizes_are_refused(rig: Rig, size: bytes) -> None:
    payload = body()
    hexlen = f"{len(payload):x}"
    field = size.replace(b"{n}", hexlen.encode()).replace(b"{n_}", f"{hexlen[0]}_{hexlen[1:]}".encode())
    req = b"POST /v1/messages HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n" + field + b"\r\n" + payload
    out = await _raw(rig, req + b"\r\n0\r\n\r\n")
    assert out.startswith(b"HTTP/1.1 400"), (size, out[:40])
    assert rig.upstream.requests == []
    upper = f"{len(payload):X}".encode()
    ok_req = b"POST /v1/messages HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n" + upper + b"\r\n" + payload
    assert (await _raw(rig, ok_req + b"\r\n0\r\n\r\n")).startswith(b"HTTP/1.1 200")


class _BrokenWriter:
    """An upstream connection whose send fails after the request bytes were handed over."""

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        raise ConnectionResetError

    def close(self) -> None:
        pass


async def test_a_drain_failure_after_sending_is_billed_conservatively(
    rig: Rig, capsys: Capture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken() -> tuple[asyncio.StreamReader, Any]:
        return asyncio.StreamReader(), _BrokenWriter()

    monkeypatch.setattr(rig.gateway, "_open_upstream", broken)
    async with AsyncClient(base_url=rig.url, timeout=10) as c:
        r = await c.post("/v1/messages", content=body())
    assert r.status_code == 502
    (rec,) = _records(capsys)
    assert rec["basis"] == "conservative" and rec["estimated"] and rec["cost_usd"] > 0
    assert rig.gateway.spent_usd == pytest.approx(rec["cost_usd"])


def test_price_for_accepts_only_dated_snapshots() -> None:
    assert price_for(SONNET + "-20261201", PRICES) is PRICES[SONNET]
    for model in (SONNET + "-fast", SONNET + "-v2", SONNET + "-2026120", SONNET + "-202612011", SONNET + "-2026-12"):
        with pytest.raises(UnknownModelPrice):
            price_for(model, PRICES)


def test_gateway_and_proxy_logs_are_rotated(tmp_path: Path) -> None:
    assert log_opts("10m", 3) == ["--log-driver=json-file", "--log-opt=max-size=10m", "--log-opt=max-file=3"]
    assert log_opts("", 3) == []
    argv = sandbox(FakeRunner(), tmp_path).networks._proxy_create_argv("p", "h", "img", created=1)
    assert "--log-opt=max-size=10m" in argv and "--log-opt=max-file=3" in argv
    with pytest.raises(ValueError):
        Settings(_env_file=None, gateway_log_max_size="10 MB")  # type: ignore[call-arg]


async def test_legacy_repository_rows_still_list(client: AsyncClient, sessionmaker: Sessionmaker) -> None:
    """``RepositoryOut`` no longer inherits the input validators: a row stored before a rule
    existed (a long or empty trigger label, an odd image reference) must not 500 the listing."""
    async with sessionmaker() as s:
        s.add(Repository(full_name="acme/legacy", trigger_label="x" * 60, sandbox_image="not an image!"))
        s.add(Repository(full_name="acme/empty", trigger_label=""))
        await s.commit()
    r = await client.get("/api/repositories", headers={"Authorization": f"Bearer {API_TOKEN}"})
    assert r.status_code == 200
    labels = {x["full_name"]: x["trigger_label"] for x in r.json()}
    assert labels["acme/legacy"] == "x" * 60 and labels["acme/empty"] == ""


# -- M4: idempotent usage recording -----------------------------------------------------------------


def _gu(seq: int, cost: float, basis: str = "metered", run_id: str = "r1") -> AgentUsage:
    estimated = basis != "metered"
    return GatewayUsage(
        seq=seq, model=SONNET, input_tokens=10, output_tokens=10, cache_creation_input_tokens=0,
        cache_creation_1h_input_tokens=0, cache_read_input_tokens=0, cost_usd=cost, total_usd=cost, status=200,
        complete=not estimated, stop_reason=None, request_id=None, estimated=estimated, basis=basis, run_id=run_id,
    ).as_agent_usage()  # fmt: skip


async def _record(sm: Sessionmaker, task_id: int, usages: Sequence[AgentUsage]) -> float:
    async with sm() as s:
        for u in usages:
            await record_usage(s, task_id, u, PRICES, {"worker_id": "w"})
        await s.commit()
        return await task_spend(s, task_id, PRICES)


async def test_double_collection_does_not_double_count(sessionmaker: Sessionmaker) -> None:
    task_id = await _seed(sessionmaker, [])
    records = [_gu(1, 0.1), _gu(2, 0.2)]
    assert await _record(sessionmaker, task_id, records) == pytest.approx(0.3)
    assert await _record(sessionmaker, task_id, records) == pytest.approx(0.3)  # collected again
    assert await _record(sessionmaker, task_id, [_gu(1, 0.1, run_id="r2")]) == pytest.approx(0.4)  # other run
    direct = AgentUsage(role="context_validator", model=SONNET, input_tokens=1, output_tokens=1, cost_usd=0.05)
    assert await _record(sessionmaker, task_id, [direct, direct]) == pytest.approx(0.5)  # not gateway records
    async with sessionmaker() as s:
        payloads = (await s.execute(select(TaskEvent.payload).where(TaskEvent.kind == "agent.usage"))).scalars()
        first = next(p for p in payloads if p.get("seq") == 1 and p.get("run_id") == "r1")
    assert first["basis"] == "metered" and first["worker_id"] == "w"


async def test_an_unsettled_stand_in_is_replaced_by_the_real_record(sessionmaker: Sessionmaker) -> None:
    """Collected while seq 3 was in flight (``unsettled``, billed at its reservation), then again
    once it settled: the real record replaces the stand-in."""
    task_id = await _seed(sessionmaker, [])
    assert await _record(sessionmaker, task_id, [_gu(3, 0.5, UNSETTLED)]) == pytest.approx(0.5)
    assert await _record(sessionmaker, task_id, [_gu(3, 0.05)]) == pytest.approx(0.05)
    assert await _record(sessionmaker, task_id, [_gu(3, 0.5, UNSETTLED), _gu(3, 0.05)]) == pytest.approx(0.05)
    async with sessionmaker() as s:
        rows = (await s.execute(select(TaskEvent.payload).where(TaskEvent.kind == "agent.usage"))).scalars().all()
    assert [(p["basis"], p.get(REPLACED, False)) for p in rows] == [(UNSETTLED, True), ("metered", False)]


async def test_spend_unknown_covers_only_the_rest_and_real_records_replace_it(sessionmaker: Sessionmaker) -> None:
    task_id = await _seed(sessionmaker, [])
    assert await _record(sessionmaker, task_id, [_gu(1, 0.1)]) == pytest.approx(0.1)
    unknown = _gu(0, 1.0, SPEND_UNKNOWN)  # the run's whole $1 LLM budget
    assert await _record(sessionmaker, task_id, [unknown]) == pytest.approx(1.0)  # not 1.1
    assert await _record(sessionmaker, task_id, [unknown]) == pytest.approx(1.0)  # once per run
    # The stopped gateway's file becomes readable (a later llm_usage, or the sweep).
    assert await _record(sessionmaker, task_id, [_gu(1, 0.1), _gu(2, 0.2)]) == pytest.approx(0.3)


async def test_gateway_usage_recorder_writes_events_once(sessionmaker: Sessionmaker) -> None:
    task_id = await _seed(sessionmaker, [])
    sink = gateway_usage_recorder(sessionmaker, PRICES, "w1")
    records = parse_usage_lines(
        b'{"odin_gateway":"usage","run_id":"x","seq":1,"basis":"metered","model":"claude-sonnet-5-5","cost_usd":0.2}\n',
        "v3",
    )
    await sink(task_id, "v3", records)
    await sink(task_id, "v3", records)
    await sink(999_999, "v3", records)  # a task that no longer exists: dropped, not an error
    async with sessionmaker() as s:
        assert await task_spend(s, task_id, PRICES) == pytest.approx(0.2)
        (payload,) = (await s.execute(select(TaskEvent.payload).where(TaskEvent.kind == "agent.usage"))).scalars()
    assert payload["run_id"] == "v3" and payload["source"] == "gateway_drain" and payload["role"] == "developer"


# -- M3: a gateway is never removed before its usage is recorded ------------------------------------

OLD = 1_700_000_000 - 90_000
LABELS = {
    "odin.managed": "true",
    "odin.gateway": "true",
    "odin.task": "42",
    "odin.run": "v3",
    "odin.budget": "0.50000000",
    "odin.created": str(OLD),
}


def _tar(lines: list[dict[str, Any]]) -> bytes:
    data = "".join(json.dumps(line) + "\n" for line in lines).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        ti = tarfile.TarInfo("usage.jsonl")
        ti.size = len(data)
        tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


USAGE_LINE = {"odin_gateway": "usage", "run_id": "v3", "seq": 1, "basis": "metered", "model": SONNET, "cost_usd": 0.3}


def _sweep_runner(*, cp_fails: bool = False) -> FakeRunner:
    listing = f"{GW_NAME}\t{OLD}\ttrue\nodin-task-42-v3\t{OLD}\t\n".encode()

    def handler(c: Any) -> Any:
        argv = c.argv
        if argv[1] == "ps":
            return ok(listing)
        if argv[1] == "inspect" and argv[-1] == GW_NAME:
            return ok(json.dumps(LABELS).encode())
        if argv[1] == "cp" and argv[2].startswith(f"{GW_NAME}:"):
            return ok(code=1, stderr=b"Error response from daemon: i/o timeout") if cp_fails else ok(_tar([USAGE_LINE]))
        return None

    return FakeRunner(handler=handler)


async def test_sweep_records_a_gateways_usage_before_removing_it(tmp_path: Path) -> None:
    runner = _sweep_runner()
    seen: list[tuple[int, str, list[GatewayUsage], list[list[str]]]] = []

    async def sink(task_id: int, run_id: str, records: Sequence[GatewayUsage]) -> None:
        seen.append((task_id, run_id, list(records), [c.argv[1:3] for c in runner.docker()]))

    sb = sandbox(runner, tmp_path)
    sb.gateway_usage_sink = sink
    assert await sb.sweep() == 2
    ((task_id, run_id, records, calls_before),) = seen
    assert (task_id, run_id) == (42, "v3") and [(r.seq, r.cost_usd, r.run_id) for r in records] == [(1, 0.3, "v3")]
    # stopped and read before the sink; removed only after it
    assert ["stop", "--time"] in calls_before and ["cp", f"{GW_NAME}:/run/odin-gateway/usage.jsonl"] in calls_before
    assert not any(c[0] == "rm" for c in calls_before)
    assert any(c.argv[1] == "rm" and c.argv[-1] == GW_NAME for c in runner.docker())


async def test_sweep_keeps_a_gateway_whose_usage_could_not_be_recorded(tmp_path: Path) -> None:
    runner = _sweep_runner()

    async def failing(task_id: int, run_id: str, records: Sequence[GatewayUsage]) -> None:
        raise RuntimeError("database down")

    sb = sandbox(runner, tmp_path)
    sb.gateway_usage_sink = failing
    assert await sb.sweep() == 1  # only the sandbox container
    assert not any(c.argv[1] == "rm" and c.argv[-1] == GW_NAME for c in runner.docker())
    assert any(c.argv[1:3] == ["stop", "--time"] and c.argv[-1] == GW_NAME for c in runner.docker())


async def test_sweep_charges_the_budget_label_when_the_records_are_unreadable(tmp_path: Path) -> None:
    runner = _sweep_runner(cp_fails=True)
    seen: list[GatewayUsage] = []

    async def sink(task_id: int, run_id: str, records: Sequence[GatewayUsage]) -> None:
        seen.extend(records)

    sb = sandbox(runner, tmp_path)
    sb.gateway_usage_sink = sink
    await sb.sweep()
    (rec,) = seen
    assert rec.basis == SPEND_UNKNOWN and rec.cost_usd == 0.5 and rec.run_id == "v3"


async def test_create_drains_a_leftover_gateway_before_replacing_it(origin: Path, tmp_path: Path) -> None:
    from tests.test_gateway import _gateway_runner

    runner = _gateway_runner()
    inner = runner.handler
    assert inner is not None
    leftover = {"on": True}

    def handler(call: Any) -> Any:
        argv = call.argv
        if leftover["on"] and argv[0] == "docker":
            if argv[1] == "inspect" and argv[-1] == GW_NAME:
                return ok(json.dumps(LABELS).encode())
            if argv[1] == "cp" and argv[2].startswith(f"{GW_NAME}:"):
                return ok(_tar([USAGE_LINE]))
            if argv[1] == "rm" and argv[-1] == GW_NAME:
                leftover["on"] = False
                return ok()
        return inner(call)

    runner.handler = handler
    seen: list[tuple[int, str, float]] = []

    async def sink(task_id: int, run_id: str, records: Sequence[GatewayUsage]) -> None:
        seen.extend((task_id, run_id, r.cost_usd) for r in records)

    sb = _sb(runner, tmp_path)
    sb.gateway_usage_sink = sink
    ws = await sb.create(spec(origin, llm_budget_usd=1.0))
    assert seen == [(42, "v3", 0.3)] and ws.llm_gateway == GW_NAME


async def test_worker_sweep_installs_the_usage_recorder(tmp_path: Path, sessionmaker: Sessionmaker) -> None:
    settings = Settings(_env_file=None, sandbox_sweep_on_start=True)  # type: ignore[call-arg]
    sb = sandbox(FakeRunner(handler=lambda c: ok() if c.argv[1] in ("ps", "network") else None), tmp_path)
    assert sb.gateway_usage_sink is None
    await cli.sweep_sandboxes(settings, "w", sb, sessionmaker=sessionmaker)
    assert sb.gateway_usage_sink is not None
