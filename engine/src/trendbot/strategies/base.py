"""Strategy interface (architecture.md §8).

Strategies are deterministic components that consume validated,
completed candles and produce a decision. They cannot call the exchange,
submit orders, or import ``trendbot.exchange`` / ``trendbot.execution``
— an architecture test enforces the import ban.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import ClassVar

from trendbot.market_data.candles import Candle
from trendbot.market_data.granularity import granularity_seconds
from trendbot.strategies.decisions import FLAT_POSITION, StrategyDecision, StrategyPosition


class Strategy(ABC):
    """Base class every strategy implements."""

    name: ClassVar[str]
    version: ClassVar[str] = "1.0.0"

    @abstractmethod
    def validate_config(self, config: object) -> None:
        """Raise :class:`StrategyConfigError` when the config is invalid."""

    @abstractmethod
    def required_history(self, config: object) -> int:
        """Minimum number of completed candles before signals are enabled."""

    def warmup_history(self, config: object) -> int:
        """Trailing window indicators are computed over (default: required).

        Recursive indicators (EMA/RSI) seeded on a minimal window are far
        from converged, so strategies with recursive state override this
        with a longer warm-up buffer (audit S-2). Callers feed exactly
        this many trailing candles; ``required_history`` remains the
        "enough data to signal at all" threshold.
        """
        return self.required_history(config)

    @abstractmethod
    def evaluate(
        self,
        candles: list[Candle],
        config: object,
        position: StrategyPosition = FLAT_POSITION,
    ) -> StrategyDecision:
        """Evaluate the latest completed candle and return a decision.

        Implementations must be deterministic: identical inputs produce
        identical decisions. Config changes apply at the next completed
        candle (the caller evaluates per candle), never mid-bucket.
        """


def contiguous_suffix(candles: list[Candle]) -> list[Candle]:
    """Candles after the last gap (Sprint 29): the newest contiguous run.

    Indicators are computed over this suffix instead of refusing to
    decide whenever any hole exists in the warm-up window (which, on
    daily candles, could block decisions for ~250 days per hole).
    Callers still refuse (`data_gap`) when the suffix itself is shorter
    than ``required_history``.
    """
    if len(candles) < 2:
        return list(candles)
    step = timedelta(seconds=granularity_seconds(candles[0].granularity))
    start = 0
    for index in range(1, len(candles)):
        if candles[index].start_time != candles[index - 1].start_time + step:
            start = index
    return candles[start:]


def find_data_gap(candles: list[Candle]) -> tuple[datetime, datetime] | None:
    """First non-contiguous step in ``candles``, or None when contiguous.

    Returns ``(expected_start, actual_start)`` for the first candle that
    does not start exactly one granularity step after its predecessor.
    Indicators assume one step per candle; a hole silently collapses time
    (audit D-1), so callers refuse to decide instead.
    """
    if len(candles) < 2:
        return None
    step = timedelta(seconds=granularity_seconds(candles[0].granularity))
    for previous, current in zip(candles, candles[1:], strict=False):
        expected = previous.start_time + step
        if current.start_time != expected:
            return expected, current.start_time
    return None
