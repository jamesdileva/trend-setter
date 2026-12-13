"""The backtesting engine: candle-level replay with conservative fills.

Candle-resolution assumptions (architecture.md §11, documented on every
result):

- a decision made on candle *t*'s close executes at candle *t+1*'s open,
  adjusted by the assumed slippage — the decision window ends at *t*, so
  no future candle value can leak into a decision;
- there is no intrabar sequencing: fills happen at next-open only;
- fees are charged on entry and exit, in quote currency;
- base sizes round down to the product increment;
- an open position at end-of-data is force-closed at the final close
  (labeled) so every run ends fully in cash.

All arithmetic uses Decimal; results are deterministic.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import TypedDict

from trendbot.backtesting.assumptions import FILL_MODEL_LIMIT_TOUCH, FeeAssumptions
from trendbot.market_data.candles import Candle
from trendbot.market_data.granularity import granularity_for_timeframe, granularity_seconds
from trendbot.strategies.base import Strategy
from trendbot.strategies.config import StrategyConfig
from trendbot.strategies.decisions import FLAT_POSITION, SignalType, StrategyPosition

END_OF_DATA = "end_of_data"


class _OpenEntry(TypedDict):
    """The in-flight simulated position awaiting its exit fill."""

    time: datetime
    price: Decimal
    notional: Decimal
    fee: Decimal


class _RestingLimit(TypedDict):
    """A resting limit entry awaiting a traded-through candle (Sprint 20)."""

    price: Decimal
    created: int
    expiry: int


@dataclass(frozen=True)
class TradeRecord:
    """One completed round trip in the simulated ledger."""

    entry_time: datetime
    exit_time: datetime
    entry_price: Decimal
    exit_price: Decimal
    base_size: Decimal
    entry_notional: Decimal
    fee_entry: Decimal
    fee_exit: Decimal
    pnl_quote: Decimal
    pnl_pct: Decimal
    note: str = ""


@dataclass(frozen=True)
class BacktestMetrics:
    net_return_pct: Decimal
    gross_return_pct: Decimal
    max_drawdown_pct: Decimal
    trade_count: int
    win_rate_pct: Decimal | None
    avg_win_quote: Decimal | None
    avg_loss_quote: Decimal | None
    profit_factor: Decimal | None
    exposure_pct: Decimal
    total_fees_quote: Decimal
    benchmark_return_pct: Decimal
    start: datetime
    end: datetime
    # BUY signals that could not enter (no affordable cash / rounds to
    # zero size). Audit B-1: surfaced so a silently idled backtest is
    # visible instead of flattering a losing strategy.
    skipped_entries: int = 0
    # Sprint 20 limit-touch model counters: entries filled as maker and
    # resting limits that expired/were canceled unfilled.
    maker_fills: int = 0
    limit_expiries: int = 0
    # Sprint 23 honest metrics (audit E-2). Ratios are None when not
    # computable (flat series, zero drawdown, no trades) — never faked.
    cagr_pct: Decimal | None = None
    sharpe_ratio: Decimal | None = None
    sortino_ratio: Decimal | None = None
    calmar_ratio: Decimal | None = None
    # Fee-adjusted buy-and-hold at the strategy's sizing fraction —
    # the same-risk comparator for benchmark_return_pct (100% invested).
    benchmark_exposure_matched_pct: Decimal = Decimal(0)
    worst_trade_pct: Decimal | None = None
    best_trade_pct: Decimal | None = None


@dataclass(frozen=True)
class BacktestResult:
    """Everything one simulation run produced."""

    candles_from: datetime
    candles_to: datetime
    initial_quote: Decimal
    final_equity: Decimal
    metrics: BacktestMetrics
    trades: list[TradeRecord] = field(default_factory=list)
    equity_curve: list[tuple[datetime, Decimal]] = field(default_factory=list)

    def summary_dict(self) -> dict[str, object]:
        metrics = self.metrics
        return {
            "candles_from": self.candles_from.isoformat(),
            "candles_to": self.candles_to.isoformat(),
            "initial_quote": str(self.initial_quote),
            "final_equity": str(self.final_equity),
            "net_return_pct": str(metrics.net_return_pct),
            "gross_return_pct": str(metrics.gross_return_pct),
            "max_drawdown_pct": str(metrics.max_drawdown_pct),
            "trade_count": metrics.trade_count,
            "win_rate_pct": None if metrics.win_rate_pct is None else str(metrics.win_rate_pct),
            "avg_win_quote": (
                None if metrics.avg_win_quote is None else str(metrics.avg_win_quote)
            ),
            "avg_loss_quote": (
                None if metrics.avg_loss_quote is None else str(metrics.avg_loss_quote)
            ),
            "profit_factor": None if metrics.profit_factor is None else str(metrics.profit_factor),
            "exposure_pct": str(metrics.exposure_pct),
            "total_fees_quote": str(metrics.total_fees_quote),
            "benchmark_return_pct": str(metrics.benchmark_return_pct),
            "skipped_entries": metrics.skipped_entries,
            "maker_fills": metrics.maker_fills,
            "limit_expiries": metrics.limit_expiries,
            "cagr_pct": None if metrics.cagr_pct is None else str(metrics.cagr_pct),
            "sharpe_ratio": (
                None if metrics.sharpe_ratio is None else str(metrics.sharpe_ratio)
            ),
            "sortino_ratio": (
                None if metrics.sortino_ratio is None else str(metrics.sortino_ratio)
            ),
            "calmar_ratio": (
                None if metrics.calmar_ratio is None else str(metrics.calmar_ratio)
            ),
            "benchmark_exposure_matched_pct": str(metrics.benchmark_exposure_matched_pct),
            "worst_trade_pct": (
                None if metrics.worst_trade_pct is None else str(metrics.worst_trade_pct)
            ),
            "best_trade_pct": (
                None if metrics.best_trade_pct is None else str(metrics.best_trade_pct)
            ),
            "trades": [
                {
                    "entry_time": trade.entry_time.isoformat(),
                    "exit_time": trade.exit_time.isoformat(),
                    "entry_price": str(trade.entry_price),
                    "exit_price": str(trade.exit_price),
                    "base_size": str(trade.base_size),
                    "fee_entry": str(trade.fee_entry),
                    "fee_exit": str(trade.fee_exit),
                    "pnl_quote": str(trade.pnl_quote),
                    "pnl_pct": str(trade.pnl_pct),
                    "note": trade.note,
                }
                for trade in self.trades
            ],
        }


class BacktestEngine:
    """Replays a strategy over chronological candles with simulated fills."""

    def __init__(
        self,
        *,
        strategy: Strategy,
        assumptions: FeeAssumptions,
        initial_quote: Decimal,
        position_size_quote: Decimal,
    ) -> None:
        self.strategy = strategy
        self.assumptions = assumptions
        self.initial_quote = initial_quote
        self.position_size_quote = position_size_quote
        # Sprint 19: percent-of-equity sizing. The fraction is what the
        # fixed size represented at inception (500 of 1000 = 50%); entries
        # then scale with current equity instead of a fixed dollar target,
        # mirroring the paper engine. First entry is unchanged by design.
        self._position_fraction = (
            position_size_quote / initial_quote if initial_quote > 0 else Decimal(0)
        )

    def run(self, candles: list[Candle], config: StrategyConfig) -> BacktestResult:
        if len(candles) < 2:
            raise ValueError("A backtest needs at least 2 candles.")
        if any(not candle.is_complete for candle in candles):
            raise ValueError("Backtests may only run on completed candles.")
        config.require_valid()

        fee_rate = self.assumptions.fee_rate
        cash = self.initial_quote
        base_held = Decimal(0)
        entry: _OpenEntry | None = None
        pending: SignalType | None = None
        trades: list[TradeRecord] = []
        equity_curve: list[tuple[datetime, Decimal]] = []
        candles_in_market = 0
        skipped_entries = 0
        maker_fills = 0
        limit_expiries = 0
        # Sprint 20 resting limit entry (limit_touch model only).
        resting_limit: _RestingLimit | None = None
        limit_model = self.assumptions.fill_model == FILL_MODEL_LIMIT_TOUCH
        # Strategies declare a trailing warm-up window (audit S-2: 5x the
        # slowest period for the EMA baseline, so recursive indicators
        # are converged); the live paper loop decides on exactly this
        # window. Until the window fills it grows from the series start,
        # and signals start at required_history. Both paths share these
        # semantics, so live and backtest still agree.
        required = self.strategy.required_history(config)
        window_size = self.strategy.warmup_history(config)

        for index, candle in enumerate(candles):
            # Sprint 20 resting limit entry: fills at the limit price only
            # when this candle trades *through* it (low < limit for buys);
            # exact touches do not fill (conservative). Unfilled orders
            # expire after limit_expiry_candles (the expiry candle itself
            # is still fill-eligible) and are counted.
            if resting_limit is not None and base_held == 0:
                limit_price = resting_limit["price"]
                if candle.low < limit_price:
                    resting_limit = None
                    sized = self._sized_entry(
                        cash, limit_price, self.assumptions.maker_fee_rate
                    )
                    if sized is not None:
                        sized_base, notional, fee = sized
                        base_held = sized_base
                        cash -= notional + fee
                        entry = {
                            "time": candle.start_time,
                            "price": limit_price,
                            "notional": notional,
                            "fee": fee,
                        }
                        maker_fills += 1
                    else:
                        skipped_entries += 1
                elif index - resting_limit["created"] >= resting_limit["expiry"]:
                    resting_limit = None
                    limit_expiries += 1

            if pending == SignalType.BUY and base_held == 0:
                # Sprint 19 percent-of-equity sizing via _sized_entry
                # (flat here, so equity == cash). Impossible entries are
                # counted, never silently dropped (audit B-1).
                fill = self.assumptions.entry_fill(candle.open)
                sized = self._sized_entry(cash, fill, fee_rate)
                if sized is not None:
                    base_held, notional, fee = sized
                    cash -= notional + fee
                    entry = {
                        "time": candle.start_time,
                        "price": fill,
                        "notional": notional,
                        "fee": fee,
                    }
                else:
                    skipped_entries += 1
            elif pending == SignalType.SELL and base_held > 0:
                # A held position always has an entry record (invariant above).
                assert entry is not None
                fill = self.assumptions.exit_fill(candle.open)
                trade, cash, base_held = self._close_position(
                    cash, base_held, entry, fill, candle.start_time, note=""
                )
                trades.append(trade)
                entry = None
            pending = None

            if base_held > 0:
                candles_in_market += 1
            equity_curve.append((candle.start_time, cash + base_held * candle.close))

            if index + 1 < len(candles):
                window = candles[max(0, index + 1 - window_size) : index + 1]
                if len(window) >= required:
                    position = StrategyPosition(
                        side="long" if base_held > 0 else "flat",
                        size=base_held,
                        entry_price=entry["price"] if entry is not None else None,
                    )
                    decision = self.strategy.evaluate(
                        window, config, position=position or FLAT_POSITION
                    )
                    if decision.signal == SignalType.BUY and base_held == 0:
                        if limit_model:
                            # Rest one limit entry at this close; while it
                            # rests, further BUY signals are ignored (one
                            # working entry at a time).
                            if resting_limit is None:
                                resting_limit = {
                                    "price": candle.close,
                                    "created": index,
                                    "expiry": self.assumptions.limit_expiry_candles,
                                }
                        else:
                            pending = SignalType.BUY
                    elif decision.signal == SignalType.SELL:
                        if base_held > 0:
                            pending = SignalType.SELL
                        elif resting_limit is not None:
                            # Opposite signal cancels the resting entry.
                            resting_limit = None
                            limit_expiries += 1

        if base_held > 0 and entry is not None:
            last = candles[-1]
            fill = self.assumptions.exit_fill(last.close)
            trade, cash, base_held = self._close_position(
                cash, base_held, entry, fill, last.start_time, note=END_OF_DATA
            )
            trades.append(trade)
            equity_curve[-1] = (last.start_time, cash)

        return BacktestResult(
            candles_from=candles[0].start_time,
            candles_to=candles[-1].start_time,
            initial_quote=self.initial_quote,
            final_equity=equity_curve[-1][1],
            metrics=self._metrics(
                candles,
                trades,
                equity_curve,
                candles_in_market,
                skipped_entries,
                maker_fills,
                limit_expiries,
                timeframe=config.timeframe,
            ),
            trades=trades,
            equity_curve=equity_curve,
        )

    def _sized_entry(
        self, cash: Decimal, fill_price: Decimal, rate: Decimal
    ) -> tuple[Decimal, Decimal, Decimal] | None:
        """Percent-of-equity entry size at ``fill_price``/``rate``, or None.

        Desired = cash x fraction (flat at entry, so equity == cash),
        shrunk to what cash affords including the fee at ``rate``
        (notional + fee <= cash; audits B-1/B-2). Returns
        (base_size, notional, fee); None when nothing affordable enters.
        """
        if cash <= 0 or fill_price <= 0:
            return None
        affordable = cash / (Decimal(1) + rate)
        desired = cash * self._position_fraction
        notional = min(desired, affordable)
        fee = notional * rate
        if notional <= 0 or cash < notional + fee:
            return None
        sized_base = self.assumptions.round_base_down(notional / fill_price)
        if sized_base <= 0:
            return None
        return sized_base, notional, fee

    def _close_position(
        self,
        cash: Decimal,
        base_held: Decimal,
        entry: _OpenEntry,
        fill: Decimal,
        exit_time: datetime,
        *,
        note: str,
    ) -> tuple[TradeRecord, Decimal, Decimal]:
        proceeds = base_held * fill
        fee_exit = proceeds * self.assumptions.fee_rate
        cash += proceeds - fee_exit
        entry_notional = entry["notional"]
        fee_entry = entry["fee"]
        pnl = proceeds - fee_exit - entry_notional - fee_entry
        pnl_pct = pnl / entry_notional * Decimal(100) if entry_notional else Decimal(0)
        trade = TradeRecord(
            entry_time=entry["time"],
            exit_time=exit_time,
            entry_price=entry["price"],
            exit_price=fill,
            base_size=base_held,
            entry_notional=entry_notional,
            fee_entry=fee_entry,
            fee_exit=fee_exit,
            pnl_quote=pnl,
            pnl_pct=pnl_pct,
            note=note,
        )
        return trade, cash, Decimal(0)

    def _metrics(
        self,
        candles: list[Candle],
        trades: list[TradeRecord],
        equity_curve: list[tuple[datetime, Decimal]],
        candles_in_market: int,
        skipped_entries: int = 0,
        maker_fills: int = 0,
        limit_expiries: int = 0,
        timeframe: str = "1h",
    ) -> BacktestMetrics:
        final_equity = equity_curve[-1][1]
        fees_total = sum(
            (trade.fee_entry + trade.fee_exit for trade in trades), start=Decimal(0)
        )
        net_return = (final_equity / self.initial_quote - Decimal(1)) * Decimal(100)
        gross_return = (
            (final_equity + fees_total) / self.initial_quote - Decimal(1)
        ) * Decimal(100)

        peak = equity_curve[0][1] if equity_curve else self.initial_quote
        max_drawdown = Decimal(0)
        for _, equity in equity_curve:
            peak = max(peak, equity)
            if peak > 0:
                drawdown = (peak - equity) / peak * Decimal(100)
                max_drawdown = max(max_drawdown, drawdown)

        wins = [trade.pnl_quote for trade in trades if trade.pnl_quote > 0]
        losses = [trade.pnl_quote for trade in trades if trade.pnl_quote <= 0]
        gross_wins = sum(wins, start=Decimal(0))
        gross_losses = abs(sum(losses, start=Decimal(0)))
        win_rate = (
            Decimal(len(wins)) / Decimal(len(trades)) * Decimal(100)
            if trades
            else None
        )
        profit_factor = (
            None
            if not losses and not wins
            else (None if not losses else gross_wins / gross_losses)
        )

        first_close = candles[0].close
        last_close = candles[-1].close
        benchmark = (last_close / first_close - Decimal(1)) * Decimal(100)

        total = len(candles)
        exposure = (
            Decimal(candles_in_market) / Decimal(total) * Decimal(100)
            if total
            else Decimal(0)
        )

        # Sprint 23 honest metrics (audit E-2). Ratio stats use float
        # arithmetic on equity-curve returns (statistics only — no money
        # path touches these values).
        worst_trade = min((trade.pnl_pct for trade in trades), default=None)
        best_trade = max((trade.pnl_pct for trade in trades), default=None)
        seconds_per_year = 365.25 * 24 * 3600
        span_seconds = (
            candles[-1].start_time - candles[0].start_time
        ).total_seconds()
        years = span_seconds / seconds_per_year if span_seconds > 0 else 0.0
        cagr: Decimal | None = None
        if years > 0 and self.initial_quote > 0:
            if final_equity <= 0:
                cagr = Decimal(-100)
            else:
                growth = float(final_equity / self.initial_quote)
                cagr = Decimal(str((growth ** (1.0 / years) - 1.0) * 100))
        calmar: Decimal | None = None
        if cagr is not None and max_drawdown > 0:
            calmar = cagr / max_drawdown
        try:
            periods_per_year = seconds_per_year / granularity_seconds(
                granularity_for_timeframe(timeframe)
            )
        except (KeyError, ValueError):
            periods_per_year = 365.25
        equities = [float(value) for _, value in equity_curve]
        returns = [
            equities[i] / equities[i - 1] - 1.0
            for i in range(1, len(equities))
            if equities[i - 1] > 0
        ]
        sharpe: Decimal | None = None
        sortino: Decimal | None = None
        if len(returns) >= 2:
            mean = sum(returns) / len(returns)
            variance = sum((r - mean) ** 2 for r in returns) / len(returns)
            stdev = variance**0.5
            if stdev > 0:
                sharpe = Decimal(str(mean / stdev * periods_per_year**0.5))
            downside_var = sum(min(r, 0.0) ** 2 for r in returns) / len(returns)
            downside_dev = downside_var**0.5
            if downside_dev > 0:
                sortino = Decimal(str(mean / downside_dev * periods_per_year**0.5))
        # Exposure-matched benchmark: fee-adjusted buy-and-hold scaled by
        # the sizing fraction (same initial capital at risk).
        bench_entry = self.assumptions.entry_fill(candles[0].open)
        bench_exit = self.assumptions.exit_fill(candles[-1].close)
        bench_spent = bench_entry * (Decimal(1) + self.assumptions.fee_rate)
        bench_received = bench_exit * (Decimal(1) - self.assumptions.fee_rate)
        bench_matched = (
            (bench_received / bench_spent - Decimal(1))
            * self._position_fraction
            * Decimal(100)
            if bench_spent > 0
            else Decimal(0)
        )
        return BacktestMetrics(
            net_return_pct=net_return,
            gross_return_pct=gross_return,
            max_drawdown_pct=max_drawdown,
            trade_count=len(trades),
            win_rate_pct=win_rate,
            avg_win_quote=(gross_wins / Decimal(len(wins)) if wins else None),
            avg_loss_quote=(
                sum(losses, start=Decimal(0)) / Decimal(len(losses)) if losses else None
            ),
            profit_factor=profit_factor,
            exposure_pct=exposure,
            total_fees_quote=fees_total,
            benchmark_return_pct=benchmark,
            start=candles[0].start_time,
            end=candles[-1].start_time,
            skipped_entries=skipped_entries,
            maker_fills=maker_fills,
            limit_expiries=limit_expiries,
            cagr_pct=cagr,
            sharpe_ratio=sharpe,
            sortino_ratio=sortino,
            calmar_ratio=calmar,
            benchmark_exposure_matched_pct=bench_matched,
            worst_trade_pct=worst_trade,
            best_trade_pct=best_trade,
        )
