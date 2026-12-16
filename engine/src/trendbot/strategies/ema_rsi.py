"""Baseline strategy: EMA crossover + RSI filter (architecture.md §8).

Exact semantics (implementation.md §8):

- bullish cross at completed candle ``t``: ``fast[t-1] <= slow[t-1]`` and
  ``fast[t] > slow[t]``; bearish is the mirror image;
- entry candidate: bullish cross AND RSI below the configured entry
  ceiling. A bullish cross blocked by the filter becomes an explicit HOLD
  with its own reason — never a silent drop. With ``entry_window_candles``
  > 1 a cross also remains actionable for that many candles while flat
  and still above the slow EMA (audit S-3: recovers entries missed while
  the app was off); indicators run over the newest contiguous suffix,
  with an explicit ``data_gap`` HOLD only when that suffix is shorter
  than required history (audit D-1, Sprint 29);
- exit candidate: bearish cross (RSI is not a condition for exits), or the
  optional RSI exit floor while in a position (disabled by default);
- duplicate-entry guard: a BUY while already long becomes HOLD;
- insufficient history → HOLD with an explicit reason (no signal).

Baseline defaults (fast 20 / slow 50 / RSI 14 / ceiling 70) are starting
values from the roadmap — not optimized or recommended settings.
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar, TypedDict

from trendbot.market_data.candles import Candle
from trendbot.strategies.base import Strategy, contiguous_suffix, find_data_gap
from trendbot.strategies.config import EmaRsiConfig, StrategyConfigError
from trendbot.strategies.decisions import (
    FLAT_POSITION,
    SignalType,
    StrategyDecision,
    StrategyPosition,
)
from trendbot.strategies.indicators.atr import atr
from trendbot.strategies.indicators.ema import ema
from trendbot.strategies.indicators.rsi import rsi

BULLISH = "bullish"
BEARISH = "bearish"


def detect_crossover(
    fast: list[float | None], slow: list[float | None]
) -> str | None:
    """Classify the crossover at the last index: BULLISH/BEARISH/None.

    Both indicator values at ``t - 1`` and ``t`` must be present
    (post-warm-up); a cross at ``t`` requires the relation to flip exactly
    on that candle — an already-above/below pair is not a cross.
    """
    if len(fast) != len(slow) or len(fast) < 2:
        return None
    previous_fast, previous_slow = fast[-2], slow[-2]
    current_fast, current_slow = fast[-1], slow[-1]
    if None in (previous_fast, previous_slow, current_fast, current_slow):
        return None
    assert previous_fast is not None and previous_slow is not None
    assert current_fast is not None and current_slow is not None
    if previous_fast <= previous_slow and current_fast > current_slow:
        return BULLISH
    if previous_fast >= previous_slow and current_fast < current_slow:
        return BEARISH
    return None


def recent_bullish_cross_age(
    fast: list[float | None], slow: list[float | None], window: int
) -> int | None:
    """Bars-ago of the newest bullish cross within ``window``, or None.

    Age 0 is an exact cross on the last candle. A cross counts only when
    every involved value is present and the fast EMA is still above the
    slow EMA on the last candle (audit S-3 recent-cross policy).
    """
    if window < 1 or len(fast) != len(slow) or len(fast) < 2:
        return None
    if fast[-1] is None or slow[-1] is None or fast[-1] <= slow[-1]:
        return None
    for age in range(min(window, len(fast) - 1)):
        index = len(fast) - 1 - age
        prev_fast, prev_slow = fast[index - 1], slow[index - 1]
        cur_fast, cur_slow = fast[index], slow[index]
        if None in (prev_fast, prev_slow, cur_fast, cur_slow):
            continue
        assert prev_fast is not None and prev_slow is not None
        assert cur_fast is not None and cur_slow is not None
        if prev_fast <= prev_slow and cur_fast > cur_slow:
            return age
    return None


class _DecisionBase(TypedDict):
    """Fields every decision of this strategy shares."""

    product_id: str
    timeframe: str
    candle_time: datetime
    indicator_values: dict[str, str]
    strategy_name: str
    strategy_version: str
    config_hash: str


class EmaRsiStrategy(Strategy):
    """Configurable EMA crossover + RSI filter (per product/timeframe)."""

    name: ClassVar[str] = "ema_rsi_baseline"
    version: ClassVar[str] = "1.0.0"

    def validate_config(self, config: object) -> None:
        if not isinstance(config, EmaRsiConfig):
            raise StrategyConfigError(
                "This strategy requires an EmaRsiConfig configuration."
            )
        config.require_valid()

    def required_history(self, config: object) -> int:
        assert isinstance(config, EmaRsiConfig)
        # EMA needs slow+1 closes for a cross at t (values at t-1 and t);
        # RSI needs rsi_period+2 closes for a value at t-1. The optional
        # ATR stop needs atr_period+1 closes for an ATR value at t.
        needed = max(config.slow_ema_period + 1, config.rsi_period + 2)
        if config.stop_atr_multiple is not None:
            needed = max(needed, config.atr_period + 1)
        return needed

    def warmup_history(self, config: object) -> int:
        assert isinstance(config, EmaRsiConfig)
        # Audit S-2: a trailing window of exactly required_history seeds
        # EMA(slow) with one recursive update, making it effectively an
        # SMA. Compute indicators over ~5x the slowest period instead so
        # the seed has converged (250 candles for the 20/50 baseline).
        return max(self.required_history(config), 5 * config.slow_ema_period)

    def evaluate(
        self,
        candles: list[Candle],
        config: object,
        position: StrategyPosition | None = None,
    ) -> StrategyDecision:
        assert isinstance(config, EmaRsiConfig)
        self.validate_config(config)
        if not candles:
            raise ValueError("Evaluation requires at least one completed candle.")
        if any(not candle.is_complete for candle in candles):
            raise ValueError(
                "Strategies may only evaluate completed candles; "
                "the input contains incomplete candles."
            )

        decision_candle = candles[-1]
        if len(candles) < self.required_history(config):
            return self._decision(
                self._base(decision_candle, config, {}),
                signal=SignalType.HOLD,
                reason_code="insufficient_history",
                explanation=(
                    f"Not enough candle history yet for {config.product_id} at "
                    f"{config.timeframe} (need {self.required_history(config)} candles "
                    f"before signals are enabled; have {len(candles)}). No signal."
                ),
            )

        # Sprint 29: evaluate on the newest contiguous suffix. A hole
        # older than the suffix no longer blocks decisions for the whole
        # warm-up window; only a too-short suffix refuses (data_gap).
        suffix = contiguous_suffix(candles)
        if len(suffix) < self.required_history(config):
            gap = find_data_gap(candles)
            expected, actual = (
                gap
                if gap is not None
                else (candles[0].start_time, candles[-1].start_time)
            )
            return self._decision(
                self._base(decision_candle, config, {}),
                signal=SignalType.HOLD,
                reason_code="data_gap",
                explanation=(
                    f"Candle history for {config.product_id} at {config.timeframe} "
                    f"has a gap (expected a candle at {expected.isoformat()}, found "
                    f"{actual.isoformat()}). Need {self.required_history(config)} "
                    f"contiguous candles since the gap to decide; have "
                    f"{len(suffix)}. Indicators would otherwise treat missing "
                    "time as single steps."
                ),
            )
        candles = suffix

        closes = [candle.close for candle in candles]
        fast_series = ema(closes, config.fast_ema_period)
        slow_series = ema(closes, config.slow_ema_period)
        rsi_series = rsi(closes, config.rsi_period)
        atr_series = (
            atr(
                [candle.high for candle in candles],
                [candle.low for candle in candles],
                closes,
                config.atr_period,
            )
            if config.stop_atr_multiple is not None
            else []
        )
        crossover = detect_crossover(fast_series, slow_series)

        base = self._base(
            decision_candle,
            config,
            self._evidence(fast_series, slow_series, rsi_series, atr_series),
        )
        rsi_now = rsi_series[-1]
        known_position = position if position is not None else FLAT_POSITION

        # Optional ATR protective stop (Sprint 19): evaluated before any
        # crossover logic so protection wins on the same candle. Requires
        # a known entry price; without one the stop simply never fires.
        if (
            config.stop_atr_multiple is not None
            and known_position.side == "long"
            and known_position.entry_price is not None
            and atr_series
            and atr_series[-1] is not None
        ):
            atr_now = atr_series[-1]
            assert atr_now is not None
            stop_level = float(known_position.entry_price) - config.stop_atr_multiple * atr_now
            if float(decision_candle.close) < float(stop_level):
                return self._decision(
                    base,
                    signal=SignalType.SELL,
                    reason_code="atr_stop_exit",
                    explanation=(
                        f"The close ({decision_candle.close}) fell below the ATR "
                        f"stop level ({stop_level:.2f} = entry "
                        f"{known_position.entry_price} - "
                        f"{config.stop_atr_multiple:g} x ATR {atr_now:.2f}) — "
                        "exit the position (protective stop)."
                    ),
                )

        if crossover is None:
            # Optional protective exit: RSI floor while in a position,
            # even without a crossover (disabled by default).
            if (
                known_position.side == "long"
                and config.rsi_exit_floor is not None
                and rsi_now is not None
                and rsi_now < config.rsi_exit_floor
            ):
                return self._decision(
                    base,
                    signal=SignalType.SELL,
                    reason_code="rsi_exit_floor",
                    explanation=(
                        f"RSI ({rsi_now:.1f}) fell below the configured exit floor "
                        f"({config.rsi_exit_floor:g}) while a position is open — "
                        "exit candidate."
                    ),
                )
            # Recent-cross recovery (audit S-3): flat, still above the slow
            # EMA, and a bullish cross within the configured entry window —
            # e.g. the cross candle passed while the app was off, or its RSI
            # was blocked then and has since cooled.
            if known_position.side != "long":
                age = recent_bullish_cross_age(
                    fast_series, slow_series, config.entry_window_candles
                )
                if age is not None and age > 0:
                    if rsi_now is not None and rsi_now >= config.rsi_entry_ceiling:
                        return self._decision(
                            base,
                            signal=SignalType.HOLD,
                            reason_code="bullish_crossover_recent_rsi_blocked",
                            explanation=(
                                f"A bullish crossover {age} candle(s) ago is still "
                                f"within the entry window, but RSI ({rsi_now:.1f}) is "
                                f"at or above the entry ceiling "
                                f"({config.rsi_entry_ceiling:g}). No entry."
                            ),
                        )
                    return self._decision(
                        base,
                        signal=SignalType.BUY,
                        reason_code="bullish_crossover_recent_rsi_ok",
                        explanation=(
                            f"Bullish crossover {age} candle(s) ago is still within "
                            f"the {config.entry_window_candles}-candle entry window "
                            "and the fast EMA remains above the slow EMA with RSI "
                            "passing the entry filter — recovering a possibly "
                            "missed entry (audit S-3)."
                        ),
                    )
            return self._decision(
                base,
                signal=SignalType.HOLD,
                reason_code="no_crossover",
                explanation=self._no_cross_explanation(config),
            )

        if crossover == BULLISH:
            if known_position.side == "long":
                return self._decision(
                    base,
                    signal=SignalType.HOLD,
                    reason_code="already_in_position",
                    explanation=(
                        "A buy was signaled but a position is already open; "
                        "nothing new to do."
                    ),
                )
            if rsi_now is not None and rsi_now >= config.rsi_entry_ceiling:
                return self._decision(
                    base,
                    signal=SignalType.HOLD,
                    reason_code="bullish_crossover_rsi_blocked",
                    explanation=(
                        f"A bullish crossover occurred but RSI ({rsi_now:.1f}) is at or "
                        f"above the entry ceiling ({config.rsi_entry_ceiling:g}). No entry."
                    ),
                )
            return self._decision(
                base,
                signal=SignalType.BUY,
                reason_code="bullish_crossover_rsi_ok",
                explanation=(
                    "Bullish crossover: the fast EMA moved above the slow EMA and RSI "
                    "passed the entry filter."
                ),
            )

        # BEARISH: exits do not consult the RSI filter.
        if known_position.side == "long":
            return self._decision(
                base,
                signal=SignalType.SELL,
                reason_code="bearish_crossover_exit",
                explanation=(
                    "Bearish crossover: the fast EMA moved below the slow EMA while a "
                    "position is open — exit candidate."
                ),
            )
        return self._decision(
            base,
            signal=SignalType.SELL,
            reason_code="bearish_crossover",
            explanation=(
                "Bearish crossover: the fast EMA moved below the slow EMA. "
                "Exit candidate (no open position to exit)."
            ),
        )

    def _base(
        self,
        candle: Candle,
        config: EmaRsiConfig,
        evidence: dict[str, str],
    ) -> _DecisionBase:
        return {
            "product_id": candle.product_id,
            "timeframe": config.timeframe,
            "candle_time": candle.start_time,
            "indicator_values": evidence,
            "strategy_name": self.name,
            "strategy_version": self.version,
            "config_hash": config.config_hash(),
        }

    @staticmethod
    def _decision(
        base: _DecisionBase,
        *,
        signal: SignalType,
        reason_code: str,
        explanation: str,
    ) -> StrategyDecision:
        return StrategyDecision(
            product_id=base["product_id"],
            timeframe=base["timeframe"],
            candle_time=base["candle_time"],
            signal=signal,
            reason_code=reason_code,
            explanation=explanation,
            indicator_values=base["indicator_values"],
            strategy_name=base["strategy_name"],
            strategy_version=base["strategy_version"],
            config_hash=base["config_hash"],
        )

    @staticmethod
    def _no_cross_explanation(config: EmaRsiConfig) -> str:
        return (
            "No crossover on this candle: the fast EMA and slow EMA kept their previous "
            f"relationship. Holding. (fast={config.fast_ema_period}, slow={config.slow_ema_period})"
        )

    @staticmethod
    def _evidence(
        fast_series: list[float | None],
        slow_series: list[float | None],
        rsi_series: list[float | None],
        atr_series: list[float | None] | None = None,
    ) -> dict[str, str]:
        def fmt(value: float | None) -> str:
            return "n/a" if value is None else f"{value:.8f}"

        evidence = {
            "fast_ema": fmt(fast_series[-1]),
            "slow_ema": fmt(slow_series[-1]),
            "rsi": fmt(rsi_series[-1]),
        }
        if atr_series:
            evidence["atr"] = fmt(atr_series[-1])
        return evidence
