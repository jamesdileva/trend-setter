"""Average True Range with Wilder's smoothing (Sprint 19).

True range for candle ``i`` (i >= 1): max(high-low, |high - prev_close|,
|low - prev_close|). Warm-up mirrors RSI: the first numeric value (index
``period``) is the simple mean of the first ``period`` true ranges
(TR_1..TR_period); from there Wilder smoothing applies
(``avg = (prev_avg * (period - 1) + tr) / period``).
"""

from __future__ import annotations

from decimal import Decimal


def atr(
    highs: list[Decimal], lows: list[Decimal], closes: list[Decimal], period: int
) -> list[float | None]:
    """Return one ATR output per candle (``None`` during warm-up)."""
    if period < 1:
        raise ValueError("ATR period must be at least 1.")
    if not (len(highs) == len(lows) == len(closes)):
        raise ValueError("ATR inputs must have equal lengths.")
    n = len(highs)
    output: list[float | None] = [None] * n
    if n < period + 1:
        return output

    true_ranges = [
        max(
            float(highs[i] - lows[i]),
            abs(float(highs[i] - closes[i - 1])),
            abs(float(lows[i] - closes[i - 1])),
        )
        for i in range(1, n)
    ]
    current = sum(true_ranges[:period]) / period
    output[period] = current
    for index in range(period + 1, n):
        current = (current * (period - 1) + true_ranges[index - 1]) / period
        output[index] = current
    return output
