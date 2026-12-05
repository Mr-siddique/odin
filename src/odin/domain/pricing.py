"""Dollar cost of a model call from its token usage (ADR-0016, product decision 15).

Pure and **standard library only**: this module is also copied verbatim into the per-run LLM
gateway container (``odin.gateway``), which runs without the ``odin`` package installed. Do not
import anything from ``odin`` here.

Anthropic's ``usage`` fields are disjoint: ``input_tokens`` excludes cache writes and cache reads;
``output_tokens`` includes thinking tokens (thinking is billed as output). Cache writes are split
by TTL when the response says so (``cache_creation.ephemeral_1h_input_tokens``); any remainder of
``cache_creation_input_tokens`` is priced as a 5-minute write.

Prompt-length tiers (Claude Haiku 5.5: one rate card up to 100K prompt tokens, a dearer one above,
per the claude-api skill's ``shared/models.md``): a price may carry ``above_tokens`` and the five
``above_*`` rates. A call whose **prompt** (``input_tokens`` + cache writes + cache reads: every
token of the request, the reading that puts more calls in the dearer tier) is larger than
``above_tokens`` is priced entirely at the ``above_*`` rates. The dearer tier must not be cheaper
in any field, so an upper bound of the prompt always gives an upper bound of the price
(``ModelPrice.for_prompt``, used by the gateway's worst-case admission).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

PRICE_FIELDS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
# Optional prompt-length tier: ``above_tokens`` plus ``above_<field>`` for every price field.
TIER_THRESHOLD_FIELD = "above_tokens"
TIER_FIELDS = tuple(f"above_{f}" for f in PRICE_FIELDS)
_MTOK = 1_000_000
# No single request comes near this many tokens of one kind; a larger (or non-integer, negative)
# count from the API is clamped and the usage marked ``suspect`` instead of overflowing a float
# (``int * float`` raises ``OverflowError`` for huge ints) or silently counting zero.
MAX_TOKENS_PER_FIELD = 1_000_000_000


class UnknownModelPrice(KeyError):
    """No price is configured for this model."""


@dataclass(frozen=True)
class ModelPrice:
    """US dollars per million tokens. ``above`` (with ``above_tokens``): the rates for a call whose
    prompt is larger than ``above_tokens`` (see the module docstring)."""

    input: float
    output: float
    cache_write_5m: float
    cache_write_1h: float
    cache_read: float
    above_tokens: int | None = None
    above: "ModelPrice | None" = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "ModelPrice":
        tiered = any(k == TIER_THRESHOLD_FIELD or k in TIER_FIELDS for k in data)
        allowed = PRICE_FIELDS + ((TIER_THRESHOLD_FIELD, *TIER_FIELDS) if tiered else ())
        missing = [f for f in allowed if f not in data]
        extra = [k for k in data if k not in allowed]
        if missing or extra:
            raise ValueError(
                f"model price needs exactly {', '.join(PRICE_FIELDS)} (and, for a prompt-length tier, "
                f"{TIER_THRESHOLD_FIELD} with every above_<field>)"
            )
        base = cls._flat(data, "")
        if not tiered:
            return base
        threshold = data[TIER_THRESHOLD_FIELD]
        if isinstance(threshold, float) and threshold.is_integer():
            threshold = int(threshold)  # a JSON env value typed dict[str, float] arrives as 100000.0
        if isinstance(threshold, bool) or not isinstance(threshold, int) or not 1 <= threshold <= MAX_TOKENS_PER_FIELD:
            raise ValueError(f"model price {TIER_THRESHOLD_FIELD} must be a whole number of tokens")
        above = cls._flat(data, "above_")
        if any(getattr(above, f) < getattr(base, f) for f in PRICE_FIELDS):
            raise ValueError("model price above_<field> rates must not be lower than the base rates")
        return replace(base, above_tokens=threshold, above=above)

    @classmethod
    def _flat(cls, data: Mapping[str, Any], prefix: str) -> "ModelPrice":
        r = {f: _rate(data[prefix + f], prefix + f) for f in PRICE_FIELDS}
        return cls(r["input"], r["output"], r["cache_write_5m"], r["cache_write_1h"], r["cache_read"])

    def as_dict(self) -> dict[str, float]:
        out: dict[str, float] = {f: getattr(self, f) for f in PRICE_FIELDS}
        if self.above is not None and self.above_tokens is not None:
            out[TIER_THRESHOLD_FIELD] = self.above_tokens
            out.update({f"above_{f}": getattr(self.above, f) for f in PRICE_FIELDS})
        return out

    def for_prompt(self, prompt_tokens: int) -> "ModelPrice":
        """The flat rates that apply to a call with this many prompt tokens (an upper bound of the
        prompt gives an upper bound of the price: the dearer tier is never cheaper)."""
        if self.above is not None and self.above_tokens is not None and prompt_tokens > self.above_tokens:
            return self.above
        return ModelPrice(self.input, self.output, self.cache_write_5m, self.cache_write_1h, self.cache_read)


def _rate(v: object, name: str) -> float:
    if isinstance(v, bool) or not isinstance(v, int | float) or not 0 <= float(v) <= 10_000:
        raise ValueError(f"model price {name} must be a number between 0 and 10000")
    return float(v)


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
    """Dollars for one call (at the tier its prompt length selects). Thinking is part of
    ``output_tokens``. Counts are clamped to
    ``0..MAX_TOKENS_PER_FIELD`` so a bogus value can never raise (``OverflowError``)."""

    def n(v: int) -> int:
        return min(max(v, 0), MAX_TOKENS_PER_FIELD)

    writes = n(usage.cache_creation_input_tokens)
    one_hour = min(n(usage.cache_creation_1h_input_tokens), writes)
    price = price.for_prompt(n(usage.input_tokens) + writes + n(usage.cache_read_input_tokens))
    total = (
        n(usage.input_tokens) * price.input
        + n(usage.output_tokens) * price.output
        + (writes - one_hour) * price.cache_write_5m
        + one_hour * price.cache_write_1h
        + n(usage.cache_read_input_tokens) * price.cache_read
    )
    return total / _MTOK
