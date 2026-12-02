"""Retry backoff for worker steps (ADR-0012). Pure: no I/O, no clock."""

# 2**62 seconds is far past any sane cap; clamping the exponent keeps the float finite.
_MAX_EXPONENT = 62


def retry_delay_seconds(attempts: int, *, base: float, cap: float, retry_after: float | None = None) -> float:
    """Seconds to wait before attempt ``attempts + 1``, after ``attempts`` (>= 1) consecutive failures.

    ``min(cap, max(retry_after or 0, base * 2**(attempts - 1)))``: exponential from ``base``, never
    shorter than GitHub's ``retry_after`` and never longer than ``cap`` (which also caps
    ``retry_after``). Negative inputs are treated as 0.
    """
    exponent = min(max(attempts - 1, 0), _MAX_EXPONENT)
    exponential = max(base, 0.0) * 2.0**exponent
    hinted = max(retry_after or 0.0, 0.0)
    return max(0.0, min(cap, max(hinted, exponential)))
