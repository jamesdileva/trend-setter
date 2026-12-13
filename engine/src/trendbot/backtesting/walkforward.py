"""Anchored walk-forward evaluation (Sprint 26, audit E-2 remainder).

A single in-sample/out-of-sample split can flatter one lucky regime.
Walk-forward instead rolls an expanding training window forward: for
each fold, every candidate is scored on the training segment, the best
on train is *selected*, and only its next-segment (out-of-sample)
result counts toward the headline aggregate — the honest estimate of
"pick settings on the past, trade them next."

Fold returns are measured from prefix-run equity curves (each prefix
run force-closes at its end, so boundary positions liquidate at fold
edges — a documented approximation, consistent across candidates).

All numbers are returned as strings/ints in plain dicts for direct
JSON serialization by future API/UI work.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from trendbot.backtesting.assumptions import FeeAssumptions
from trendbot.backtesting.engine import BacktestEngine, TradeRecord
from trendbot.market_data.candles import Candle
from trendbot.strategies.base import Strategy
from trendbot.strategies.config import StrategyConfig


@dataclass(frozen=True)
class WalkForwardCandidate:
    """One labeled configuration competing in each fold's training round."""

    label: str
    config: StrategyConfig


def fold_bounds(
    n_candles: int, n_folds: int = 4, train_fraction: float = 0.4
) -> list[tuple[int, int]]:
    """Anchored (expanding-train) test segments as ``[start, end)`` slices.

    The first segment starts after ``train_fraction`` of the series; the
    remainder is split into ``n_folds`` near-equal test segments.
    """
    if n_folds < 1:
        raise ValueError("Walk-forward needs at least one fold.")
    if not 0.0 < train_fraction < 1.0:
        raise ValueError("Walk-forward train fraction must be between 0 and 1.")
    if n_candles < 50:
        raise ValueError(
            "Walk-forward needs at least 50 candles; "
            f"got {n_candles}. Import more history first."
        )
    first_test = int(n_candles * train_fraction)
    if first_test < 10 or n_candles - first_test < n_folds:
        raise ValueError(
            "Walk-forward needs more candles for this many folds; "
            "reduce the fold count or import more history."
        )
    remaining = n_candles - first_test
    step = -(-remaining // n_folds)  # ceil
    bounds: list[tuple[int, int]] = []
    start = first_test
    while start < n_candles:
        end = min(start + step, n_candles)
        bounds.append((start, end))
        start = end
    return bounds


def _fold_drawdown_pct(
    curve: Sequence[tuple[datetime, Decimal]], start: int, end: int
) -> Decimal:
    """Peak-to-trough drawdown within equity-curve slice [start-1, end)."""
    lo = max(0, start - 1)
    peak = curve[lo][1] if lo < len(curve) else Decimal(0)
    worst = Decimal(0)
    for _, equity in curve[lo:end]:
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * Decimal(100))
    return worst


def _compound(returns: list[Decimal]) -> Decimal:
    """Compounded return pct from per-fold fractional returns."""
    growth = Decimal(1)
    for r in returns:
        growth *= Decimal(1) + r
    return (growth - Decimal(1)) * Decimal(100)


def _profit_factor(trades: list[TradeRecord]) -> str | None:
    wins = sum((t.pnl_quote for t in trades if t.pnl_quote > 0), start=Decimal(0))
    losses = abs(sum((t.pnl_quote for t in trades if t.pnl_quote <= 0), start=Decimal(0)))
    if losses == 0:
        return None
    return str(wins / losses)


