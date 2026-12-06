"""Per-run LLM gateway (ADR-0016): holds the Anthropic key so the sandbox never does (G6).

One instance runs in its own container per task run, attached only to the run's internal Docker
network. The sandbox (Claude Code, chunk 6b) sends it Messages API requests with a dummy key; the
gateway checks them, replaces authentication with the real key (``x-api-key``) and forwards them
to the configured upstream (``ODIN_ANTHROPIC_BASE_URL``, https) through the run's egress proxy
(an HTTP ``CONNECT`` tunnel, TLS end to end). It meters every response's ``usage``, prices it, and
admits a request only if its worst-case cost fits the run's remaining budget.

**Standard library only**, and importable both as ``odin.gateway.server`` (tests, Odin) and as a
plain script next to ``odin_pricing.py`` inside the gateway container (no ``odin`` package there).

What is allowed (everything else is refused or answered locally, never forwarded):

- ``POST /v1/messages`` (query: none or ``beta=true``): metered and admitted against the budget
  (worst case: input + ``max_tokens`` output; ``max_tokens`` is lowered to fit, never below
  ``min_output_tokens``; 402 if it can't fit), at most ``max_concurrent`` at once; ``model`` must be
  allowed; ``max_tokens`` above the cap is lowered; ``mcp_servers``/``container``, tools whose
  ``type`` starts with a refused prefix and price-changing fields (``speed``, ``inference_geo``,
  ``service_tier``) are refused. When the size of a request can't be measured (the API's
  ``count_tokens`` failed) or no slot frees up in time, the answer is a **retryable** 503.
- ``HEAD``/``GET /api/hello``: answered locally (Claude Code's startup probe).

The client's ``count_tokens`` and ``/v1/models`` are not served (404): both are optional for
Claude Code (it falls back to a character estimate and its built-in model list). The gateway asks
``count_tokens`` itself, internally, when the byte bound of a request does not fit the budget.

Request heads are parsed strictly (CRLF only; no bare CR/LF, NUL or other control characters, no
obs-fold, no differing duplicate ``Content-Length``, one ``Transfer-Encoding``, hex chunk sizes:
400). Request headers are an allowlist (``accept``, ``anthropic-version``,
``user-agent``, ``x-claude-code-*``, ``x-stainless-*`` and the allowlisted ``anthropic-beta``
values), forwarded only if printable ASCII and re-checked right before they are written upstream;
every credential header the client sends (``x-api-key``, ``authorization``, cookies, …) is dropped
and only the gateway's ``x-api-key`` reaches the upstream. The JSON body is parsed strictly
(duplicate keys, ``NaN``, too deep or too many values: 400) and the **re-serialised** checked
object is what is forwarded.

Output: one JSON line per event on stdout (``docker logs``). Accounting records (``started``,
``usage``, ``unbilled``; each with ``run_id`` and ``seq``) are appended to ``usage_file`` too (Odin
copies it out); once that file nears ``usage_file_limit`` no further request is admitted. Never
the key, never prompt or response content.
"""

import asyncio
import contextlib
import json
import math
import os
import re
import ssl
import sys
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

try:
    from odin.domain.pricing import ModelPrice, TokenUsage, cost_usd, price_for, usage_from_api
except ImportError:  # inside the gateway container: copied next to this file
    from odin_pricing import (  # type: ignore[import-not-found,no-redef]
        ModelPrice,
        TokenUsage,
        cost_usd,
        price_for,
        usage_from_api,
    )

LOG_KEY = "odin_gateway"
MAX_HEADER_BYTES = 64 * 1024
MAX_HEADERS = 100
# A non-streamed response is buffered (usage is at its end). 128k output tokens are well under it.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_SSE_EVENT_BYTES = 4 * 1024 * 1024
CLIENT_READ_TIMEOUT = 120.0
# Request JSON: nesting depth, and values per body byte (memory of the parsed object; see
# ``parse_json``). Claude Code's requests are a few levels deep.
MAX_JSON_DEPTH = 64
JSON_BYTES_PER_VALUE = 8
# Worst-case input estimate without asking the API (ADR-0016): a byte-level tokenizer never makes
# more than one token per byte of text, and the JSON around the text only adds bytes, so the body's
# size bounds its text tokens. Images and PDF documents are not tokenized from their bytes; each
# ``"image"`` / ``"document"`` occurrence adds a generous allowance instead.
TOKENS_PER_IMAGE = 10_000
TOKENS_PER_DOCUMENT = 3_000_000
# ``count_tokens`` (free) is asked only when the byte bound does not fit the remaining budget; its
# answer is an estimate, so a margin is added.
COUNT_TOKENS_MARGIN = 1.05
COUNT_TOKENS_TIMEOUT = 60.0
COUNT_TOKENS_FIELDS = ("model", "messages", "system", "tools", "tool_choice", "thinking")
# Body fields that change the price per token (Claude API): only these values are accepted.
PRICE_NEUTRAL_VALUES: Mapping[str, tuple[str, ...]] = {
    "speed": ("standard",),
    "inference_geo": ("global",),
    "service_tier": ("auto", "standard_only"),
}
# Kinds of accounting records written to ``usage_file``. ``budget_stop``: the first budget refusal
# (402), recorded durably so Odin sees it however much the sandbox floods the log (QA-6b F3).
ACCOUNTING_KINDS = frozenset({"started", "usage", "unbilled", "budget_stop"})
# 402 reasons that mean "this run's budget is spent" (Odin's ``agents.claude_code`` reads them).
BUDGET_REASONS = frozenset({"budget_exhausted", "budget_insufficient", "ledger_full"})
# ``refused`` log lines per gateway run; later refusals are counted, not logged (a sandbox
# can't flood the log). The budget stop is in the usage file whatever happens to the log.
MAX_LOGGED_REFUSALS = 1000
# ``basis`` of a usage record: how its cost was established.
BASIS_METERED = "metered"  # the API's usage
BASIS_CONSERVATIVE = "conservative"  # sent, usage never arrived: input + max_tokens of output
BASIS_STREAM_ERROR = "stream_error"  # the stream ended in an SSE ``error`` event: billed conservatively
# The gateway stops admitting once the usage file is within this of ``usage_file_limit`` (room
# for the ``usage``/``unbilled`` lines of every request still in flight).
LEDGER_HEADROOM_BYTES = 256 * 1024
_CHUNK_SIZE = re.compile(rb"^[0-9A-Fa-f]{1,16}$")

