"""Technical indicators over candle closes. Pure functions, floats."""

from __future__ import annotations

from collections.abc import Sequence


def ema(closes: Sequence[float], period: int) -> float | None:
    """Exponential moving average of the last value, seeded with the SMA of the first `period` closes."""
    if period < 1:
        raise ValueError("period must be >= 1")
    if len(closes) < period:
        return None
    k = 2 / (period + 1)
    value = sum(closes[:period]) / period
    for c in closes[period:]:
        value = c * k + value * (1 - k)
    return value


def rsi(closes: Sequence[float], period: int = 14) -> float | None:
    """Wilder's RSI of the last value. Needs at least period + 1 closes."""
    if period < 1:
        raise ValueError("period must be >= 1")
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for prev, cur in zip(closes[:period], closes[1:period + 1]):
        d = cur - prev
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    for prev, cur in zip(closes[period:], closes[period + 1:]):
        d = cur - prev
        avg_gain = (avg_gain * (period - 1) + max(d, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0.0)) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100 - 100 / (1 + rs)
