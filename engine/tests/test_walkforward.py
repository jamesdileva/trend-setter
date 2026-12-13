"""Walk-forward evaluation tests (Sprint 26, audit E-2 remainder)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trendbot.backtesting.walkforward import (
    WalkForwardCandidate,
    fold_bounds,
    run_walk_forward,
)
from trendbot.market_data.candles import Candle
from trendbot.strategies.config import EmaRsiConfig
from trendbot.strategies.registry import get_strategy

START = datetime(2026, 1, 1, tzinfo=UTC)
HOURLY = timedelta(hours=1)


def pattern_candles(count: int = 400) -> list[Candle]:
    """Flat 60s, dip+jump at 49/50 (RSI spikes ~97), decline to 55, then flat 100.

    The ceiling-99 candidate buys the jump and loses on the decline; the
    ceiling-70 candidate (RSI blocked) stays flat — deterministic train
    scores for the selection pin.
    """
    closes = [Decimal(60)] * 49 + [Decimal(55), Decimal(200)]
    closes += [Decimal(v) for v in (180, 160, 140, 120, 100, 90, 80, 70, 60, 55)]
    closes += [Decimal(100)] * (count - len(closes))
    return [
        Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + i * HOURLY,
            open=c,
            high=c + 1,
            low=c - 1,
            close=c,
            volume=Decimal(1),
        )
        for i, c in enumerate(closes[:count])
    ]


def config(ceil: float) -> EmaRsiConfig:
    return EmaRsiConfig(
        product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=ceil
    )


class TestFoldBounds:
    def test_anchored_bounds(self):
        assert fold_bounds(1000, 4, 0.4) == [
            (400, 550),
            (550, 700),
            (700, 850),
            (850, 1000),
        ]

    def test_single_fold(self):
        assert fold_bounds(100, 1, 0.5) == [(50, 100)]

    def test_guards(self):
        with pytest.raises(ValueError, match="at least one fold"):
            fold_bounds(1000, 0)
        with pytest.raises(ValueError, match="train fraction"):
            fold_bounds(1000, 4, 1.5)
        with pytest.raises(ValueError, match="at least 50 candles"):
            fold_bounds(20, 4)


class TestRunWalkForward:
    def test_selection_picks_train_best_candidate(self):
        candidates = [
            WalkForwardCandidate("ceil99", config(99.0)),
            WalkForwardCandidate("ceil70", config(70.0)),
        ]
        result = run_walk_forward(
            pattern_candles(),
            candidates,
            strategy=get_strategy("ema_rsi_baseline"),
            n_folds=2,
            train_fraction=0.4,
        )
        assert len(result["folds"]) == 2
        first = result["folds"][0]
        # The jump's RSI (~97) blocks ceil70 at the cross; its recent-cross
        # recovery buys a few bars later and loses less than ceil99's
        # full decline → train-best is ceil70 (both negative here).
        assert first["selected"] == "ceil70"
        ceil99_net = Decimal(first["candidates"]["ceil99"]["train_net_return_pct"])
        ceil70_net = Decimal(first["candidates"]["ceil70"]["train_net_return_pct"])
        assert ceil99_net < ceil70_net < 0

    def test_single_candidate_aggregates_compound_fold_returns(self):
        candidates = [WalkForwardCandidate("only", config(99.0))]
        result = run_walk_forward(
            pattern_candles(),
            candidates,
            strategy=get_strategy("ema_rsi_baseline"),
            n_folds=2,
        )
        selected = result["selected"]
        assert selected["labels"] == ["only", "only"]
        # Compounding identity: aggregate == product of fold returns - 1.
        growth = Decimal(1)
        for fold in result["folds"]:
            growth *= Decimal(1) + Decimal(fold["selected_fold_return_pct"]) / 100
        assert Decimal(selected["compounded_return_pct"]) == pytest.approx(
            (growth - 1) * 100, abs=Decimal("0.000001")
        )
        cand = result["candidates"]["only"]
        assert cand["compounded_return_pct"] == selected["compounded_return_pct"]
        assert cand["fold_return_pcts"] == [
            f["selected_fold_return_pct"] for f in result["folds"]
        ]

    def test_no_candidates_rejected(self):
        with pytest.raises(ValueError, match="at least one candidate"):
            run_walk_forward(
                pattern_candles(), [], strategy=get_strategy("ema_rsi_baseline")
            )
