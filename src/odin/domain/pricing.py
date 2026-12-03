"""Dollar cost of a model call from its token usage (ADR-0016, product decision 15).

Pure and **standard library only**: this module is also copied verbatim into the per-run LLM
gateway container (``odin.gateway``), which runs without the ``odin`` package installed. Do not
import anything from ``odin`` here.

Anthropic's ``usage`` fields are disjoint: ``input_tokens`` excludes cache writes and cache reads;
``output_tokens`` includes thinking tokens (thinking is billed as output). Cache writes are split
by TTL when the response says so (``cache_creation.ephemeral_1h_input_tokens``); any remainder of
``cache_creation_input_tokens`` is priced as a 5-minute write.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

PRICE_FIELDS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
_MTOK = 1_000_000
# No single request comes near this many tokens of one kind; a larger (or non-integer, negative)
# count from the API is clamped and the usage marked ``suspect`` instead of overflowing a float
# (``int * float`` raises ``OverflowError`` for huge ints) or silently counting zero.
MAX_TOKENS_PER_FIELD = 1_000_000_000


class UnknownModelPrice(KeyError):
    """No price is configured for this model."""


@dataclass(frozen=True)
class ModelPrice:
    """US dollars per million tokens."""

    input: float
    output: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "ModelPrice":
        missing = [f for f in PRICE_FIELDS if f not in data]
        extra = [k for k in data if k not in PRICE_FIELDS]
        if missing or extra:
            raise ValueError(f"model price needs exactly {', '.join(PRICE_FIELDS)}")
        values = {}
        for f in PRICE_FIELDS:
            v = data[f]
            if isinstance(v, bool) or not isinstance(v, int | float) or not 0 <= float(v) <= 10_000:
                raise ValueError(f"model price {f} must be a number between 0 and 10000")
            values[f] = float(v)
        return cls(**values)

    def as_dict(self) -> dict[str, float]:
        return {f: getattr(self, f) for f in PRICE_FIELDS}


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    # All cache writes (both TTLs), as in ``usage.cache_creation_input_tokens``.
    cache_creation_input_tokens: int = 0
    # The 1-hour part of the above, when known (``usage.cache_creation.ephemeral_1h_input_tokens``).
    cache_creation_1h_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    # A field was malformed (not an integer, negative) or absurdly large (clamped to
    # ``MAX_TOKENS_PER_FIELD``): the cost is an estimate. Not part of equality.
    suspect: bool = field(default=False, compare=False)


def _count(value: object, bad: list[bool]) -> int:
    """A token count; ``None``/absent is 0. Anything else that is not a sane integer is clamped
    (huge: to the maximum, conservative) or 0 (negative, wrong type), and flagged in ``bad``."""
    if value is None:
        return 0
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        bad.append(True)
        return 0
    if value > MAX_TOKENS_PER_FIELD:
        bad.append(True)
        return MAX_TOKENS_PER_FIELD
    return value


def usage_from_api(usage: Mapping[str, Any] | None) -> TokenUsage:
    """A ``TokenUsage`` from an API ``usage`` object (JSON), or from an ``agent.usage`` event
    payload (which carries the 1-hour cache writes as a top-level
    ``cache_creation_1h_input_tokens``). Missing fields count 0; malformed or huge ones mark the
    result ``suspect``."""
    if not isinstance(usage, Mapping):
        return TokenUsage()
    bad: list[bool] = []
    creation = usage.get("cache_creation")
    if isinstance(creation, Mapping):
        one_hour = _count(creation.get("ephemeral_1h_input_tokens"), bad)
    else:
        one_hour = _count(usage.get("cache_creation_1h_input_tokens"), bad)
    tokens = TokenUsage(
        input_tokens=_count(usage.get("input_tokens"), bad),
        output_tokens=_count(usage.get("output_tokens"), bad),
        cache_creation_input_tokens=_count(usage.get("cache_creation_input_tokens"), bad),
        cache_creation_1h_input_tokens=one_hour,
        cache_read_input_tokens=_count(usage.get("cache_read_input_tokens"), bad),
        suspect=bool(bad),
    )
    return tokens


def price_for(model: str, prices: Mapping[str, ModelPrice]) -> ModelPrice:
    """The price of ``model``: an exact match, else ``<alias>-YYYYMMDD`` (a dated snapshot such as
    ``claude-x-5-5-20261201`` uses its alias's price). Any other suffix (``-fast``, ``-v2``, a
    different model sharing a prefix) is unknown. Raises ``UnknownModelPrice``."""
    if model in prices:
        return prices[model]
    alias, sep, date = model.rpartition("-")
    if sep and len(date) == 8 and date.isascii() and date.isdigit() and alias in prices:
        return prices[alias]
    raise UnknownModelPrice(model)


def cost_usd(usage: TokenUsage, price: ModelPrice) -> float:
    """Dollars for one call. Thinking is part of ``output_tokens``. Counts are clamped to
    ``0..MAX_TOKENS_PER_FIELD`` so a bogus value can never raise (``OverflowError``)."""

    def n(v: int) -> int:
        return min(max(v, 0), MAX_TOKENS_PER_FIELD)

    writes = n(usage.cache_creation_input_tokens)
    one_hour = min(n(usage.cache_creation_1h_input_tokens), writes)
    total = (
        n(usage.input_tokens) * price.input
        + n(usage.output_tokens) * price.output
        + (writes - one_hour) * price.cache_write_5m
        + one_hour * price.cache_write_1h
        + n(usage.cache_read_input_tokens) * price.cache_read
    )
    return total / _MTOK