def run_walk_forward(
    candles: list[Candle],
    candidates: list[WalkForwardCandidate],
    *,
    strategy: Strategy,
    assumptions: FeeAssumptions | None = None,
    initial_quote: Decimal = Decimal(1000),
    position_size_quote: Decimal = Decimal(500),
    n_folds: int = 4,
    train_fraction: float = 0.4,
) -> dict[str, object]:
    """Run anchored walk-forward selection over ``candidates``.

    Per fold: score each candidate by train-segment net return, select
    the best (ties: lower fold drawdown, then candidate order), and
    record its out-of-sample fold return from the prefix run's equity
    curve. Aggregates compound the selected sequence and, for
    comparison, each fixed candidate across all folds.
    """
    if not candidates:
        raise ValueError("Walk-forward needs at least one candidate configuration.")
    assumptions = assumptions or FeeAssumptions()
    bounds = fold_bounds(len(candles), n_folds, train_fraction)

    def make_engine() -> BacktestEngine:
        return BacktestEngine(
            strategy=strategy,
            assumptions=assumptions,
            initial_quote=initial_quote,
            position_size_quote=position_size_quote,
        )

    folds: list[dict[str, object]] = []
    candidate_returns: dict[str, list[Decimal]] = {c.label: [] for c in candidates}
    selected_returns: list[Decimal] = []
    selected_labels: list[str] = []
    pooled_trades: list[TradeRecord] = []

    for fold_index, (test_start, test_end) in enumerate(bounds):
        boundary_time = candles[test_start].start_time
        per_candidate: dict[str, dict[str, object]] = {}
        scored: list[tuple[WalkForwardCandidate, Decimal, Decimal]] = []
        for candidate in candidates:
            train_result = make_engine().run(candles[:test_start], candidate.config)
            prefix_result = make_engine().run(candles[:test_end], candidate.config)
            eq_start = prefix_result.equity_curve[test_start - 1][1]
            eq_end = prefix_result.equity_curve[test_end - 1][1]
            fold_return = (
                eq_end / eq_start - Decimal(1) if eq_start > 0 else Decimal(0)
            )
            fold_dd = _fold_drawdown_pct(
                prefix_result.equity_curve, test_start, test_end
            )
            fold_trades = [
                t for t in prefix_result.trades if t.exit_time >= boundary_time
            ]
            candidate_returns[candidate.label].append(fold_return)
            per_candidate[candidate.label] = {
                "train_net_return_pct": str(train_result.metrics.net_return_pct),
                "fold_return_pct": str(fold_return * Decimal(100)),
                "fold_max_drawdown_pct": str(fold_dd),
                "fold_trade_count": len(fold_trades),
                "_trades": fold_trades,
                "_train_net": train_result.metrics.net_return_pct,
                "_fold_dd": fold_dd,
            }
            scored.append((candidate, train_result.metrics.net_return_pct, fold_dd))
        selected, _, _ = max(scored, key=lambda item: (item[1], -item[2]))
        selected_info = per_candidate[selected.label]
        selected_trades_fold = selected_info.pop("_trades")  # type: ignore[assignment]
        for info in per_candidate.values():
            info.pop("_trades", None)
            info.pop("_train_net", None)
            info.pop("_fold_dd", None)
        selected_returns.append(
            Decimal(str(selected_info["fold_return_pct"])) / Decimal(100)
        )
        selected_labels.append(selected.label)
        pooled_trades.extend(selected_trades_fold)  # type: ignore[arg-type]
        folds.append(
            {
                "fold": fold_index + 1,
                "train_end": boundary_time.isoformat(),
                "test_end": candles[test_end - 1].start_time.isoformat(),
                "selected": selected.label,
                "selected_fold_return_pct": selected_info["fold_return_pct"],
                "candidates": per_candidate,
            }
        )

    return {
        "folds": folds,
        "selected": {
            "labels": selected_labels,
            "compounded_return_pct": str(_compound(selected_returns)),
            "profitable_folds": sum(1 for r in selected_returns if r > 0),
            "fold_count": len(bounds),
            "trade_count": len(pooled_trades),
            "profit_factor": _profit_factor(pooled_trades),
        },
        "candidates": {
            label: {
                "compounded_return_pct": str(_compound(returns)),
                "fold_return_pcts": [str(r * Decimal(100)) for r in returns],
                "profitable_folds": sum(1 for r in returns if r > 0),
            }
            for label, returns in candidate_returns.items()
        },
    }
