"""Classification of failed GitHub responses: retry later, or give up (pure, no I/O).

Used by ``GitHubAppAuth`` for token exchanges and installation lookups, and by the worker on
``httpx.HTTPStatusError.response`` from ordinary REST calls.

- ``transient`` for any 5xx, any 429, and a 403 that is a rate limit: ``x-ratelimit-remaining: 0``,
  a ``Retry-After`` header, or a JSON ``message`` mentioning "rate limit" (GitHub's secondary
  rate limits). Everything else (401, 404, 422, other 403s, ...) is permanent.
- ``retry_after`` (seconds) is set only for transient errors: ``Retry-After`` if present, else for
  a rate limit ``x-ratelimit-reset`` minus ``now`` (floored at 0), else for a rate limit 60s
  (GitHub's documented minimum wait for secondary limits). A 5xx without ``Retry-After`` has none.
"""

import math
from dataclasses import dataclass

import httpx

# GitHub: "If ... no retry-after header ... wait for at least one minute before retrying."
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 60.0


@dataclass(frozen=True)
class GitHubErrorInfo:
    status_code: int
    transient: bool
    retry_after: float | None


def _parse_seconds(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _mentions_rate_limit(response: httpx.Response) -> bool:
    try:
        data = response.json()
    except (ValueError, httpx.ResponseNotRead):  # non-JSON (or undecodable) body, or streamed
        return False
    message = data.get("message") if isinstance(data, dict) else None
    return isinstance(message, str) and "rate limit" in message.lower()


def classify_response(response: httpx.Response, *, now: float) -> GitHubErrorInfo:
    """Classify a non-2xx GitHub response. ``now`` is epoch seconds (inject the clock)."""
    status = response.status_code
    headers = response.headers
    rate_limited = status == 429 or (
        status == 403
        and (
            headers.get("x-ratelimit-remaining", "").strip() == "0"
            or "retry-after" in headers
            or _mentions_rate_limit(response)
        )
    )
    transient = status >= 500 or rate_limited
    retry_after: float | None = None
    if transient:
        header_wait = _parse_seconds(headers.get("retry-after"))
        if header_wait is not None:
            retry_after = max(0.0, header_wait)
        elif rate_limited:
            reset = _parse_seconds(headers.get("x-ratelimit-reset"))
            retry_after = max(0.0, reset - now) if reset is not None else DEFAULT_RATE_LIMIT_WAIT_SECONDS
    return GitHubErrorInfo(status_code=status, transient=transient, retry_after=retry_after)