_FORWARD_HEADERS = frozenset({"accept", "anthropic-version", "user-agent"})
_FORWARD_PREFIXES = ("x-claude-code-", "x-stainless-")
_RESPONSE_HEADERS = frozenset({"content-type", "request-id", "retry-after", "retry-after-ms", "x-should-retry"})
_RESPONSE_PREFIXES = ("anthropic-ratelimit-",)
_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
# A header value Odin writes upstream: printable ASCII, space and tab only.
_FIELD_VALUE = re.compile(r"^[\x20-\x7e\t]*$")
_CTL_BYTES = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_CTL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")
_PATH = re.compile(r"^/[A-Za-z0-9/_.=?&-]*$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_BETA = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
_STOP = re.compile(r"^[a-z_]{1,40}$")


# -- configuration ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Upstream:
    scheme: str
    host: str
    port: int
    base_path: str  # "" or "/prefix" (no trailing slash)

    @classmethod
    def parse(cls, url: str, *, allow_insecure: bool = False) -> "Upstream":
        parts = urlsplit(url)
        if parts.scheme not in ("https", "http") or (parts.scheme == "http" and not allow_insecure):
            raise ValueError("the upstream must be an https URL")
        if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("the upstream must be scheme://host[:port][/path] without credentials")
        path = parts.path.rstrip("/")
        if path and not _PATH.fullmatch(path):
            raise ValueError("the upstream path has invalid characters")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        return cls(parts.scheme, parts.hostname, port, path)


@dataclass(frozen=True)
class GatewayConfig:
    upstream: Upstream
    # "host:port" of the HTTP proxy the upstream is reached through (CONNECT); None = direct.
    proxy: tuple[str, int] | None
    budget_usd: float
    prices: Mapping[str, ModelPrice]
    allowed_models: tuple[str, ...]
    allowed_betas: tuple[str, ...]
    refused_tool_types: tuple[str, ...]
    max_concurrent: int = 1
    # Requests (any endpoint) handled at once, body reading included; bounds the gateway's memory.
    max_open_requests: int = 4
    max_request_bytes: int = 8 * 1024 * 1024
    max_output_tokens: int = 32000
    # ``max_tokens`` is never lowered below this to fit the budget (402 instead).
    min_output_tokens: int = 2048
    # ``retry-after`` (seconds) of the retryable 503 (count_tokens failed, admission timed out).
    retry_after_seconds: int = 10
    # How long an admission waits for in-flight requests to settle before a retryable 503.
    admission_timeout: float = 300.0
    upstream_timeout: float = 900.0
    # After a client hangs up mid-stream, how long the upstream is still read to learn the usage.
    drain_timeout: float = 300.0
    listen_host: str = "0.0.0.0"
    port: int = 8080
    usage_file: str | None = None
    # Bytes Odin will copy out of ``usage_file``; admission stops before the file reaches it.
    usage_file_limit: int = 64 * 1024 * 1024
    key_file: str | None = None
    run_id: str = ""

    def __post_init__(self) -> None:
        if not self.allowed_models:
            raise ValueError("no allowed models")
        for model in self.allowed_models:
            price_for(model, self.prices)  # UnknownModelPrice: refuse to start without a price
        if not 0 <= self.budget_usd < math.inf or self.max_concurrent < 1 or self.max_open_requests < 1:
            raise ValueError("invalid budget or concurrency")
        if not 1 <= self.min_output_tokens <= self.max_output_tokens:
            raise ValueError("min_output_tokens must be between 1 and max_output_tokens")
        if not 1 <= self.retry_after_seconds <= 60:
            raise ValueError("retry_after_seconds must be 1..60 (Claude Code stops retrying above 60)")
        if self.usage_file_limit <= 2 * LEDGER_HEADROOM_BYTES or (self.run_id and not _SAFE_ID.fullmatch(self.run_id)):
            raise ValueError("invalid usage_file_limit or run_id")

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> "GatewayConfig":
        proxy = data.get("proxy")
        proxy_pair = None
        if proxy:
            host, _, port = str(proxy).rpartition(":")
            proxy_pair = (host, int(port))
        return cls(
            upstream=Upstream.parse(str(data["upstream"]), allow_insecure=bool(data.get("allow_insecure_upstream"))),
            proxy=proxy_pair,
            budget_usd=float(data["budget_usd"]),
            prices={m: ModelPrice.from_mapping(p) for m, p in dict(data["prices"]).items()},
            allowed_models=tuple(data["allowed_models"]),
            allowed_betas=tuple(data.get("allowed_betas", ())),
            refused_tool_types=tuple(data.get("refused_tool_types", ())),
            max_concurrent=int(data.get("max_concurrent", 1)),
            max_open_requests=int(data.get("max_open_requests", 4)),
            max_request_bytes=int(data.get("max_request_bytes", 8 * 1024 * 1024)),
            max_output_tokens=int(data.get("max_output_tokens", 32000)),
            min_output_tokens=int(data.get("min_output_tokens", 2048)),
            retry_after_seconds=int(data.get("retry_after_seconds", 10)),
            admission_timeout=float(data.get("admission_timeout", 300)),
            upstream_timeout=float(data.get("upstream_timeout", 900)),
            drain_timeout=float(data.get("drain_timeout", 300)),
            listen_host=str(data.get("listen_host", "0.0.0.0")),
            port=int(data.get("port", 8080)),
            usage_file=data.get("usage_file"),
            usage_file_limit=int(data.get("usage_file_limit", 64 * 1024 * 1024)),
            key_file=data.get("key_file"),
            run_id=str(data.get("run_id", "")),
        )


def beta_allowed(value: str, allowlist: Sequence[str]) -> bool:
    return any(value.startswith(a[:-1]) if a.endswith("*") else value == a for a in allowlist)


# -- request policy (pure) ----------------------------------------------------------------------


@dataclass(frozen=True)
class Refusal:
    status: int
    error_type: str
    message: str
    reason: str  # a fixed code for the log
    # Seconds: a transient refusal the client should retry (``retry-after``, ``x-should-retry:
    # true``). None: final (``x-should-retry: false``).
    retry_after: int | None = None


@dataclass(frozen=True)
class LocalAnswer:
    status: int
    body: bytes
    content_type: str = "application/json"


@dataclass(frozen=True)
class Forward:
    path: str
    headers: list[tuple[str, str]]
    body: bytes  # the re-serialised, checked JSON (never the client's bytes)
    model: str
    metered: bool
    stream: bool
    stripped_betas: tuple[str, ...] = ()
    max_tokens: int = 0  # metered requests: as forwarded
    # Metered requests: an upper bound on the input tokens, from the body alone (see TOKENS_PER_*).
    input_token_bound: int = 0
    # Metered requests: the dearest cache write the body may ask for ("1h", "5m") or None.
    cache_write: str | None = None


def _error_body(error_type: str, message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": error_type, "message": message}}).encode()


def _refuse(status: int, error_type: str, message: str, reason: str) -> Refusal:
    return Refusal(status, error_type, message, reason)


def check_header_fields(headers: Sequence[tuple[str, str]]) -> None:
    """Raise ``ValueError`` unless every name is an HTTP token and every value printable ASCII
    (space and tab allowed). Applied to everything Odin writes upstream, right before writing."""
    for name, value in headers:
        if not _TOKEN.fullmatch(name) or not _FIELD_VALUE.fullmatch(value):
            raise ValueError("invalid header field")


def forward_headers(
    headers: Sequence[tuple[str, str]], cfg: GatewayConfig
) -> tuple[list[tuple[str, str]], tuple[str, ...]]:
    """The client headers that may reach the upstream (rebuilt: lower-case allowlisted names), and
    the stripped ``anthropic-beta`` values. Credentials and everything not allowlisted are dropped
    (the gateway adds its own key and ``content-type``)."""
    out: list[tuple[str, str]] = []
    betas: list[str] = []
    stripped: list[str] = []
    for name, value in headers:
        lname = name.lower()
        if lname == "anthropic-beta":
            for beta in (b.strip() for b in value.split(",")):
                if not beta:
                    continue
                (betas if _BETA.fullmatch(beta) and beta_allowed(beta, cfg.allowed_betas) else stripped).append(beta)
        elif lname in _FORWARD_HEADERS or lname.startswith(_FORWARD_PREFIXES):
            out.append((lname, value))
    if betas:
        out.append(("anthropic-beta", ",".join(dict.fromkeys(betas))))
    return out, tuple(stripped)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_json(raw: bytes | bytearray, max_bytes: int) -> Any:
    """Strict JSON: no duplicate keys (a first-wins parser upstream would see something else), no
    ``NaN``/``Infinity``, at most ``MAX_JSON_DEPTH`` levels and ``max_bytes // JSON_BYTES_PER_VALUE``
    values (every value but the first follows ``,``, ``:`` or ``[``, so counting those bytes, and
    ``{``, bounds the number of Python objects the parse creates, and so its memory). Raises
    ``ValueError``."""
    values = raw.count(b",") + raw.count(b":") + raw.count(b"[") + raw.count(b"{")
    if values > max(1, max_bytes // JSON_BYTES_PER_VALUE):
        raise ValueError("too many JSON values")
    try:
        data = json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        obj, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise ValueError("JSON nested too deeply")
        children = obj.values() if isinstance(obj, dict) else obj
        stack.extend((c, depth + 1) for c in children if isinstance(c, dict | list))
    return data


def dump_json(data: Any) -> bytes:
    """Compact UTF-8 JSON (``\\u`` escapes only where UTF-8 can't carry the text: lone surrogates)."""
    try:
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(data, separators=(",", ":"), allow_nan=False).encode("ascii")


def input_token_bound(body: bytes) -> int:
    """An upper bound on the input tokens of a request body, from its bytes (see TOKENS_PER_*)."""
    return len(body) + TOKENS_PER_IMAGE * body.count(b'"image"') + TOKENS_PER_DOCUMENT * body.count(b'"document"')


def cache_write_kind(body: bytes) -> str | None:
    """The dearest cache write a request may cause: ``"1h"`` if it mentions a 1-hour TTL, ``"5m"``
    if it has any ``cache_control``, else None. Textual, so text mentioning them over-estimates."""
    if b'"cache_control"' not in body:
        return None
    return "1h" if b'"1h"' in body else "5m"


def decide(
    method: str, target: str, headers: Sequence[tuple[str, str]], body: bytes | bytearray, cfg: GatewayConfig
) -> Refusal | LocalAnswer | Forward:
    """What to do with one request. Pure: no I/O, no budget (checked by the caller)."""
    for name, value in headers:
        if not _TOKEN.fullmatch(name) or _CTL.search(value):
            return _refuse(400, "invalid_request_error", "Invalid header field.", "header")
    path, _, query = target.partition("?")
    if path in ("/api/hello",) and method in ("GET", "HEAD"):
        return LocalAnswer(200, b"", "text/plain")
    # Only the Messages endpoint. The client's count_tokens and /v1/models are optional for Claude
    # Code (character estimate, built-in model list), so they are not served (ADR-0016).
    if path != "/v1/messages":
        return _refuse(404, "not_found_error", "Not available through the Odin gateway.", "endpoint")
    if method != "POST":
        return _refuse(405, "invalid_request_error", "Method not allowed.", "method")
    if query not in ("", "beta=true"):
        return _refuse(400, "invalid_request_error", "Query parameters are not allowed.", "query")
    fwd_headers, stripped = forward_headers(headers, cfg)
    try:
        check_header_fields(fwd_headers)
    except ValueError:
        return _refuse(400, "invalid_request_error", "Header values must be printable ASCII.", "header")
    try:
        data = parse_json(body, cfg.max_request_bytes)
    except ValueError:
        return _refuse(400, "invalid_request_error", "The request body must be strict JSON.", "json")
    if not isinstance(data, dict):
        return _refuse(400, "invalid_request_error", "The request body must be a JSON object.", "json")
    model = data.get("model")
    if not isinstance(model, str) or model not in cfg.allowed_models:
        allowed = ", ".join(cfg.allowed_models)
        return _refuse(400, "invalid_request_error", f"Model not allowed by Odin; use one of: {allowed}.", "model")
    for forbidden in ("mcp_servers", "container"):
        if forbidden in data:
            return _refuse(400, "invalid_request_error", f"`{forbidden}` is not allowed by Odin.", forbidden)
    for key, allowed_values in PRICE_NEUTRAL_VALUES.items():
        field_value = data.get(key)
        if field_value is not None and field_value not in allowed_values:
            return _refuse(400, "invalid_request_error", f"`{key}` changes the price and is not allowed by Odin.", key)
    tools = data.get("tools") or []
    if not isinstance(tools, list):
        return _refuse(400, "invalid_request_error", "`tools` must be a list.", "tools")
    for tool in tools:
        kind = tool.get("type") if isinstance(tool, dict) else None
        if isinstance(kind, str) and kind.startswith(cfg.refused_tool_types):
            return _refuse(400, "invalid_request_error", "Server tools are not allowed by Odin.", "server_tool")
    requested = data.get("max_tokens")
    if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
        return _refuse(400, "invalid_request_error", "`max_tokens` must be a positive integer.", "max_tokens")
    out = dump_json(data)
    fwd = Forward(
        path=cfg.upstream.base_path + target,
        headers=fwd_headers,
        body=out,
        model=model,
        metered=True,
        stream=data.get("stream") is True,
        stripped_betas=stripped,
        max_tokens=requested,
        input_token_bound=input_token_bound(out),
        cache_write=cache_write_kind(out),
    )
    del data
    if requested > cfg.max_output_tokens:
        # Same path as lowering to fit the budget: a manual thinking budget goes below it too.
        capped = lower_max_tokens(fwd, cfg.max_output_tokens)
        if capped is None:
            message = "`thinking.budget_tokens` does not fit Odin's `max_tokens` cap."
            return _refuse(400, "invalid_request_error", message, "thinking")
        return capped
    return fwd


def worst_input_price(price: ModelPrice, cache_write: str | None) -> float:
    """Dollars per input token in the worst case: every input token written to the cache at the
    dearest TTL the request asks for (or plain input)."""
    rates = [price.input]
    if cache_write is not None:
        rates.append(price.cache_write_5m)
    if cache_write == "1h":
        rates.append(price.cache_write_1h)
    return max(rates) / 1_000_000


def lower_max_tokens(fwd: Forward, max_tokens: int) -> Forward | None:
    """``fwd`` with ``max_tokens`` lowered (and a manual thinking budget below it), or None if no
    valid request fits (a thinking budget can't go under 1024 tokens)."""
    if max_tokens < 1:
        return None
    data = json.loads(fwd.body)  # our own serialisation: plain parse is fine
    thinking = data.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "enabled":
        budget = thinking.get("budget_tokens")
        if isinstance(budget, int) and budget >= max_tokens:
            if max_tokens - 1 < 1024:
                return None
            thinking["budget_tokens"] = max_tokens - 1
    data["max_tokens"] = max_tokens
    return replace(fwd, body=dump_json(data), max_tokens=max_tokens)


# -- metering (pure) ----------------------------------------------------------------------------


class SSEParser:
    """Incremental ``text/event-stream`` parser: ``feed`` bytes, get ``(event, data)`` pairs."""

    def __init__(self) -> None:
        self._buf = b""
        self.overflow = False

    def feed(self, chunk: bytes) -> list[tuple[str, str]]:
        self._buf += chunk.replace(b"\r\n", b"\n")
        out: list[tuple[str, str]] = []
        while b"\n\n" in self._buf:
            raw, self._buf = self._buf.split(b"\n\n", 1)
            event, data = "message", []
            for line in raw.decode("utf-8", "replace").split("\n"):
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].removeprefix(" "))
            if data:
                out.append((event, "\n".join(data)))
        if len(self._buf) > MAX_SSE_EVENT_BYTES:
            self._buf, self.overflow = b"", True
        return out


@dataclass
class StreamMeter:
    """Usage of one streamed response: ``message_start`` gives the input side, every
    ``message_delta`` carries cumulative counts (output tokens, possibly updated input fields).
    ``metered`` only with all three: a parsed ``message_start`` usage, a parsed ``message_delta``
    usage (the output count) and ``message_stop``; anything less is billed conservatively. An SSE
    ``error`` event (the API failed mid-stream) sets ``errored``."""

    usage: dict[str, Any] = field(default_factory=dict)
    stop_reason: str | None = None
    started: bool = False
    delta_seen: bool = False
    finished: bool = False
    errored: bool = False
    parser: SSEParser = field(default_factory=SSEParser)

    @property
    def metered(self) -> bool:
        return self.started and self.delta_seen and self.finished and not self.errored

    def feed(self, chunk: bytes) -> None:
        for event, data in self.parser.feed(chunk):
            if event == "error":
                self.errored = True
                continue
            if event not in ("message_start", "message_delta", "message_stop"):
                continue
            if event == "message_stop":
                self.finished = True
                continue
            try:
                payload = json.loads(data)
            except (ValueError, RecursionError):
                continue
            if not isinstance(payload, dict):
                continue
            if event == "message_start":
                message = payload.get("message")
                if isinstance(message, dict) and isinstance(message.get("usage"), dict):
                    self.usage = dict(message["usage"])
                    self.started = True
            else:
                delta_usage = payload.get("usage")
                if isinstance(delta_usage, dict):
                    self.usage.update({k: v for k, v in delta_usage.items() if v is not None})
                    self.delta_seen = self.delta_seen or "output_tokens" in delta_usage
                delta = payload.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
                    self.stop_reason = delta["stop_reason"]

    def tokens(self) -> TokenUsage:
        return usage_from_api(self.usage)


def usage_record(
    *,
    run_id: str,
    seq: int,
    model: str,
    tokens: TokenUsage,
    cost: float,
    total: float,
    budget: float,
    status: int,
    stream: bool,
    complete: bool,
    stop_reason: object,
    request_id: object,
    estimated: bool = False,
    basis: str = BASIS_METERED,
) -> dict[str, Any]:
    """The usage line Odin collects. Numbers and fixed-format identifiers only. ``estimated``: the
    cost is a conservative estimate (stream cut before its usage arrived, malformed usage);
    ``basis`` says how it was established (``BASIS_*``)."""
    return {
        LOG_KEY: "usage",
        "run_id": run_id,
        "seq": seq,
        "basis": basis,
        "model": model,
        "input_tokens": tokens.input_tokens,
        "output_tokens": tokens.output_tokens,
        "cache_creation_input_tokens": tokens.cache_creation_input_tokens,
        "cache_creation_1h_input_tokens": tokens.cache_creation_1h_input_tokens,
        "cache_read_input_tokens": tokens.cache_read_input_tokens,
        "cost_usd": round(cost, 8),
        "total_usd": round(total, 8),
        "budget_usd": budget,
        "status": status,
        "stream": stream,
        "complete": complete,
        "estimated": estimated,
        "stop_reason": stop_reason if isinstance(stop_reason, str) and _STOP.fullmatch(stop_reason) else None,
        "request_id": request_id if isinstance(request_id, str) and _SAFE_ID.fullmatch(request_id) else None,
    }


# -- HTTP plumbing ------------------------------------------------------------------------------


class HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


async def _read_head(reader: asyncio.StreamReader) -> tuple[str, list[tuple[str, str]]]:
    """The first line and the headers of an HTTP/1.x message, parsed strictly: lines end in CRLF
    only; a bare CR or LF, any other control character (HTAB aside) or an obs-fold continuation
    line is an error (they are how a request is smuggled past a lenient parser)."""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError as exc:
        raise HttpError(431, "headers too large") from exc
    except asyncio.IncompleteReadError as exc:
        raise HttpError(400, "incomplete request") from exc
    if len(head) > MAX_HEADER_BYTES:
        raise HttpError(431, "headers too large")
    raw_lines = head[:-4].split(b"\r\n")
    for i, raw in enumerate(raw_lines):
        if _CTL_BYTES.search(raw):  # bare CR/LF and other control characters
            raise HttpError(400, "control character in header")
        if i and raw[:1] in (b" ", b"\t"):
            raise HttpError(400, "obsolete line folding")
    lines = [raw.decode("latin-1") for raw in raw_lines]
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if not sep or not _TOKEN.fullmatch(name):
            raise HttpError(400, "bad header")
        headers.append((name, value.strip(" \t")))
    if len(headers) > MAX_HEADERS:
        raise HttpError(431, "too many headers")
    return lines[0], headers


def _header(headers: Sequence[tuple[str, str]], name: str) -> str | None:
    values = [v for k, v in headers if k.lower() == name]
    return values[-1] if values else None


def _framing(headers: Sequence[tuple[str, str]]) -> tuple[str | None, int | None]:
    """``(transfer-encoding, content-length)`` of a message, refusing the ambiguous forms a
    request is smuggled with: several ``Transfer-Encoding`` headers, or ``Content-Length`` values
    that differ or are not plain digits (identical duplicates are allowed, RFC 9110 8.6)."""
    tes = [v for k, v in headers if k.lower() == "transfer-encoding"]
    if len(tes) > 1:
        raise HttpError(400, "several transfer-encoding headers")
    cls = {v.strip() for k, v in headers if k.lower() == "content-length"}
    if len(cls) > 1:
        raise HttpError(400, "differing content-length headers")
    cl = cls.pop() if cls else None
    if cl is not None and not (cl.isascii() and cl.isdigit()):
        raise HttpError(400, "bad content-length")
    return (tes[0] if tes else None), (int(cl) if cl is not None else None)


async def _iter_body(
    reader: asyncio.StreamReader, headers: Sequence[tuple[str, str]], limit: int | None
) -> AsyncIterator[bytes]:
    """The message body, de-framed (chunked, content-length, or until EOF for responses)."""
    te_value, cl = _framing(headers)
    te = (te_value or "").lower()
    seen = 0

    def count(n: int) -> None:
        nonlocal seen
        seen += n
        if limit is not None and seen > limit:
            raise HttpError(413, "body too large")

    if "chunked" in te:
        while True:
            size_line = await reader.readuntil(b"\r\n")
            size_field = size_line[:-2].split(b";")[0].rstrip(b" \t")
            if not _CHUNK_SIZE.fullmatch(size_field):  # no sign, "0x", "_" or spaces: hex digits only
                raise HttpError(400, "bad chunk size")
            size = int(size_field, 16)
            if size == 0:
                while (await reader.readuntil(b"\r\n")) != b"\r\n":  # trailers
                    pass
                return
            count(size)
            data = await reader.readexactly(size)
            await reader.readexactly(2)
            yield data
    elif cl is not None:
        remaining = cl
        count(remaining)  # refused before anything is read
        while remaining:
            data = await reader.read(min(remaining, 65536))
            if not data:
                raise HttpError(400, "truncated body")
            remaining -= len(data)
            yield data
    elif limit is None:  # a response without framing: until the connection closes
        while data := await reader.read(65536):
            yield data


async def _read_request(reader: asyncio.StreamReader, limit: int) -> tuple[str, str, list[tuple[str, str]], bytearray]:
    request_line, headers = await _read_head(reader)
    parts = request_line.split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1.") or not parts[1].startswith("/"):
        raise HttpError(400, "bad request line")
    method, target = parts[0], parts[1]
    te, cl = _framing(headers)
    if te is not None and cl is not None:
        raise HttpError(400, "ambiguous framing")
    if te is not None and te.lower() != "chunked":
        raise HttpError(501, "unsupported transfer-encoding")
    if method in ("POST", "PUT", "PATCH") and te is None and cl is None:
        raise HttpError(411, "length required")
    body = bytearray()  # one growing buffer: no second copy from joining chunks
    if te or cl:
        async for chunk in _iter_body(reader, headers, limit):
            body += chunk
    return method, target, headers, body


_REASONS = {
    200: "OK",
    400: "Bad Request",
    402: "Payment Required",
    404: "Not Found",
    405: "Method Not Allowed",
    411: "Length Required",
    413: "Payload Too Large",
    431: "Request Header Fields Too Large",
    500: "Internal Server Error",
    501: "Not Implemented",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


def _status_line(status: int) -> bytes:
    return f"HTTP/1.1 {status} {_REASONS.get(status, 'Status')}\r\n".encode()


async def _respond(
    writer: asyncio.StreamWriter,
    status: int,
    body: bytes,
    content_type: str,
    extra: Sequence[tuple[str, str]] = (),
    *,
    head: bool = False,
) -> None:
    fields = [("content-type", content_type), ("content-length", str(len(body))), ("connection", "close"), *extra]
    check_header_fields(fields)
    lines = [_status_line(status)] + [f"{name}: {value}\r\n".encode("latin-1") for name, value in fields]
    writer.write(b"".join(lines) + b"\r\n" + (b"" if head else body))
    await writer.drain()


async def _send(writer: asyncio.StreamWriter, data: bytes) -> bool:
    """Write to the client; False once it is gone (never raises for that)."""
    if writer.transport.is_closing():
        return False
    try:
        writer.write(data)
        await writer.drain()
    except (ConnectionError, OSError):
        return False
    return True


# -- the gateway --------------------------------------------------------------------------------


def emit(record: Mapping[str, Any], usage_file: str | None = None) -> int:
    """Print one JSON line; accounting records are appended to ``usage_file`` too (may raise
    ``OSError``: the caller decides what an unwritable ledger means). Returns the bytes appended
    to ``usage_file``."""
    line = json.dumps(record, separators=(",", ":"))
    print(line, flush=True)
    if usage_file and record.get(LOG_KEY) in ACCOUNTING_KINDS:
        data = (line + "\n").encode("utf-8")
        with open(usage_file, "ab") as fh:
            fh.write(data)
        return len(data)
    return 0


@dataclass
class _Admitted:
    fwd: Forward
    seq: int
    reserve_usd: float
    input_tokens: int  # the estimate the reservation used


class Gateway:
    def __init__(self, cfg: GatewayConfig, api_key: str, *, ssl_context: ssl.SSLContext | None = None) -> None:
        if not api_key or not _FIELD_VALUE.fullmatch(api_key):
            raise ValueError("no usable API key")
        self.cfg = cfg
        self._key = api_key
        self._ssl = ssl_context or ssl.create_default_context()
        self._slots = asyncio.Semaphore(cfg.max_concurrent)
        self._open = asyncio.Semaphore(cfg.max_open_requests)
        self._settled = asyncio.Event()
        self.spent_usd = 0.0
        # Metered requests admitted and not yet settled, and the sum of their worst-case costs.
        # The sum is reset to exactly 0 whenever nothing is in flight, so float residue from
        # subtracting reservations can never make an idle gateway wait for a settle (review M1).
        self.in_flight = 0
        self.reserved_usd = 0.0
        self.started = 0  # metered requests admitted (their ``seq``)
        self.seq = 0  # usage records written
        self.ledger_failed = False
        self.ledger_bytes = 0
        self.budget_stopped = False  # the ``budget_stop`` record was written
        self.refusals = 0
        if cfg.usage_file:
            with contextlib.suppress(OSError):
                self.ledger_bytes = os.path.getsize(cfg.usage_file)

    def __repr__(self) -> str:  # never show the key
        return f"Gateway(upstream={self.cfg.upstream.host!r}, budget_usd={self.cfg.budget_usd})"

    async def serve(self) -> asyncio.Server:
        return await asyncio.start_server(self.handle, self.cfg.listen_host, self.cfg.port, limit=MAX_HEADER_BYTES)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            # One slot per open request, taken before the body is read: bounds the memory a
            # sandbox can make the gateway hold.
            async with self._open:
                try:
                    method, target, headers, body = await asyncio.wait_for(
                        _read_request(reader, self.cfg.max_request_bytes), CLIENT_READ_TIMEOUT
                    )
                except (
                    HttpError,
                    ValueError,
                    TimeoutError,
                    asyncio.IncompleteReadError,
                    asyncio.LimitOverrunError,
                ) as exc:
                    # Final (413 included: the same body would be refused again, ADR-0016).
                    status = exc.status if isinstance(exc, HttpError) else 400
                    self._log_refusal(status, "malformed_request")
                    await _respond(
                        writer,
                        status,
                        _error_body("invalid_request_error", "Malformed request."),
                        "application/json",
                        [("x-should-retry", "false")],
                    )
                    return
                decision = decide(method, target, headers, body, self.cfg)
                del body  # only the checked, re-serialised body is kept
                await self._dispatch(method, decision, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the client went away
        except Exception as exc:  # never let one request take the gateway down
            emit({LOG_KEY: "internal_error", "error": type(exc).__name__})
            with contextlib.suppress(Exception):
                await _respond(writer, 500, _error_body("api_error", "Odin gateway error."), "application/json")
        finally:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    async def _dispatch(
        self, method: str, decision: Refusal | LocalAnswer | Forward, writer: asyncio.StreamWriter
    ) -> None:
        if isinstance(decision, LocalAnswer):
            await _respond(writer, decision.status, decision.body, decision.content_type, head=method == "HEAD")
            return
        if isinstance(decision, Refusal):
            await self._refuse(writer, decision)
            return
        if decision.stripped_betas:
            shown = [b[:100] for b in decision.stripped_betas if _BETA.fullmatch(b)][:10]
            emit({LOG_KEY: "betas_stripped", "betas": shown})
        async with self._slots:
            # Admitted after waiting for a slot: the request ahead may have used up the budget.
            admitted = await self._admit(decision)
            if isinstance(admitted, Refusal):
                await self._refuse(writer, admitted)
                return
            await self._forward(admitted.fwd, writer, admitted)

    async def _refuse(self, writer: asyncio.StreamWriter, r: Refusal) -> None:
        if r.status == 402 and r.reason in BUDGET_REASONS and not self.budget_stopped:
            self.budget_stopped = True
            self._ledger({LOG_KEY: "budget_stop", "run_id": self.cfg.run_id, "status": 402, "reason": r.reason})
        self._log_refusal(r.status, r.reason)
        if r.retry_after is None:
            # ``x-should-retry: false``: Claude Code must not retry a final refusal (it would loop).
            extra = [("x-should-retry", "false")]
        else:
            # Transient: Claude Code retries it (integer seconds; above 60 it would give up at once).
            extra = [("retry-after", str(r.retry_after)), ("x-should-retry", "true")]
        await _respond(writer, r.status, _error_body(r.error_type, r.message), "application/json", extra)

    def _log_refusal(self, status: int, reason: str) -> None:
        self.refusals += 1
        if self.refusals <= MAX_LOGGED_REFUSALS:
            emit({LOG_KEY: "refused", "status": status, "reason": reason})
        elif self.refusals == MAX_LOGGED_REFUSALS + 1:
            emit({LOG_KEY: "refusals_not_logged", "after": MAX_LOGGED_REFUSALS})

    # -- admission ----------------------------------------------------------------------------

    def _budget_refusal(self, message: str, reason: str) -> Refusal:
        return _refuse(402, "billing_error", message, reason)

    def _retryable(self, message: str, reason: str) -> Refusal:
        """503 the client should retry: nothing is known to be wrong with the request or the
        budget (review H1: a transient failure must never look like "budget exhausted")."""
        return Refusal(503, "api_error", message, reason, retry_after=self.cfg.retry_after_seconds)

    def _ledger_full(self) -> bool:
        return self.ledger_bytes + LEDGER_HEADROOM_BYTES > self.cfg.usage_file_limit

    async def _admit(self, fwd: Forward) -> _Admitted | Refusal:
        """Admit a metered request only if its worst-case cost fits what is left of the budget
        (after the other in-flight requests' reservations): input at the dearest rate it may be
        billed at, plus ``max_tokens`` of output. Reserves the worst case until it settles.

        Outcomes: admitted (``max_tokens`` possibly lowered, never below ``min_output_tokens``);
        **402** (final) once the budget is spent or when the *measured* request can't fit; **503**
        (retryable) when the size could not be measured (``count_tokens`` failed and the byte bound
        doesn't fit) or in-flight requests did not settle within ``admission_timeout``."""
        if self.ledger_failed:
            return _refuse(500, "api_error", "Odin gateway cannot record usage; refusing.", "ledger")
        if self._ledger_full():
            return self._budget_refusal(
                "Odin gateway usage log is full for this run; no further requests. Stop now.", "ledger_full"
            )
        price = price_for(fwd.model, self.cfg.prices)
        counted: int | None = None
        asked = False
        deadline = asyncio.get_running_loop().time() + self.cfg.admission_timeout
        while True:
            budget, spent = self.cfg.budget_usd, self.spent_usd
            remaining = budget - spent - self.reserved_usd
            if spent >= budget:
                return self._budget_refusal(
                    f"Odin task budget exhausted: ${spent:.4f} spent of ${budget:.4f}. Stop now.", "budget_exhausted"
                )
            input_tokens = fwd.input_token_bound if counted is None else counted
            # The tier its prompt length selects (Haiku 5.5): the bound is an upper bound of the
            # prompt, and the dearer tier is never cheaper, so this is still the worst case.
            tier = price.for_prompt(input_tokens)
            in_rate, out_rate = worst_input_price(tier, fwd.cache_write), tier.output / 1_000_000
            worst = input_tokens * in_rate + fwd.max_tokens * out_rate
            if worst <= remaining:
                return self._reserve(fwd, worst, input_tokens)
            if not asked:  # the byte bound is loose: ask the API for the real input size (free)
                asked = True
                result = await self._count_input_tokens(fwd)
                if isinstance(result, Refusal):
                    return result
                counted = result
                continue
            if self.in_flight > 0:  # others in flight: wait for one to settle, then re-check
                settled = self._settled
                try:
                    async with asyncio.timeout_at(deadline):
                        await settled.wait()
                except TimeoutError:
                    return self._retryable(
                        "Odin gateway: other requests of this run are still running; retry shortly.",
                        "admission_timeout",
                    )
                continue
            if counted is None:  # count_tokens failed: the size is unknown, not too large
                return self._retryable(
                    "Odin gateway could not measure this request against the budget; retry shortly.",
                    "count_tokens_unavailable",
                )
            input_cost = input_tokens * in_rate
            fit = math.floor((remaining - input_cost) / out_rate) if remaining > input_cost else 0
            target = min(fit, fwd.max_tokens - 1)
            lowered = lower_max_tokens(fwd, target) if target >= self.cfg.min_output_tokens else None
            if lowered is None:
                return self._budget_refusal(
                    f"Odin task budget: this request could cost up to ${worst:.4f} but only "
                    f"${max(remaining, 0):.4f} of ${budget:.4f} is left. Stop now.",
                    "budget_insufficient",
                )
            emit({LOG_KEY: "max_tokens_lowered", "from": fwd.max_tokens, "to": lowered.max_tokens})
            return self._reserve(lowered, input_cost + lowered.max_tokens * out_rate, input_tokens)

    def _reserve(self, fwd: Forward, worst: float, input_tokens: int) -> _Admitted | Refusal:
        self.started += 1
        self.in_flight += 1
        self.reserved_usd += worst
        admitted = _Admitted(fwd, self.started, worst, input_tokens)
        # Written before forwarding: if the gateway dies mid-request, Odin still bills the
        # reservation (the API may have run it).
        self._ledger(
            {
                LOG_KEY: "started",
                "run_id": self.cfg.run_id,
                "seq": admitted.seq,
                "model": fwd.model,
                "max_tokens": fwd.max_tokens,
                "input_tokens_estimate": input_tokens,
                "reserve_usd": round(worst, 8),
            }
        )
        if self.ledger_failed:  # not recorded: not forwarded either
            self._release(admitted)
            return _refuse(500, "api_error", "Odin gateway cannot record usage; refusing.", "ledger")
        return admitted

    def _release(self, admitted: _Admitted) -> None:
        self.in_flight -= 1
        self.reserved_usd = 0.0 if self.in_flight <= 0 else max(0.0, self.reserved_usd - admitted.reserve_usd)
        self.in_flight = max(self.in_flight, 0)

    async def _count_input_tokens(self, fwd: Forward) -> int | Refusal | None:
        """Input tokens of ``fwd`` per ``count_tokens`` (free; plus a margin). None if the API could
        not say for a transient reason (timeout, connection, 408/429/5xx/529, malformed answer); a
        final 400 Refusal if it rejected the request (another 4xx)."""
        status = 0
        try:
            data = json.loads(fwd.body)
            count_body = dump_json({k: data[k] for k in COUNT_TOKENS_FIELDS if k in data})
            del data
            base, _, query = fwd.path.partition("?")
            path = base.removesuffix("/v1/messages") + "/v1/messages/count_tokens" + (f"?{query}" if query else "")
            req = replace(fwd, path=path, body=count_body, metered=False, stream=False)
            async with asyncio.timeout(COUNT_TOKENS_TIMEOUT):
                up_reader, up_writer = await self._open_upstream()
                try:
                    up_writer.write(self._request_bytes(req))
                    await up_writer.drain()
                    status_line, resp_headers = await _read_head(up_reader)
                    status = int(status_line.split(" ")[1])
                    body = b"".join([c async for c in _iter_body(up_reader, resp_headers, 64 * 1024)])
                finally:
                    up_writer.close()
            n = json.loads(body).get("input_tokens") if status == 200 else None
        except Exception as exc:  # transient: the caller answers a retryable 503
            emit({LOG_KEY: "count_tokens_failed", "error": type(exc).__name__})
            return None
        if 400 <= status < 500 and status not in (408, 429):
            emit({LOG_KEY: "count_tokens_rejected", "status": status})
            return _refuse(
                400,
                "invalid_request_error",
                f"The API refused to count this request's tokens (HTTP {status}); Odin can't admit it.",
                "count_tokens_rejected",
            )
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            emit({LOG_KEY: "count_tokens_failed", "status": status})
            return None
        return math.ceil(n * COUNT_TOKENS_MARGIN)

    # -- forwarding ---------------------------------------------------------------------------

    async def _open_upstream(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        up = self.cfg.upstream
        tls = self._ssl if up.scheme == "https" else None
        if self.cfg.proxy is None:
            return await asyncio.open_connection(
                up.host, up.port, ssl=tls, server_hostname=up.host if tls else None, limit=MAX_HEADER_BYTES
            )
        reader, writer = await asyncio.open_connection(*self.cfg.proxy, limit=MAX_HEADER_BYTES)
        authority = f"{up.host}:{up.port}"
        writer.write(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode())
        await writer.drain()
        status_line, _ = await _read_head(reader)
        if status_line.split(" ")[1:2] != ["200"]:
            writer.close()
            raise HttpError(502, f"proxy refused the tunnel ({status_line[:60]})")
        if tls is not None:
            await writer.start_tls(tls, server_hostname=up.host)
        return reader, writer

    def _request_bytes(self, fwd: Forward) -> bytes:
        """The upstream request. Every header line is re-checked here, right before it is written
        (defence in depth against header injection): ValueError if one is not clean."""
        up = self.cfg.upstream
        host = up.host if up.port in (80, 443) else f"{up.host}:{up.port}"
        headers = [
            *fwd.headers,
            ("content-type", "application/json"),
            ("x-api-key", self._key),
            ("host", host),
            ("content-length", str(len(fwd.body))),
            ("accept-encoding", "identity"),
            ("connection", "close"),
        ]
        check_header_fields(headers)
        if not _PATH.fullmatch(fwd.path):
            raise ValueError("invalid path")
        head = f"POST {fwd.path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers) + "\r\n"
        return head.encode("ascii") + fwd.body

    async def _forward(self, fwd: Forward, writer: asyncio.StreamWriter, admitted: _Admitted) -> None:
        """Forward one metered request and relay the response. The outcome is one of: ``unbilled``
        (never sent, or the API answered with an error status), ``metered`` (usage read from the
        response, even if the client hung up: the stream is drained up to ``drain_timeout``),
        ``conservative`` (sending began, but the usage never arrived: billed as input +
        ``max_tokens`` output, marked ``estimated``) or ``stream_error`` (the stream ended in an SSE
        ``error`` event: billed the same way, recorded with its own basis)."""
        meter = StreamMeter()
        status, request_id, stop_reason = 502, None, None
        tokens: TokenUsage | None = None
        outcome = "unbilled"
        client_gone = False
        up_writer: asyncio.StreamWriter | None = None
        try:
            request = self._request_bytes(fwd)
        except ValueError:
            await self._refuse(writer, _refuse(400, "invalid_request_error", "Invalid request.", "header"))
            self._settle(admitted, "unbilled", None, meter, 0, None, None)
            return
        try:
            async with asyncio.timeout(self.cfg.upstream_timeout):
                try:
                    up_reader, up_writer = await self._open_upstream()
                    # From the first byte written the API may run (and bill) it: a write or drain
                    # failure after this point is billed conservatively, never "unbilled".
                    outcome = BASIS_CONSERVATIVE
                    up_writer.write(request)
                    await up_writer.drain()
                    del request
                    status_line, resp_headers = await _read_head(up_reader)
                    status = int(status_line.split(" ")[1])
                except (OSError, HttpError, ValueError, IndexError, asyncio.IncompleteReadError, ssl.SSLError) as exc:
                    emit({LOG_KEY: "upstream_error", "error": type(exc).__name__})
                    with contextlib.suppress(Exception):
                        await _respond(
                            writer,
                            502,
                            _error_body("api_error", "Odin gateway could not reach the API."),
                            "application/json",
                        )
                    return
                if status != 200:
                    outcome = "unbilled"  # an API error is not billed
                request_id = _header(resp_headers, "request-id")
                out_headers = [
                    (k.lower(), v)
                    for k, v in resp_headers
                    if (k.lower() in _RESPONSE_HEADERS or k.lower().startswith(_RESPONSE_PREFIXES))
                    and _FIELD_VALUE.fullmatch(v)
                ]
                ctype = (_header(resp_headers, "content-type") or "").lower()
                if status == 200 and ctype.startswith("text/event-stream"):
                    head = [_status_line(status)] + [f"{k}: {v}\r\n".encode("latin-1") for k, v in out_headers]
                    client_gone = not await _send(writer, b"".join(head) + b"connection: close\r\n\r\n")
                    body_iter = _iter_body(up_reader, resp_headers, None)
                    if not client_gone:
                        async for chunk in body_iter:
                            meter.feed(chunk)
                            if not await _send(writer, chunk):
                                client_gone = True
                                break
                    if client_gone and not meter.finished and not meter.errored:
                        # The client hung up: keep reading (not relaying) until the usage arrives,
                        # so what it received is billed (QA-6a F7).
                        emit({LOG_KEY: "client_gone", "draining": True})
                        try:
                            async with asyncio.timeout(self.cfg.drain_timeout):
                                async for chunk in body_iter:
                                    meter.feed(chunk)
                                    if meter.finished or meter.errored:
                                        break
                        except TimeoutError:
                            emit({LOG_KEY: "drain_timeout"})
                    stop_reason = meter.stop_reason
                    if meter.metered:
                        tokens, outcome = meter.tokens(), BASIS_METERED
                    elif meter.errored:
                        outcome = BASIS_STREAM_ERROR
                else:
                    body = b"".join([c async for c in _iter_body(up_reader, resp_headers, MAX_RESPONSE_BYTES)])
                    if status == 200:
                        try:
                            data = json.loads(body)
                        except (ValueError, RecursionError):
                            data = None
                        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
                            tokens, stop_reason = usage_from_api(data["usage"]), data.get("stop_reason")
                            outcome = BASIS_METERED
                    await _respond(
                        writer,
                        status,
                        body,
                        ctype or "application/json",
                        [(k, v) for k, v in out_headers if k != "content-type"],
                    )
        except TimeoutError:
            emit({LOG_KEY: "upstream_error", "error": "timeout"})
        except (ConnectionError, OSError, asyncio.IncompleteReadError, HttpError, ValueError, ssl.SSLError) as exc:
            # The client or the upstream went away mid-response; the outcome says what is billed.
            emit({LOG_KEY: "stream_broken", "error": type(exc).__name__})
        finally:
            if up_writer is not None:
                up_writer.close()
            self._settle(admitted, outcome, tokens, meter, status, stop_reason, request_id)

    # -- accounting ---------------------------------------------------------------------------

    def _settle(
        self,
        admitted: _Admitted,
        outcome: str,
        tokens: TokenUsage | None,
        meter: StreamMeter,
        status: int,
        stop_reason: object,
        request_id: object,
    ) -> None:
        """Release the reservation and record what the request costs. Never raises."""
        fwd = admitted.fwd
        self._release(admitted)
        if outcome == "unbilled":
            self._ledger({LOG_KEY: "unbilled", "run_id": self.cfg.run_id, "seq": admitted.seq, "status": status})
            self._notify_settled()
            return
        try:
            price = price_for(fwd.model, self.cfg.prices)
            estimated = outcome != BASIS_METERED or tokens is None or tokens.suspect
            if outcome == BASIS_METERED and tokens is not None:
                cost = cost_usd(tokens, price)
            elif meter.started:  # the input side is known; output: everything it may have made
                outcome = outcome if outcome != BASIS_METERED else BASIS_CONSERVATIVE
                seen = meter.tokens()
                tokens = replace(seen, output_tokens=max(seen.output_tokens, fwd.max_tokens))
                cost = cost_usd(tokens, price)
            else:
                outcome = outcome if outcome != BASIS_METERED else BASIS_CONSERVATIVE
                tokens = TokenUsage(input_tokens=admitted.input_tokens, output_tokens=fwd.max_tokens)
                cost = admitted.reserve_usd
        except Exception as exc:  # pricing can't fail for an admitted model; bill the reservation anyway
            emit({LOG_KEY: "internal_error", "error": type(exc).__name__})
            tokens = TokenUsage(input_tokens=admitted.input_tokens, output_tokens=fwd.max_tokens)
            cost, estimated, outcome = admitted.reserve_usd, True, BASIS_CONSERVATIVE
        self.spent_usd += cost
        self.seq += 1
        self._ledger(
            usage_record(
                run_id=self.cfg.run_id,
                seq=admitted.seq,
                model=fwd.model,
                tokens=tokens,
                cost=cost,
                total=self.spent_usd,
                budget=self.cfg.budget_usd,
                status=status,
                stream=fwd.stream,
                complete=outcome == BASIS_METERED,
                stop_reason=stop_reason,
                request_id=request_id,
                estimated=estimated,
                basis=outcome,
            )
        )
        self._notify_settled()

    def _notify_settled(self) -> None:
        """Wake every admission waiting for an in-flight request to settle."""
        self._settled.set()
        self._settled = asyncio.Event()

    def _ledger(self, record: Mapping[str, Any]) -> None:
        """Write an accounting record. If it can't be written, no further metered request is
        admitted (fail closed), and the failure is logged."""
        try:
            self.ledger_bytes += emit(record, self.cfg.usage_file)
        except OSError as exc:
            self.ledger_failed = True
            with contextlib.suppress(Exception):
                emit({LOG_KEY: "ledger_error", "error": type(exc).__name__})


def read_key(path: str) -> str:
    """Read the key file and delete it, so nothing in the container's filesystem keeps it. Fails
    (the gateway does not start) if the file can't be deleted."""
    with open(path, encoding="utf-8") as fh:
        key = fh.read().strip()
    try:
        os.unlink(path)
    except OSError as exc:
        raise SystemExit(f"cannot delete the key file: {type(exc).__name__}") from None
    return key


def load(config_path: str) -> tuple[GatewayConfig, str]:
    """The configuration and the key (the key file is deleted once read)."""
    with open(config_path, encoding="utf-8") as fh:
        cfg = GatewayConfig.from_json(json.load(fh))
    if not cfg.key_file:
        raise SystemExit("no key_file configured")
    return cfg, read_key(cfg.key_file)


async def _main(cfg: GatewayConfig, key: str) -> None:
    gateway = Gateway(cfg, key)
    server = await gateway.serve()
    emit({LOG_KEY: "ready", "port": cfg.port, "budget_usd": cfg.budget_usd, "models": list(cfg.allowed_models)})
    started = time.monotonic()
    async with server:
        try:
            await server.serve_forever()
        finally:
            emit(
                {
                    LOG_KEY: "stopped",
                    "total_usd": round(gateway.spent_usd, 8),
                    "uptime_s": round(time.monotonic() - started),
                }
            )


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        raise SystemExit("usage: odin_gateway.py <config.json>")
    asyncio.run(_main(*load(args[0])))


if __name__ == "__main__":
    main()
