"""Hand-calculated backtest scenarios (roadmap Sprint 7 verification).

Candles are exact-by-construction; a scripted strategy decides at chosen
indices so every fill, fee, and PnL number is hand-checkable. Fees and
slippage are the conservative placeholder assumptions, never exchange facts.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trendbot.backtesting.assumptions import FeeAssumptions
from trendbot.backtesting.engine import END_OF_DATA, BacktestEngine
from trendbot.market_data.candles import Candle
from trendbot.strategies.base import Strategy
from trendbot.strategies.config import EmaRsiConfig
from trendbot.strategies.decisions import SignalType, StrategyDecision, StrategyPosition

START = datetime(2026, 1, 1, tzinfo=UTC)
HOURLY = timedelta(hours=1)


def candles_from(opens_closes: list[tuple[int, int]]) -> list[Candle]:
    out = []
    for index, (open_, close) in enumerate(opens_closes):
        out.append(
            Candle(
                product_id="BTC-USD",
                granularity="ONE_HOUR",
                start_time=START + index * HOURLY,
                open=Decimal(open_),
                high=Decimal(max(open_, close)) + 1,
                low=Decimal(min(open_, close)) - 1,
                close=Decimal(close),
                volume=Decimal(1),
            )
        )
    return out


class ScriptedStrategy(Strategy):
    """Decides at chosen candle indices — full control for hand math."""

    name = "scripted"
    version = "0.0.1"

    def __init__(
        self,
        actions: dict[int, str],
        *,
        record: list | None = None,
        candle_times: list | None = None,
    ) -> None:
        self._actions = actions
        self._record = record
        # The engine passes a window capped at required_history, so the
        # absolute index must come from the candle's start time, not len().
        self._index_of: dict = (
            {candle_time: index for index, candle_time in enumerate(candle_times)}
            if candle_times is not None
            else {}
        )

    def validate_config(self, config: object) -> None:
        return None

    def required_history(self, config: object) -> int:
        return 1

    def evaluate(
        self,
        candles: list[Candle],
        config: object,
        position: StrategyPosition | None = None,
    ) -> StrategyDecision:
        if self._index_of:
            index = self._index_of[candles[-1].start_time]
        else:
            index = len(candles) - 1
        signal = SignalType(self._actions.get(index, "hold"))
        if self._record is not None:
            self._record.append((index, signal))
        return StrategyDecision(
            product_id=candles[-1].product_id,
            timeframe="1h",
            candle_time=candles[-1].start_time,
            signal=signal,
            reason_code="scripted",
            explanation="",
            indicator_values={},
            strategy_name=self.name,
            strategy_version=self.version,
            config_hash="scripted",
        )


def engine(
    *,
    fee_bps: float = 0.0,
    slippage_bps: float = 0.0,
    initial_quote: Decimal = Decimal("1000"),
    position_size_quote: Decimal = Decimal("500"),
) -> BacktestEngine:
    return BacktestEngine(
        strategy=ScriptedStrategy({}),
        assumptions=FeeAssumptions(
            fee_bps=fee_bps, slippage_bps=slippage_bps
        ),
        initial_quote=initial_quote,
        position_size_quote=position_size_quote,
    )


def run_with(
    actions: dict[int, str],
    opens_closes: list[tuple[int, int]],
    *,
    record: list | None = None,
    fee_bps: float = 0.0,
    slippage_bps: float = 0.0,
) -> object:
    config = EmaRsiConfig(product_id="BTC-USD", timeframe="1h")
    candles = candles_from(opens_closes)
    scripted = ScriptedStrategy(
        actions, record=record, candle_times=[candle.start_time for candle in candles]
    )
    runner = engine(fee_bps=fee_bps, slippage_bps=slippage_bps)
    runner.strategy = scripted
    return runner.run(candles, config)


class TestHandScenarios:
    def test_losing_trade_with_fees_matches_hand_math(self):
        # BUY decided at c0 (fills c1 open 110), SELL at c1 (fills c2 open 90).
        # notional 500, fee 1% per side, slippage 0.
        # base = floor(500/110, 1e-8) = 4.54545454
        # proceeds = 409.0909086; fee_exit = 4.090909086
        # pnl = 409.0909086 - 4.090909086 - 505 = -100.0000005
        result = run_with(
            {0: "buy", 1: "sell"},
            [(100, 100), (110, 110), (90, 90), (100, 100)],
            fee_bps=100.0,
        )
        assert result.metrics.trade_count == 1
        trade = result.trades[0]
        assert trade.entry_price == Decimal("110")
        assert trade.exit_price == Decimal("90")
        assert trade.base_size == Decimal("4.54545454")
        assert trade.fee_entry == Decimal("5.0000")
        assert trade.pnl_quote == pytest.approx(Decimal("-100"), abs=Decimal("0.001"))
        fees = pytest.approx(Decimal("9.0909"), abs=Decimal("0.001"))
        assert result.metrics.total_fees_quote == fees
        assert result.metrics.net_return_pct == pytest.approx(Decimal("-10"), abs=Decimal("0.001"))
        # Fees make the net worse than the gross price move alone.
        assert result.metrics.net_return_pct < result.metrics.gross_return_pct
        assert result.metrics.max_drawdown_pct == pytest.approx(Decimal("10"), abs=Decimal("0.01"))
        # The position was sold at candle 2's open, so only candle 1 is in-market.
        assert result.metrics.exposure_pct == pytest.approx(Decimal("25"), abs=Decimal("0.01"))
        assert result.metrics.benchmark_return_pct == Decimal("0")
        assert result.metrics.win_rate_pct == pytest.approx(Decimal("0"))

    def test_winning_trade_without_fees_matches_hand_math(self):
        # BUY decided at c1 (fills c2 open 90), SELL at c2 (fills c3 open 100).
        # base = floor(500/90, 1e-8) = 5.55555555 → proceeds 555.555555 → pnl +55.555555.
        result = run_with({1: "buy", 2: "sell"}, [(100, 100), (110, 110), (90, 90), (100, 100)])
        assert result.metrics.trade_count == 1
        trade = result.trades[0]
        assert trade.entry_price == Decimal("90")
        assert trade.exit_price == Decimal("100")
        assert trade.base_size == Decimal("5.55555555")
        assert trade.pnl_quote == pytest.approx(Decimal("55.5555555"), abs=Decimal("0.001"))
        net = pytest.approx(Decimal("5.5556"), abs=Decimal("0.001"))
        assert result.metrics.net_return_pct == net
        assert result.metrics.win_rate_pct == pytest.approx(Decimal("100"))
        # Rounding dust only — the floor-to-increment leaves a sub-cent wobble.
        assert result.metrics.max_drawdown_pct == pytest.approx(Decimal("0"), abs=Decimal("0.001"))
        assert result.metrics.profit_factor is None  # wins but no losses

    def test_end_of_data_force_close_is_labeled(self):
        result = run_with({0: "buy"}, [(100, 100), (110, 110), (120, 120)])
        assert result.metrics.trade_count == 1
        assert result.trades[0].note == END_OF_DATA
        assert result.trades[0].exit_price == Decimal("120")

    def test_all_in_position_size_shrinks_to_what_cash_affords_with_fee(self):
        # Audit B-1: with a 100% fee, $1000 cash affords $500 notional +
        # $500 fee. The old min(target, cash) form demanded cash >=
        # notional + fee with notional == cash — never true — and locked
        # out every later entry forever. Shrink-to-fit enters instead.
        runner = BacktestEngine(
            strategy=ScriptedStrategy({0: "buy"}),
            assumptions=FeeAssumptions(fee_bps=10000.0),  # 100% fee: cost doubles
            initial_quote=Decimal("1000"),
            position_size_quote=Decimal("1000"),
        )
        config = EmaRsiConfig(product_id="BTC-USD", timeframe="1h")
        result = runner.run(candles_from([(100, 100), (110, 110), (120, 120)]), config)
        assert result.metrics.trade_count == 1
        assert result.trades[0].entry_notional == Decimal("500")
        assert result.metrics.skipped_entries == 0

    def test_entry_below_target_after_drawdown_still_trades_shrunk(self):
        # B-1 regression + Sprint 19 percent sizing: after losing rounds
        # cash sits below the original $500 size. The pre-B-1 code
        # permanently stopped trading here (flattering the loser); entry
        # notionals now scale with current cash (50% fraction): round 2
        # enters $321.75 (= 50% of $643.50), round 3 ~$238.90.
        result = run_with(
            {0: "buy", 1: "sell", 2: "buy", 3: "sell", 4: "buy", 5: "sell"},
            [(100, 100), (100, 100), (30, 30), (30, 30), (15, 15), (15, 15), (15, 15)],
            fee_bps=100.0,
        )
        assert result.metrics.trade_count == 3
        second = result.trades[1]
        assert second.entry_notional == pytest.approx(
            Decimal("321.75"), abs=Decimal("0.01")
        )
        third = result.trades[2]
        assert Decimal("200") < third.entry_notional < Decimal("300")
        assert result.metrics.skipped_entries == 0

    def test_skipped_entries_counted_when_cash_is_exhausted(self):
        # 100% fees drain cash to zero after one round trip; the next BUY
        # cannot enter at any size and must be counted, not dropped.
        result = run_with(
            {0: "buy", 1: "sell", 2: "buy"},
            [(100, 100), (100, 100), (100, 100), (100, 100)],
            fee_bps=10000.0,
        )
        assert result.metrics.trade_count == 1
        assert result.metrics.skipped_entries == 1


class TestDailyTimeframe:
    def test_daily_backtest_runs_on_one_day_candles(self):
        # Sprint 18 (audit D-2): 1d configs are first-class for backtests.
        daily = timedelta(days=1)
        candles = [
            Candle(
                product_id="BTC-USD",
                granularity="ONE_DAY",
                start_time=START + index * daily,
                open=Decimal(price),
                high=Decimal(price) + 1,
                low=Decimal(price) - 1,
                close=Decimal(price),
                volume=Decimal(1),
            )
            for index, price in enumerate([100, 110, 90, 100])
        ]
        scripted = ScriptedStrategy(
            {0: "buy", 1: "sell"}, candle_times=[c.start_time for c in candles]
        )
        runner = engine()
        runner.strategy = scripted
        result = runner.run(
            candles, EmaRsiConfig(product_id="BTC-USD", timeframe="1d")
        )
        assert result.metrics.trade_count == 1


class TestHonestMetrics:
    """Sprint 23 (audit E-2): CAGR/Sharpe/Sortino/Calmar, same-risk
    benchmark, trade extremes — hand-checkable pins."""

    def test_exposure_matched_benchmark_hand_math(self):
        # Price 100 → 200 (+100% fee-free). Fee-adjusted B&H at 1% fees:
        # spent 100*1.01=101, received 200*0.99=198 → +96.04%. At the
        # strategy's 50% sizing fraction the fair comparator is +48.02%.
        result = run_with({}, [(100, 100), (200, 200)], fee_bps=100.0)
        assert result.metrics.benchmark_return_pct == Decimal("100")
        assert result.metrics.benchmark_exposure_matched_pct == pytest.approx(
            Decimal("48.02"), abs=Decimal("0.01")
        )
        assert result.metrics.trade_count == 0
        assert result.metrics.worst_trade_pct is None
        assert result.metrics.best_trade_pct is None

    def test_cagr_over_two_year_daily_span(self):
        daily = timedelta(days=1)
        candles = [
            Candle(
                product_id="BTC-USD",
                granularity="ONE_DAY",
                start_time=START + index * daily,
                open=Decimal(100 if index < 730 else 200),
                high=Decimal(101 if index < 730 else 201),
                low=Decimal(99 if index < 730 else 199),
                close=Decimal(100 if index < 730 else 200),
                volume=Decimal(1),
            )
            for index in range(731)
        ]
        scripted = ScriptedStrategy(
            {0: "buy", 729: "sell"}, candle_times=[c.start_time for c in candles]
        )
        runner = engine()
        runner.strategy = scripted
        result = runner.run(
            candles, EmaRsiConfig(product_id="BTC-USD", timeframe="1d")
        )
        # +50% over 730 days ≈ +22.5% CAGR; drawdown 0 (monotone up) → Calmar None.
        assert result.metrics.cagr_pct == pytest.approx(
            Decimal("22.5"), abs=Decimal("0.5")
        )
        assert result.metrics.calmar_ratio is None
        assert result.metrics.worst_trade_pct == pytest.approx(
            Decimal("100"), abs=Decimal("0.01")
        )

    def test_flat_series_ratio_metrics_are_none_not_crashes(self):
        result = run_with({}, [(100, 100)] * 10)
        assert result.metrics.cagr_pct == Decimal("0")
        assert result.metrics.sharpe_ratio is None
        assert result.metrics.sortino_ratio is None
        assert result.metrics.calmar_ratio is None

    def test_worst_best_trade_from_losing_scenario(self):
        result = run_with(
            {0: "buy", 1: "sell"},
            [(100, 100), (110, 110), (90, 90), (100, 100)],
            fee_bps=100.0,
        )
        assert result.metrics.worst_trade_pct == pytest.approx(
            Decimal("-20"), abs=Decimal("0.01")
        )
        assert result.metrics.best_trade_pct == pytest.approx(
            Decimal("-20"), abs=Decimal("0.01")
        )


class TestLimitTouchModel:
    """Sprint 20: resting limit entries fill only on traded-through
    candles at the limit price with the maker fee; expiry is counted."""

    @staticmethod
    def run_limit(actions, opens_closes, *, expiry=3):
        candles = candles_from(opens_closes)
        runner = BacktestEngine(
            strategy=ScriptedStrategy(
                actions, candle_times=[c.start_time for c in candles]
            ),
            assumptions=FeeAssumptions(
                fee_bps=100.0,
                slippage_bps=0.0,
                fill_model="limit_touch",
                maker_fee_bps=50.0,
                limit_expiry_candles=expiry,
            ),
            initial_quote=Decimal("1000"),
            position_size_quote=Decimal("500"),
        )
        return runner.run(
            candles, EmaRsiConfig(product_id="BTC-USD", timeframe="1h")
        )

    def test_traded_through_fills_at_limit_with_maker_fee(self):
        # BUY at idx0 (close 100 → limit 100); candle 1 low 99 trades
        # through → fill at 100, maker fee 0.5% of 500 = 2.5.
        # SELL at idx1 fills market at idx2 open 100, taker fee 1% of 500 = 5.
        result = self.run_limit(
            {0: "buy", 1: "sell"}, [(100, 100), (105, 100), (100, 100)]
        )
        assert result.metrics.trade_count == 1
        trade = result.trades[0]
        assert trade.entry_price == Decimal("100")
        assert trade.exit_price == Decimal("100")
        assert trade.fee_entry == Decimal("2.5")
        assert trade.fee_exit == Decimal("5")
        assert result.metrics.maker_fills == 1
        assert result.metrics.limit_expiries == 0

    def test_exact_touch_does_not_fill_and_expires(self):
        # Candle 1 low is exactly 100 (the limit): touch ≠ through, and
        # expiry=1 cancels it after that candle.
        result = self.run_limit({0: "buy"}, [(100, 100), (101, 101)], expiry=1)
        assert result.metrics.trade_count == 0
        assert result.metrics.maker_fills == 0
        assert result.metrics.limit_expiries == 1

    def test_through_after_expiry_does_not_fill(self):
        # Expiry 1: candle 1 only touches (low 100); candle 2 trades
        # through (low 99) but the order is already gone.
        result = self.run_limit(
            {0: "buy"}, [(100, 100), (101, 101), (99, 99)], expiry=1
        )
        assert result.metrics.trade_count == 0
        assert result.metrics.limit_expiries == 1

    def test_invalid_fill_model_rejected(self):
        with pytest.raises(ValueError, match="fill model"):
            FeeAssumptions(fill_model="iceberg")
        with pytest.raises(ValueError, match="expiry"):
            FeeAssumptions(limit_expiry_candles=0)


class TestLookAhead:
    def test_decisions_before_a_future_candle_never_change(self):
        extra = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 4 * HOURLY,
            open=Decimal(500),
            high=Decimal(501),
            low=Decimal(499),
            close=Decimal(500),
            volume=Decimal(1),
        )
        record_prefix: list = []
        record_full: list = []
        run_with(
            {0: "buy", 1: "sell"},
            [(100, 100), (110, 110), (90, 90), (100, 100)],
            record=record_prefix,
        )
        # Both runs share the same prefix candles; a decision at index i uses
        # at most the last `required_history` candles, all present in both
        # runs → appending a future candle cannot change past decisions.
        runner = engine()
        prefix_candles = candles_from([(100, 100), (110, 110), (90, 90), (100, 100)])
        runner.strategy = ScriptedStrategy(
            {0: "buy", 1: "sell"},
            record=record_full,
            candle_times=[c.start_time for c in [*prefix_candles, extra]],
        )
        runner.run([*prefix_candles, extra], EmaRsiConfig(product_id="BTC-USD", timeframe="1h"))
        assert record_prefix == record_full[: len(record_prefix)]

    def test_same_inputs_produce_identical_results(self):
        candles = candles_from([(100, 100), (110, 105), (95, 100), (105, 110), (100, 100)])
        config = EmaRsiConfig(product_id="BTC-USD", timeframe="1h")
        results = []
        for _ in range(3):
            runner = engine(fee_bps=100.0)
            runner.strategy = ScriptedStrategy({0: "buy", 2: "sell"})
            results.append(runner.run(candles, config))
        assert results[0] == results[1] == results[2]
