"""Backtest service: run a labeled simulation over stored candles (Sprint 7).

Orchestrates candle loading, the backtest engine, the out-of-sample
split, and persistence. Every result is explicitly labeled a historical
simulation with its assumptions and limitations.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from trendbot.backtesting.assumptions import FeeAssumptions
from trendbot.backtesting.engine import BacktestEngine
from trendbot.backtesting.results import split_in_sample_out_of_sample
from trendbot.database.repositories import (
    BacktestRepository,
    CandleRepository,
    StrategyConfigRepository,
)
from trendbot.database.session import Database
from trendbot.market_data.granularity import granularity_for_timeframe
from trendbot.strategies.config import STRATEGY_NAME, StrategyConfig
from trendbot.strategies.registry import get_strategy

SIMULATION_WARNING = (
    "HISTORICAL SIMULATION — not paper trading, not live. Fills are "
    "next-open only with placeholder fee/slippage assumptions; intrabar "
    "sequencing cannot be modeled from candles. Backtests are estimates, "
    "not guarantees."
)


def evidence_note(trade_count: int) -> dict[str, object]:
    """How much weight a backtest result can bear, by trade count (E-2).

    A result resting on a handful of trades is mostly noise; say so in
    the payload instead of letting a large net-return number speak alone.
    """
    if trade_count >= 30:
        level, message = (
            "solid sample",
            f"Based on {trade_count} trades — a meaningful sample, still not a guarantee.",
        )
    elif trade_count >= 10:
        level, message = (
            "small sample",
            f"Based on only {trade_count} trades — treat as indicative, not conclusive.",
        )
    elif trade_count >= 3:
        level, message = (
            "weak evidence",
            f"Based on only {trade_count} trades — weak evidence; a few lucky "
            "trades can dominate this result.",
        )
    else:
        level, message = (
            "too few trades to judge",
            f"Based on {trade_count} trade(s) — too few trades to judge this strategy.",
        )
    return {"trade_count": trade_count, "level": level, "message": message}


class InsufficientDataError(RuntimeError):
    """Raised when the stored candle range cannot support a backtest."""


def run_backtest_over_store(
    database: Database,
    *,
    product_id: str,
    timeframe: str,
    start: datetime | None = None,
    end: datetime | None = None,
    config: StrategyConfig,
    assumptions: FeeAssumptions | None = None,
    initial_quote: Decimal = Decimal("1000"),
    position_size_quote: Decimal = Decimal("500"),
    in_sample_fraction: float = 0.7,
    strategy_name: str = STRATEGY_NAME,
    persist: bool = True,
) -> dict[str, object]:
    """Run one simulation over the stored candle range.

    ``persist=False`` (used by comparison sweeps) skips the backtest_runs
    table so a multi-run sweep does not flood the runs history.
    """
    config.require_valid()
    assumptions = assumptions or FeeAssumptions()
    strategy = get_strategy(strategy_name)
    granularity = granularity_for_timeframe(timeframe)

    candle_repo = CandleRepository(database)
    end = end or datetime.now(UTC)
    start = start or (end - timedelta(days=30))
    # Request dates may be plain ISO dates; treat them as UTC midnight.
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    candles = candle_repo.get_range(product_id, granularity, start, end)

    required = strategy.required_history(config) + 2
    if len(candles) < required:
        raise InsufficientDataError(
            f"Only {len(candles)} stored candles for {product_id} at {timeframe}; "
            f"a backtest needs at least {required}. Import more history first."
        )

    engine = BacktestEngine(
        strategy=strategy,
        assumptions=assumptions,
        initial_quote=initial_quote,
        position_size_quote=position_size_quote,
    )
    result = engine.run(candles, config)

    in_sample, out_of_sample = split_in_sample_out_of_sample(
        candles, in_sample_fraction=in_sample_fraction
    )
    in_result = engine.run(in_sample, config)
    out_result = engine.run(out_of_sample, config)

    repo = BacktestRepository(database)
    run_id: int | None = None
    config_row = None
    if persist:
        config_row = StrategyConfigRepository(database).get_or_create(
            name=strategy_name, config_json=config.to_dict(), config_hash=config.config_hash()
        )
        run_id = repo.record_run(
        strategy_config_id=config_row.id,
        product_id=product_id,
        timeframe=timeframe,
        start_time=result.candles_from,
        end_time=result.candles_to,
        assumptions=assumptions.as_dict(),
        metrics={
            "net_return_pct": str(result.metrics.net_return_pct),
            "gross_return_pct": str(result.metrics.gross_return_pct),
            "max_drawdown_pct": str(result.metrics.max_drawdown_pct),
            "trade_count": result.metrics.trade_count,
            "win_rate_pct": (
                None if result.metrics.win_rate_pct is None else str(result.metrics.win_rate_pct)
            ),
            "in_sample_net_return_pct": str(in_result.metrics.net_return_pct),
            "out_of_sample_net_return_pct": str(out_result.metrics.net_return_pct),
            "in_sample_trades": in_result.metrics.trade_count,
            "out_of_sample_trades": out_result.metrics.trade_count,
            "in_sample_fraction": in_sample_fraction,
            "cagr_pct": (
                None if result.metrics.cagr_pct is None else str(result.metrics.cagr_pct)
            ),
            "sharpe_ratio": (
                None
                if result.metrics.sharpe_ratio is None
                else str(result.metrics.sharpe_ratio)
            ),
            "sortino_ratio": (
                None
                if result.metrics.sortino_ratio is None
                else str(result.metrics.sortino_ratio)
            ),
            "calmar_ratio": (
                None
                if result.metrics.calmar_ratio is None
                else str(result.metrics.calmar_ratio)
            ),
            "benchmark_return_pct": str(result.metrics.benchmark_return_pct),
            "benchmark_exposure_matched_pct": str(
                result.metrics.benchmark_exposure_matched_pct
            ),
            "worst_trade_pct": (
                None
                if result.metrics.worst_trade_pct is None
                else str(result.metrics.worst_trade_pct)
            ),
            "best_trade_pct": (
                None
                if result.metrics.best_trade_pct is None
                else str(result.metrics.best_trade_pct)
            ),
        },
    )
    if persist and run_id is not None:
        for trade in result.trades:
            repo.record_trade(run_id, trade)

    return {
        "status": "simulation_complete",
        "warning": SIMULATION_WARNING,
        "run_id": run_id,
        "product_id": product_id,
        "timeframe": timeframe,
        "config_hash": config.config_hash(),
        "assumptions": assumptions.as_dict(),
        "result": result.summary_dict(),
        "evidence": evidence_note(result.metrics.trade_count),
        "out_of_sample": {
            "in_sample_fraction": in_sample_fraction,
            "in_sample": {
                "candles": len(in_sample),
                "net_return_pct": str(in_result.metrics.net_return_pct),
                "trade_count": in_result.metrics.trade_count,
            },
            "out_of_sample": {
                "candles": len(out_of_sample),
                "net_return_pct": str(out_result.metrics.net_return_pct),
                "trade_count": out_result.metrics.trade_count,
            },
            "evidence": evidence_note(out_result.metrics.trade_count),
        },
    }
