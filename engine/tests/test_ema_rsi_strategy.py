"""Baseline strategy scenario tests with exact hand-constructed candles (Sprint 6).

Every scenario is constructed so the indicator relationships at the last
candle are mathematically certain (flat series keep EMAs exactly at the
constant), giving deterministic BUY/SELL/HOLD outcomes without approximation.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trendbot.market_data.candles import Candle
from trendbot.strategies.config import EmaRsiConfig, StrategyConfigError
from trendbot.strategies.decisions import SignalType, StrategyPosition
from trendbot.strategies.ema_rsi import EmaRsiStrategy, detect_crossover
from trendbot.strategies.registry import available_strategies, get_strategy

HOURLY = timedelta(hours=1)
START = datetime(2026, 1, 1, tzinfo=UTC)


def flat_then(*tail: float, base: float = 60.0, count: int = 49) -> list[Candle]:
    """`count` closes at `base`, then the tail closes, hourly from START."""
    closes = [Decimal(base)] * count + [Decimal(value) for value in tail]
    return [
        Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + index * HOURLY,
            open=close,
            high=close + Decimal(1),
            low=close - Decimal(1),
            close=close,
            volume=Decimal("1"),
        )
        for index, close in enumerate(closes)
    ]


def config(**overrides) -> EmaRsiConfig:
    values: dict[str, object] = {
        "product_id": "BTC-USD",
        "timeframe": "1h",
        "rsi_entry_ceiling": 97.0,  #BUY scenario: RSI computes to ≈96.9 after the jump
    }
    values.update(overrides)
    return EmaRsiConfig(**values)


class TestCrossoverDetection:
    def test_bullish_cross_requires_an_exact_transition(self):
        fast = [1.0, 1.0, 3.0]
        slow = [2.0, 2.0, 2.0]
        assert detect_crossover(fast, slow) == "bullish"

    def test_already_above_is_not_a_cross(self):
        assert detect_crossover([3.0, 3.0, 3.5], [2.0, 2.0, 2.0]) is None
        assert detect_crossover([3.0, 4.0, 3.5], [2.0, 2.0, 2.0]) is None

    def test_bearish_cross(self):
        assert detect_crossover([3.0, 3.0, 1.0], [2.0, 2.0, 2.0]) == "bearish"

    def test_warmup_nones_at_t_minus_one_prevent_a_cross(self):
        assert detect_crossover([None, None, 3.0], [None, None, 2.0]) is None


class TestScenarios:
    def test_bullish_crossover_with_rsi_below_ceiling_buys(self):
        # 49 candles at 60 (EMAs exactly 60), one drop to 55, then a jump to
        # 200: the fast EMA crosses above the slow EMA exactly on the last
        # candle, and RSI computes to ≈96.9 — below the 97 ceiling.
        decision = EmaRsiStrategy().evaluate(flat_then(55.0, 200.0), config())
        assert decision.signal == SignalType.BUY
        assert decision.reason_code == "bullish_crossover_rsi_ok"
        assert decision.candle_time == START + 50 * HOURLY
        assert decision.config_hash == config().config_hash()
        assert decision.strategy_name == "ema_rsi_baseline"

    def test_bullish_crossover_blocked_by_rsi_ceiling(self):
        decision = EmaRsiStrategy().evaluate(
            flat_then(55.0, 200.0), config(rsi_entry_ceiling=70.0)
        )
        assert decision.signal == SignalType.HOLD
        assert decision.reason_code == "bullish_crossover_rsi_blocked"
        assert "96.9" in decision.explanation or "96" in decision.explanation

    def test_bearish_crossover_sells_without_rsi_condition(self):
        # Drop then deeper drop: fast crosses below slow exactly on the last
        # candle; exits never consult the RSI filter.
        decision = EmaRsiStrategy().evaluate(flat_then(65.0, 50.0), config())
        assert decision.signal == SignalType.SELL
        assert decision.reason_code == "bearish_crossover"

    def test_bearish_cross_while_long_is_an_exit(self):
        decision = EmaRsiStrategy().evaluate(
            flat_then(65.0, 50.0),
            config(),
            position=StrategyPosition(side="long", size=Decimal("1")),
        )
        assert decision.signal == SignalType.SELL
        assert decision.reason_code == "bearish_crossover_exit"

    def test_no_crossover_holds(self):
        # Continued decline: fast already below slow at t-1 and t — no transition.
        decision = EmaRsiStrategy().evaluate(flat_then(55.0, 53.0), config())
        assert decision.signal == SignalType.HOLD
        assert decision.reason_code == "no_crossover"

    def test_sustained_uptrend_does_not_re_buy_every_candle(self):
        # Long flat run, one jump (cross happens), then continued rises.
        # With the classic exact-candle-only policy (window=1) there is no
        # new transition after the cross candle → HOLD. (The fixture
        # previously duplicated a timestamp; the contiguous-window data_gap
        # guard now rightly rejects that shape.)
        closes = flat_then(55.0, 200.0) + [
            Candle(
                product_id="BTC-USD",
                granularity="ONE_HOUR",
                start_time=START + (51 + index) * HOURLY,
                open=Decimal(200 + index + 1),
                high=Decimal(201 + index + 1),
                low=Decimal(199 + index + 1),
                close=Decimal(200 + index + 1),
                volume=Decimal("1"),
            )
            for index in range(3)
        ]
        decision = EmaRsiStrategy().evaluate(closes, config(entry_window_candles=1))
        assert decision.signal == SignalType.HOLD
        assert decision.reason_code in ("no_crossover", "bullish_crossover_rsi_blocked")

    def test_insufficient_history_returns_an_explicit_hold(self):
        decision = EmaRsiStrategy().evaluate(flat_then(55.0, 200.0)[:40], config())
        assert decision.signal == SignalType.HOLD
        assert decision.reason_code == "insufficient_history"
        assert "history" in decision.explanation

    def test_duplicate_entry_while_long_becomes_hold(self):
        decision = EmaRsiStrategy().evaluate(
            flat_then(55.0, 200.0),
            config(),
            position=StrategyPosition(side="long", size=Decimal("0.5")),
        )
        assert decision.signal == SignalType.HOLD
        assert decision.reason_code == "already_in_position"

    def test_rsi_exit_floor_fires_while_long_without_a_crossover(self):
        decision = EmaRsiStrategy().evaluate(
            flat_then(55.0, 53.0),
            config(rsi_exit_floor=30.0),
            position=StrategyPosition(side="long", size=Decimal("0.5")),
        )
        assert decision.signal == SignalType.SELL
        assert decision.reason_code == "rsi_exit_floor"

    def test_rsi_exit_floor_does_not_fire_when_flat(self):
        decision = EmaRsiStrategy().evaluate(flat_then(55.0, 53.0), config(rsi_exit_floor=30.0))
        assert decision.signal == SignalType.HOLD
        assert decision.reason_code == "no_crossover"

    def test_incomplete_candles_are_rejected(self):
        candles = flat_then(55.0, 200.0)
        intruder = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 99 * HOURLY,
            open=Decimal(100),
            high=Decimal(101),
            low=Decimal(99),
            close=Decimal(100),
            volume=Decimal(1),
            is_complete=False,
        )
        with pytest.raises(ValueError):
            EmaRsiStrategy().evaluate([*candles, intruder], config())

    def test_empty_input_is_rejected(self):
        with pytest.raises(ValueError):
            EmaRsiStrategy().evaluate([], config())

    def test_deterministic_repeated_evaluation(self):
        candles = flat_then(55.0, 200.0)
        first = EmaRsiStrategy().evaluate(candles, config())
        second = EmaRsiStrategy().evaluate(candles, config())
        assert first == second


class TestConfigHash:
    def test_identical_configs_share_the_hash(self):
        assert config().config_hash() == config().config_hash()

    def test_changing_a_parameter_changes_the_hash(self):
        assert config().config_hash() != config(rsi_entry_ceiling=90.0).config_hash()
        assert config().config_hash() != config(product_id="ETH-USD").config_hash()

    def test_exit_floor_changes_the_hash(self):
        assert config().config_hash() != config(rsi_exit_floor=30.0).config_hash()


class TestConfigValidation:
    def test_exit_floor_must_be_in_range(self):
        with pytest.raises(StrategyConfigError):
            config(rsi_exit_floor=150.0).require_valid()
        with pytest.raises(StrategyConfigError):
            config(rsi_exit_floor=-1.0).require_valid()

    def test_exit_floor_none_is_valid(self):
        config(rsi_exit_floor=None).require_valid()

    def test_invalid_config_rejects_evaluation(self):
        broken = EmaRsiConfig(
            product_id="BTC-USD",
            timeframe="1h",
            fast_ema_period=50,
            slow_ema_period=20,
        )
        with pytest.raises(StrategyConfigError):
            EmaRsiStrategy().evaluate(flat_then(55.0, 200.0), broken)


class TestRegistry:
    def test_baseline_is_registered(self):
        assert "ema_rsi_baseline" in available_strategies()
        assert isinstance(get_strategy("ema_rsi_baseline"), EmaRsiStrategy)

    def test_unknown_strategy_error_is_plain_language(self):
        with pytest.raises(KeyError) as excinfo:
            get_strategy("moon_launcher")
        assert "not registered" in str(excinfo.value)
        assert "ema_rsi_baseline" in str(excinfo.value)


class TestAuditSprint17:
    """Sprint 17 correctness pins: warm-up window (S-2), recent-cross
    entry recovery (S-3), contiguous-window refusal (D-1)."""

    def test_warmup_history_is_five_times_the_slow_period(self):
        strategy = EmaRsiStrategy()
        assert strategy.required_history(config()) == 51
        assert strategy.warmup_history(config()) == 250  # 5 * slow(50)

    def test_slow_ema_matches_reference_full_history_ema(self):
        # The strategy must compute indicators over the WHOLE provided
        # window (callers pass the 250-candle warm-up), not a minimal
        # 51-candle slice where EMA(50) degenerates to the SMA seed.
        import math

        closes = [
            Decimal(str(round(100 + 15 * math.sin(i / 6) + i * 0.02, 4)))
            for i in range(300)
        ]
        candles = [
            Candle(
                product_id="BTC-USD",
                granularity="ONE_HOUR",
                start_time=START + i * HOURLY,
                open=c,
                high=c + 1,
                low=c - 1,
                close=c,
                volume=Decimal("1"),
            )
            for i, c in enumerate(closes)
        ]
        # Independent reference: textbook recursive EMA over the full series.
        k = 2.0 / 51
        reference = sum(float(c) for c in closes[:50]) / 50
        for c in closes[50:]:
            reference = (float(c) - reference) * k + reference
        decision = EmaRsiStrategy().evaluate(candles, config())
        assert abs(float(decision.indicator_values["slow_ema"]) - reference) < 1e-6

    def test_recent_cross_window_recovers_a_missed_entry(self):
        import math

        from trendbot.strategies.indicators.ema import ema
        from trendbot.strategies.indicators.rsi import rsi

        closes = [
            Decimal(str(round(100 + 15 * math.sin(i / 6) + i * 0.02, 4)))
            for i in range(300)
        ]
        candles = [
            Candle(
                product_id="BTC-USD",
                granularity="ONE_HOUR",
                start_time=START + i * HOURLY,
                open=c,
                high=c + 1,
                low=c - 1,
                close=c,
                volume=Decimal("1"),
            )
            for i, c in enumerate(closes)
        ]
        fast = ema(closes, 20)
        slow = ema(closes, 50)
        rsi_series = rsi(closes, 14)
        cross_index = next(
            i
            for i in range(51, 290)
            if fast[i - 1] is not None
            and slow[i - 1] is not None
            and fast[i - 1] <= slow[i - 1]
            and fast[i] > slow[i]
            and fast[i + 2] > slow[i + 2]
            and rsi_series[i + 2] is not None
            and rsi_series[i + 2] < 97.0
        )
        # Evaluate two candles after the cross (the cross candle itself was
        # never evaluated — app off): default window=4 recovers the entry.
        decision = EmaRsiStrategy().evaluate(
            candles[: cross_index + 3], config()  # ceiling 97, window 4
        )
        assert decision.signal == SignalType.BUY
        assert decision.reason_code == "bullish_crossover_recent_rsi_ok"
        # Classic exact-bar policy on the same window stays flat.
        classic = EmaRsiStrategy().evaluate(
            candles[: cross_index + 3], config(entry_window_candles=1)
        )
        assert classic.signal == SignalType.HOLD
        assert classic.reason_code == "no_crossover"

    def test_data_gap_holds_instead_of_deciding(self):
        candles = flat_then(55.0, 200.0, count=60)
        holed = candles[:25] + candles[26:]  # one missing hour inside the window
        decision = EmaRsiStrategy().evaluate(holed, config())
        assert decision.signal == SignalType.HOLD
        assert decision.reason_code == "data_gap"

    def test_hole_with_long_suffix_evaluates_on_suffix(self):
        # Sprint 29: a hole deep in the window no longer blocks decisions
        # when the post-gap suffix meets required_history — the decision
        # equals evaluating the suffix alone.
        candles = flat_then(55.0, 200.0, count=200)
        holed = candles[:10] + candles[11:]
        decision = EmaRsiStrategy().evaluate(holed, config())
        assert decision.reason_code != "data_gap"
        suffix_decision = EmaRsiStrategy().evaluate(candles[11:], config())
        assert decision == suffix_decision

    def test_entry_window_validation_and_hash(self):
        with pytest.raises(StrategyConfigError):
            config(entry_window_candles=0).require_valid()
        with pytest.raises(StrategyConfigError):
            config(entry_window_candles=21).require_valid()
        assert config(entry_window_candles=1).config_hash() != config(
            entry_window_candles=4
        ).config_hash()


class TestAtrStop:
    """Sprint 19 ATR protective stop: fires only when enabled, long, with
    a known entry price, and close below entry - k*ATR."""

    @staticmethod
    def flat_series(last_close: float, count: int = 60) -> list[Candle]:
        closes = [Decimal(100)] * count + [Decimal(str(last_close))]
        return [
            Candle(
                product_id="BTC-USD",
                granularity="ONE_HOUR",
                start_time=START + i * HOURLY,
                open=c,
                high=c + 4,
                low=c - 4,
                close=c,
                volume=Decimal("1"),
            )
            for i, c in enumerate(closes)
        ]

    def test_atr_stop_fires_below_stop_level(self):
        # ATR(14) ≈ 8-9 on this series; entry 100, k=2 → stop ≈ 82-84.
        # Close 80 breaks it → protective exit wins over crossover logic.
        decision = EmaRsiStrategy().evaluate(
            self.flat_series(80),
            config(stop_atr_multiple=2.0),
            position=StrategyPosition(
                side="long", size=Decimal("1"), entry_price=Decimal(100)
            ),
        )
        assert decision.signal == SignalType.SELL
        assert decision.reason_code == "atr_stop_exit"
        assert "atr" in decision.indicator_values

    def test_no_stop_without_entry_price(self):
        decision = EmaRsiStrategy().evaluate(
            self.flat_series(80),
            config(stop_atr_multiple=2.0),
            position=StrategyPosition(side="long", size=Decimal("1")),
        )
        assert decision.reason_code != "atr_stop_exit"

    def test_no_stop_when_disabled(self):
        decision = EmaRsiStrategy().evaluate(
            self.flat_series(80),
            config(stop_atr_multiple=None),
            position=StrategyPosition(
                side="long", size=Decimal("1"), entry_price=Decimal(100)
            ),
        )
        assert decision.reason_code != "atr_stop_exit"

    def test_no_stop_while_close_above_level(self):
        decision = EmaRsiStrategy().evaluate(
            self.flat_series(95),
            config(stop_atr_multiple=2.0),
            position=StrategyPosition(
                side="long", size=Decimal("1"), entry_price=Decimal(100)
            ),
        )
        assert decision.reason_code != "atr_stop_exit"
