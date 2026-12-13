"""The paper trading engine (roadmap Sprint 9).

Runs the real pipeline — strategy evaluation, risk gate, durable
intents, idempotent fills — with simulated funds and next-open fills
(the same fee/slippage model as the backtester, so paper results and
backtest results share assumptions). Paper mode is structurally isolated:
the only exchange adapter here is the in-memory fake, and no module in
``trendbot.paper`` imports the real Coinbase client (guarded by test).

Restart policy (documented, safe direction): paper fills apply at fill
time, so persisted positions/cash already reflect everything applied.
In-flight intents from a previous session are canceled on startup (a
fresh fake has no phantom orders to reconcile) and the engine adopts
persisted positions/cash.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from trendbot.application.trading_controls import TradingController, TradingMode
from trendbot.backtesting.assumptions import FILL_MODEL_LIMIT_TOUCH, FeeAssumptions
from trendbot.database.repositories import CandleRepository, PositionRepository
from trendbot.database.session import Database
from trendbot.exchange.fake import FakeExchangeAdapter
from trendbot.exchange.types import Fill, OrderRequest, OrderSide
from trendbot.execution.fills import apply_fill_idempotent
from trendbot.execution.intents import IntentService
from trendbot.execution.state_machine import ACKNOWLEDGED, FILLED, OPEN, SUBMITTING
from trendbot.market_data.candles import Candle
from trendbot.market_data.granularity import granularity_for_timeframe, granularity_seconds
from trendbot.notifications import NotificationService
from trendbot.paper.account import PaperAccount
from trendbot.risk.daily import DailyLedger
from trendbot.risk.manager import RiskContext, RiskManager
from trendbot.risk.sizing import size_entry
from trendbot.strategies.config import (
    DONCHIAN_STRATEGY_NAME,
    STRATEGY_NAME,
    DonchianConfig,
    EmaRsiConfig,
    StrategyConfig,
    StrategyConfigError,
)
from trendbot.strategies.decisions import (
    FLAT_POSITION,
    SignalType,
    StrategyDecision,
    StrategyPosition,
)
from trendbot.strategies.indicators.ema import ema
from trendbot.strategies.indicators.rsi import rsi
from trendbot.strategies.registry import get_strategy

PAPER_WARNING = (
    "PAPER TRADING — simulated funds only. No real orders are placed and "
    "no real balances are shown. Fills are simulated with placeholder fees."
)

# Audit L-1: consecutive risk-gate rejections that engage the entry
# cooldown. The research notes describe this safeguard; the engine now
# actually tracks it (see _risk_gate_entry).
COOLDOWN_REJECTION_THRESHOLD = 3


@dataclass
class PaperStatus:
    running: bool = False
    mode: str = TradingMode.NORMAL.value
    cash: str = "0"
    position_size: str = "0"
    position_side: str = "flat"
    equity: str = "0"
    session_pnl: str = "0"
    last_decision: str | None = None
    last_decision_reason: str | None = None
    last_processed_candle: str | None = None
    pending: str | None = None
    processed_candles: int = 0
    details: dict[str, object] = field(default_factory=dict)

    def snapshot(self) -> dict[str, object]:
        return {
            "warning": PAPER_WARNING,
            "account_kind": "paper",
            "running": self.running,
            "mode": self.mode,
            "cash": self.cash,
            "position_size": self.position_size,
            "position_side": self.position_side,
            "equity": self.equity,
            "session_pnl": self.session_pnl,
            "last_decision": self.last_decision,
            "last_decision_reason": self.last_decision_reason,
            "last_processed_candle": self.last_processed_candle,
            "pending": self.pending,
            "processed_candles": self.processed_candles,
            "details": self.details,
        }


class PaperTradingEngine:
    """The paper pipeline: feed → strategy → risk → simulated execution."""

    def __init__(
        self,
        database: Database,
        adapter: FakeExchangeAdapter,
        *,
        product_id: str = "BTC-USD",
        timeframe: str = "1h",
        config: StrategyConfig | None = None,
        account_kind: str = "paper",
        assumptions: FeeAssumptions | None = None,
        starting_quote: Decimal = Decimal("1000"),
        position_size_quote: Decimal | None = None,
        position_fraction: Decimal = Decimal("0.5"),
        poll_seconds: float = 2.0,
        stale_after_seconds: float = 300.0,
        status: PaperStatus | None = None,
        notifier: NotificationService | None = None,
        signal_recorder: Callable[[StrategyDecision], None] | None = None,
    ) -> None:
        self._db = database
        self._adapter = adapter
        self.product_id = product_id
        self.timeframe = timeframe
        self.granularity = granularity_for_timeframe(timeframe)
        self.bucket_seconds = granularity_seconds(self.granularity)
        self.config = config or EmaRsiConfig(product_id=product_id, timeframe=timeframe)
        if not (Decimal(0) < position_fraction <= Decimal(1)):
            raise ValueError("The position fraction must be between 0 and 1.")
        self.assumptions = assumptions or FeeAssumptions()
        # Audit P-2: paper fills must charge the configured fee model, not
        # the fake adapter's hardcoded default. Sync the fake's commission
        # rate from the same assumptions the backtester uses.
        if isinstance(adapter, FakeExchangeAdapter):
            adapter.fee_rate = self.assumptions.fee_rate
        # Sprint 19: percent-of-equity sizing. position_size_quote, when
        # given, is an upper cap (legacy fixed-size callers/tests);
        # position_fraction is the equity share targeted per entry.
        self.position_size_quote = position_size_quote
        self.position_fraction = position_fraction
        self.poll_seconds = poll_seconds
        self.stale_after_seconds = stale_after_seconds
        self.status = status or PaperStatus()
        self._notifier = notifier
        self._signal_recorder = signal_recorder

        # Sprint 27: strategy follows the config type (EMA baseline or
        # Donchian), and all account state is scoped by account_kind so
        # the Donchian paper account runs fully separate from EMA.
        self.account_kind = account_kind
        self.strategy = get_strategy(
            DONCHIAN_STRATEGY_NAME
            if isinstance(self.config, DonchianConfig)
            else STRATEGY_NAME
        )
        self.risk = RiskManager()
        self.account = PaperAccount(database, account_kind)
        self.controller = TradingController(database)
        self.candles = CandleRepository(database)
        self.positions = PositionRepository(database)
        self.intents = IntentService(database)
        self.ledger = DailyLedger(database, account_kind)

        self._last_processed: datetime | None = None
        self._consecutive_rejections = 0
        self._window: list[Candle] = []
        self._pending: SignalType | None = None
        self._pending_intent_id: str | None = None
        self._pending_base: Decimal = Decimal(0)
        # Sprint 20 resting limit entry (limit_touch model): price being
        # worked and candles waited so far. None = no resting limit.
        self._pending_limit_price: Decimal | None = None
        self._pending_age = 0
        self._stop_requested = False

    # -- lifecycle ---------------------------------------------------

    async def run(self) -> None:
        self._recover()
        self.account.ensure_session()
        self.status.running = True
        try:
            while not self._stop_requested:
                await asyncio.sleep(self.poll_seconds)
                try:
                    self.process_once()
                except Exception as exc:  # noqa: BLE001 - paper loop survives
                    self.status.details["last_error"] = str(exc)
        finally:
            self.status.running = False

    def stop(self) -> None:
        self._stop_requested = True

    def recover(self) -> None:
        """Public restart/rebuild recovery (see ``_recover``)."""
        self._recover()

    def _recover(self) -> None:
        """Restart recovery (documented policy): cancel in-flight intents
        and adopt persisted positions/cash. Persisted state already
        reflects every applied fill."""
        for intent in self.intents.intents().list_unresolved():
            if intent.state == "open":
                continue
            try:
                self.intents.intents().mark(intent.client_order_id, "cancel_pending")
                self.intents.intents().mark(intent.client_order_id, "canceled")
            except Exception:  # noqa: BLE001 - best effort recovery
                pass
        self._clear_pending()

    # -- processing --------------------------------------------------

    def process_once(self, *, now: datetime | None = None) -> str | None:
        """Process any newly completed candle. Returns a description."""
        moment = now or datetime.now(UTC)
        latest = self.candles.latest_complete_start(self.product_id, self.granularity)
        if latest is None:
            return None
        self.status.last_processed_candle = latest.strftime("%Y-%m-%dT%H:%M:%SZ")
        if self._last_processed is None:
            # First run: seed the window with history. The newest candle is
            # processed as a live candle on the next call.
            self._seed_window(latest)
            self.status.processed_candles = len(self._window)
            return "seeded"
        if latest <= self._last_processed:
            return None

        fresh = self.candles.get_range(
            self.product_id,
            self.granularity,
            self._last_processed + timedelta(seconds=self.bucket_seconds),
            latest + timedelta(seconds=1),
        )
        actions: list[str] = []
        for candle in fresh:
            action = self._process_candle(candle, moment)
            if action:
                actions.append(action)
        self._last_processed = latest
        self.status.processed_candles += len(fresh)
        self._refresh_status()
        return "; ".join(actions) if actions else None

    def _refresh_status(self) -> None:
        """Mirror the account/position state into the shared status snapshot."""
        latest_candle = self._window[-1] if self._window else None
        size = self._position_size()
        cash = self.account.cash()
        self.status.cash = str(cash)
        self.status.position_size = str(size)
        position = self.positions.get(self.product_id, self.account_kind)
        self.status.position_side = (
            (position.side or "flat") if position and size else "flat"
        )
        if latest_candle is not None:
            equity = cash + size * latest_candle.close
            self.status.equity = str(equity)
            try:
                self.status.session_pnl = str(equity - self.account.starting_balance())
            except Exception:  # noqa: BLE001 - status is display-only
                pass
        self.status.pending = self._pending.value if self._pending is not None else None

    def _seed_window(self, latest: datetime) -> None:
        warmup = self.strategy.warmup_history(self.config)
        # The stored series has holes (every feed gap leaves a missing hour),
        # so a minimal span can return fewer than `warmup` candles and the
        # engine would report insufficient history forever (observed
        # 2026-11-17..20). Take a 3x span and keep the newest `warmup`
        # (audit S-2: indicators need the long trailing window to converge).
        span = warmup * 3
        window_start = latest - timedelta(seconds=span * self.bucket_seconds)
        candles = self.candles.get_range(
            self.product_id, self.granularity, window_start, latest + timedelta(seconds=1)
        )
        self._window = candles[-warmup:]
        self._record_missed_signals()
        # The newest candle is processed as a LIVE candle on the next call —
        # seeding must not consume the decision candle silently.
        self._last_processed = latest - timedelta(seconds=self.bucket_seconds)

    def _record_missed_signals(self) -> None:
        """Count actionable bullish crosses the seed never evaluated (S-3).

        Seeding replays only the newest candle as a decision; crosses on
        older seeded candles passed while the app was not running. Count
        them (flat account, RSI-filter-passing crosses before the newest
        candle) and surface loudly instead of silently losing the trades.
        """
        config = self.config
        if not isinstance(config, EmaRsiConfig) or self._position_size() > 0:
            return
        if len(self._window) < self.strategy.required_history(config) + 1:
            return
        closes = [candle.close for candle in self._window]
        fast_series = ema(closes, config.fast_ema_period)
        slow_series = ema(closes, config.slow_ema_period)
        rsi_series = rsi(closes, config.rsi_period)
        missed = 0
        for index in range(1, len(closes) - 1):  # newest candle is not missed
            prev_fast, prev_slow = fast_series[index - 1], slow_series[index - 1]
            cur_fast, cur_slow = fast_series[index], slow_series[index]
            rsi_now = rsi_series[index]
            if None in (prev_fast, prev_slow, cur_fast, cur_slow):
                continue
            assert prev_fast is not None and prev_slow is not None
            assert cur_fast is not None and cur_slow is not None
            if prev_fast <= prev_slow and cur_fast > cur_slow:
                if rsi_now is None or rsi_now < config.rsi_entry_ceiling:
                    missed += 1
        if missed:
            self.status.details["missed_signals"] = missed
            if self._notifier is not None:
                try:
                    self._notifier.problem(
                        "missed_signal",
                        f"{missed} bullish crossover signal(s) for {self.product_id} "
                        "passed while the paper loop was not running and were not "
                        "acted on. Check the decision history.",
                    )
                except Exception:  # noqa: BLE001 - notifications never break the loop
                    pass

    def _process_candle(self, candle: Candle, moment: datetime) -> str | None:
        action: str | None = None
        self._window = [c for c in self._window if c.start_time < candle.start_time]
        self._window.append(candle)
        # Keep the trailing warm-up window — the same window semantics the
        # backtester uses (audit S-2), so live decisions match simulations.
        warmup = self.strategy.warmup_history(self.config)
        if len(self._window) > warmup:
            self._window = self._window[-warmup:]

        # 1) execute pending orders. Market model: fill at this candle's
        #    open. Limit model (Sprint 20): a resting limit entry fills
        #    only when this candle trades through its price, else it rests
        #    (or expires) — see _process_pending_limit.
        if self._pending == SignalType.BUY and self._position_size() == 0:
            if self._pending_limit_price is not None:
                action = self._process_pending_limit(candle, moment)
            else:
                action = self._fill_entry(candle, moment)
                self._pending = None
                self._pending_intent_id = None
        elif self._pending == SignalType.SELL and self._position_size() > 0:
            action = self._fill_exit(candle, moment)
            self._pending = None
            self._pending_intent_id = None
        elif self._pending is not None and self._pending_limit_price is None:
            # Stale pending that no longer applies (e.g. position state
            # changed underneath it): drop it rather than carry it forever.
            self._clear_pending()

        # 2) paper equity snapshot (mark to close).
        equity = self.account.cash() + self._position_size() * candle.close
        mark_time = candle.start_time + timedelta(seconds=self.bucket_seconds)
        self.account.record_equity(equity, now=mark_time)
        self.ledger.record_equity(equity, now=mark_time)

        # 3) decide on the completed candle.
        decision = self.strategy.evaluate(
            list(self._window), self.config, position=self._position()
        )
        self.status.last_decision = decision.signal.value
        self.status.last_decision_reason = decision.reason_code
        if self._signal_recorder is not None:
            try:
                self._signal_recorder(decision)
            except Exception:  # noqa: BLE001 - recording must not break trading
                self.status.details["last_signal_record_error"] = "could not record the decision"


        # 4) act on the decision. Market model: fills at the NEXT open.
        #    Limit model: entries rest as limits (Sprint 20); a resting
        #    limit ignores further BUY signals and is canceled by an
        #    opposite (SELL) signal while flat.
        if decision.signal == SignalType.BUY and self._position_size() == 0:
            action = action or ""
            if self._pending_limit_price is not None:
                pass  # still resting — step 1 already reported it
            elif self.controller.entries_allowed():
                gated = self._risk_gate_entry(candle, decision, moment)
                if gated:
                    self._pending = SignalType.BUY
                    if self._limit_model:
                        self._pending_limit_price = candle.close
                        self._pending_age = 0
                        action = (
                            f"buy limit resting at {candle.close} "
                            f"(fills on trade-through within "
                            f"{self.assumptions.limit_expiry_candles} candles)"
                        )
                    else:
                        action = f"buy pending at {candle.start_time.strftime('%H:%M')}+1 open"
            elif not action:
                action = "entry suppressed (entries paused)"
        elif (
            decision.signal == SignalType.SELL
            and self._position_size() == 0
            and self._pending_limit_price is not None
        ):
            assert self._pending_intent_id is not None
            reason = "canceled by opposite (sell) signal while resting"
            self.intents.intents().mark(
                self._pending_intent_id, "rejected", risk_reason=reason
            )
            self._clear_pending()
            action = f"buy limit canceled: {reason}"
        elif decision.signal == SignalType.SELL and self._position_size() > 0:
            # Protective management continues while entries are paused.
            # Exits are gated only by the kill switch (not entry caps).
            exit_context = RiskContext(
                product_id=self.product_id,
                quote_notional=self._position_size() * candle.close,
                base_size=self._position_size(),
                price=candle.close,
                product=self._adapter.get_product(self.product_id),
                current_position_quote=self._position_size() * candle.close,
                total_exposure_quote=self._position_size() * candle.close,
                open_orders_count=self._open_orders_count(),
                open_positions_count=1,
                cash_available=self.account.cash(),
                daily_drawdown_pct=self.ledger.drawdown_pct(
                    self.account.cash() + self._position_size() * candle.close, now=moment
                ),
                stale_data=False,
                cooldown_active=self._cooldown_active(),
                kill_switch_active=self.controller.kill_switch_active(),
            )
            exit_gate = self.risk.check_exit(exit_context)
            exit_intent, _ = self.intents.get_or_create_entry(
                product_id=self.product_id,
                side="sell",
                bucket_key=f"exit-{candle.start_time.strftime('%Y-%m-%dT%H:%M:%SZ')}",
                config_hash=self.config.config_hash(),
                base_size=self._position_size(),
                price=candle.close,
                order_kind="market",
                account_kind=self.account_kind,
            )
            if not exit_gate.allowed:
                self.intents.intents().mark(
                    exit_intent.client_order_id, "rejected", risk_reason=exit_gate.message
                )
                self.status.details["last_risk_rejection"] = exit_gate.message
                return action
            self.intents.intents().mark(exit_intent.client_order_id, "risk_approved")
            self._pending = SignalType.SELL
            self._pending_intent_id = exit_intent.client_order_id
            self._pending_base = self._position_size()
            action = f"sell pending at {candle.start_time.strftime('%H:%M')}+1 open"
        return action

    def _apply_fill_or_reject(self, intent_id: str, fill: Fill) -> bool:
        """Apply a fill idempotently; on duplicate, move no cash (Sprint 25).

        The Dec 2026 ledger bug: a fill whose identity collided with a
        prior session's was deduped (correctly), yet cash still moved,
        double-counting equity. Cash must only move when the fill applied.
        """
        if apply_fill_idempotent(self._db, fill, self.account_kind):
            self.intents.intents().mark(intent_id, FILLED)
            return True
        self.status.details["last_fill_error"] = (
            "duplicate fill ignored: fill identity already recorded; no cash moved"
        )
        self._consecutive_rejections += 1
        try:
            self.intents.intents().mark(intent_id, "cancel_pending")
            self.intents.intents().mark(intent_id, "canceled")
        except Exception:  # noqa: BLE001 - best effort; ledger integrity already held
            pass
        return False

    def _process_pending_limit(self, candle: Candle, moment: datetime) -> str:
        """Advance a resting limit entry by one candle (Sprint 20).

        Fills at the limit price only when this candle trades through it
        (``low < limit``); exact touches rest. Expires (durable
        ``rejected``) once the expiry candle passes unfilled.
        """
        assert self._pending_limit_price is not None
        assert self._pending_intent_id is not None
        limit_price = self._pending_limit_price
        intent_id = self._pending_intent_id
        self._pending_age += 1
        if candle.low < limit_price:
            return self._fill_entry_limit(candle, moment)
        if self._pending_age >= self.assumptions.limit_expiry_candles:
            reason = (
                f"limit entry at {limit_price} expired unfilled after "
                f"{self._pending_age} candle(s)"
            )
            self.intents.intents().mark(intent_id, "rejected", risk_reason=reason)
            self.status.details["last_fill_abort"] = reason
            self._consecutive_rejections += 1
            self._clear_pending()
            return f"entry limit expired unfilled at {limit_price}"
        return (
            f"buy limit resting at {limit_price} "
            f"({self._pending_age}/{self.assumptions.limit_expiry_candles} candles)"
        )

    def _fill_entry_limit(self, candle: Candle, moment: datetime) -> str:
        """Fill a traded-through resting limit at its price, maker fee.

        Re-validates controls and affordability at fill time, mirroring
        the market entry path (audit P-3).
        """
        intent_id = self._pending_intent_id
        limit_price = self._pending_limit_price
        assert intent_id is not None and limit_price is not None
        maker_rate = self.assumptions.maker_fee_rate
        notional = self._pending_base * limit_price
        fee_estimate = notional * maker_rate
        abort_reason: str | None = None
        if self.controller.kill_switch_active():
            abort_reason = "the kill switch was engaged before the resting limit filled"
        elif not self.controller.entries_allowed():
            abort_reason = "entries were paused before the resting limit filled"
        elif notional + fee_estimate > self.account.cash():
            abort_reason = (
                f"cash ({self.account.cash()}) no longer covers the entry plus "
                f"its fee ({notional + fee_estimate}) at the limit price"
            )
        if abort_reason is not None:
            self.intents.intents().mark(intent_id, "rejected", risk_reason=abort_reason)
            self.status.details["last_fill_abort"] = abort_reason
            self._consecutive_rejections += 1
            self._clear_pending()
            return f"entry aborted: {abort_reason}"
        result = self._adapter.create_order(
            self._request(intent_id, candle, limit_price, self._pending_base)
        )
        assert result.accepted and result.exchange_order_id is not None
        self.intents.exchange_orders().record(
            client_order_id=intent_id,
            exchange_order_id=result.exchange_order_id,
            product_id=self.product_id,
            side="buy",
            status="OPEN",
        )
        self.intents.intents().mark(intent_id, SUBMITTING)
        self.intents.intents().mark(intent_id, ACKNOWLEDGED)
        self.intents.intents().mark(intent_id, OPEN)
        fill = self._adapter.simulate_fill(
            intent_id, price=limit_price, fee_rate=maker_rate
        )
        assert fill is not None
        if not self._apply_fill_or_reject(intent_id, fill):
            self._clear_pending()
            return "entry fill ignored as duplicate (no cash moved)"
        self.account.apply_entry(notional, fill.commission, now=candle.start_time)
        self._consecutive_rejections = 0
        self._notify_fill(
            side="buy", size=self._pending_base, fill_price=limit_price, fee=fill.commission
        )
        self._clear_pending()
        return f"entry filled at limit {limit_price} (maker fee)"

    def _fill_entry(self, candle: Candle, moment: datetime) -> str:
        intent_id = self._pending_intent_id
        assert intent_id is not None
        fill_price = self.assumptions.entry_fill(candle.open)
        # Re-validate at fill time (audit P-3): the pending entry sat for a
        # full candle; controls may have changed and the fill price differs
        # from the decision price. Abort (durable `rejected`) rather than
        # fill into a pause/kill switch or drive cash negative.
        notional = self._pending_base * fill_price
        fee_estimate = notional * self.assumptions.fee_rate
        abort_reason: str | None = None
        if self.controller.kill_switch_active():
            abort_reason = "the kill switch was engaged before the pending entry filled"
        elif not self.controller.entries_allowed():
            abort_reason = "entries were paused before the pending entry filled"
        elif notional + fee_estimate > self.account.cash():
            abort_reason = (
                f"cash ({self.account.cash()}) no longer covers the entry plus "
                f"its fee ({notional + fee_estimate}) at the fill price"
            )
        if abort_reason is not None:
            self.intents.intents().mark(intent_id, "rejected", risk_reason=abort_reason)
            self.status.details["last_fill_abort"] = abort_reason
            self._consecutive_rejections += 1
            return f"entry aborted: {abort_reason}"
        result = self._adapter.create_order(
            self._request(intent_id, candle, fill_price, self._pending_base)
        )
        assert result.accepted and result.exchange_order_id is not None
        self.intents.exchange_orders().record(
            client_order_id=intent_id,
            exchange_order_id=result.exchange_order_id,
            product_id=self.product_id,
            side="buy",
            status="OPEN",
        )
        # Walk the intent through its legal transitions at fill time.
        self.intents.intents().mark(intent_id, SUBMITTING)
        self.intents.intents().mark(intent_id, ACKNOWLEDGED)
        self.intents.intents().mark(intent_id, OPEN)
        fill = self._adapter.simulate_fill(intent_id, price=fill_price)
        assert fill is not None
        if not self._apply_fill_or_reject(intent_id, fill):
            return "entry fill ignored as duplicate (no cash moved)"
        notional = self._pending_base * fill_price
        self.account.apply_entry(notional, fill.commission, now=candle.start_time)
        self._consecutive_rejections = 0
        self._notify_fill(
            side="buy", size=self._pending_base, fill_price=fill_price, fee=fill.commission
        )
        return f"entry filled at {fill_price} (+fees)"

    def _fill_exit(self, candle: Candle, moment: datetime) -> str:
        intent_id = self._pending_intent_id
        assert intent_id is not None
        fill_price = self.assumptions.exit_fill(candle.open)
        # Fill-time re-gate (audit P-3): the kill switch blocks exits too;
        # entry pauses do not (protective exits continue while paused).
        if self.controller.kill_switch_active():
            abort_reason = "the kill switch was engaged before the pending exit filled"
            self.intents.intents().mark(intent_id, "rejected", risk_reason=abort_reason)
            self.status.details["last_fill_abort"] = abort_reason
            self._consecutive_rejections += 1
            return f"exit aborted: {abort_reason}"
        result = self._adapter.create_order(
            self._request(intent_id, candle, fill_price, self._position_size(), side="sell")
        )
        assert result.accepted and result.exchange_order_id is not None
        self.intents.exchange_orders().record(
            client_order_id=intent_id,
            exchange_order_id=result.exchange_order_id,
            product_id=self.product_id,
            side="sell",
            status="OPEN",
        )
        self.intents.intents().mark(intent_id, SUBMITTING)
        self.intents.intents().mark(intent_id, ACKNOWLEDGED)
        self.intents.intents().mark(intent_id, OPEN)
        fill = self._adapter.simulate_fill(intent_id, price=fill_price)
        assert fill is not None
        # Capture the size BEFORE applying: the fill zeroes the position.
        exit_size = fill.size
        if not self._apply_fill_or_reject(intent_id, fill):
            return "exit fill ignored as duplicate (no cash moved)"
        proceeds = exit_size * fill_price
        self.account.apply_exit(proceeds, fill.commission, now=candle.start_time)
        self._consecutive_rejections = 0
        self._notify_fill(
            side="sell", size=exit_size, fill_price=fill_price, fee=fill.commission
        )
        return f"exit filled at {fill_price} (+fees)"

    def _notify_fill(
        self, *, side: str, size: Decimal, fill_price: Decimal, fee: Decimal
    ) -> None:
        """Best-effort email on a fill; notifications never raise into the loop."""
        if self._notifier is None:
            return
        self._notifier.order_filled(
            mode="paper",
            side=side,
            product_id=self.product_id,
            base_size=str(size.normalize()),
            price=str(fill_price),
            fee=str(fee),
            cash_after=str(self.account.cash()),
        )

    def _request(
        self,
        intent_id: str,
        candle: Candle,
        price: Decimal,
        size: Decimal,
        *,
        side: str = "buy",
    ) -> OrderRequest:
        return OrderRequest(
            client_order_id=intent_id,
            product_id=self.product_id,
            side=OrderSide(side),
            base_size=size,
            limit_price=price,
        )

    # -- decision action ----------------------------------------------

    def _open_orders_count(self) -> int:
        """Unresolved exchange-bound intents (audit L-1: counted, not assumed)."""
        return sum(
            1
            for intent in self.intents.intents().list_unresolved()
            if intent.state in {"submitting", "acknowledged", "open", "partially_filled"}
        )

    def _cooldown_active(self) -> bool:
        """True after too many consecutive rejections/aborts (audit L-1)."""
        return self._consecutive_rejections >= COOLDOWN_REJECTION_THRESHOLD

    @property
    def _limit_model(self) -> bool:
        """True when entries rest as maker limit orders (Sprint 20)."""
        return self.assumptions.fill_model == FILL_MODEL_LIMIT_TOUCH

    def _clear_pending(self) -> None:
        self._pending = None
        self._pending_intent_id = None
        self._pending_limit_price = None
        self._pending_age = 0

    def _risk_gate_entry(
        self, candle: Candle, decision: object, moment: datetime
    ) -> bool:
        """Run the mandatory risk gate; persist the durable intent."""
        price = candle.close
        product = self._adapter.get_product(self.product_id)
        cash = self.account.cash()
        # Sprint 19 percent-of-equity sizing (with Sprint 17's B-2 fix):
        # target = equity x fraction, bounded by the explicit cap when
        # given, by the per-order risk cap, and by what cash affords
        # including the fee — never a bare fixed notional debited
        # notional+fee at fill.
        exposure_now = sum(
            (
                (p.size or Decimal(0)) * price
                for p in self.positions.open_positions(self.account_kind)
            ),
            start=Decimal(0),
        )
        # Sprint 20: resting-limit entries will pay the maker rate, so
        # affordability/fee estimates use it; market entries unchanged.
        fee_rate = (
            self.assumptions.maker_fee_rate
            if self._limit_model
            else self.assumptions.fee_rate
        )
        affordable = cash / (Decimal(1) + fee_rate) if cash > 0 else Decimal(0)
        equity = cash + exposure_now
        desired = equity * self.position_fraction if equity > 0 else Decimal(0)
        if self.position_size_quote is not None:
            desired = min(desired, self.position_size_quote)
        desired = min(desired, self.risk.limits.max_order_quote)
        target = min(desired, affordable)
        if target <= 0:
            self._consecutive_rejections += 1
            self.status.details["last_risk_rejection"] = (
                f"Available cash ({cash}) cannot cover any entry plus its fee."
            )
            return False
        try:
            sized = size_entry(target, price, product)
        except StrategyConfigError as exc:
            self._consecutive_rejections += 1
            self.status.details["last_risk_rejection"] = str(exc)
            return False
        estimated_fee = sized.quote_notional * fee_rate
        intent, _ = self.intents.get_or_create_entry(
            product_id=self.product_id,
            side="buy",
            bucket_key=candle.start_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
            config_hash=self.config.config_hash(),
            base_size=sized.base_size,
            price=price,
            account_kind=self.account_kind,
        )
        self._pending_intent_id = intent.client_order_id
        position = self.positions.get(self.product_id, self.account_kind)
        position_quote = (position.size or Decimal(0)) * price if position else Decimal(0)
        exposure = sum(
            (
                (p.size or Decimal(0)) * price
                for p in self.positions.open_positions(self.account_kind)
            ),
            start=Decimal(0),
        )
        stale = self._is_stale(candle, moment)
        context = RiskContext(
            product_id=self.product_id,
            quote_notional=sized.quote_notional,
            estimated_fee=estimated_fee,
            base_size=sized.base_size,
            price=price,
            product=self._adapter.get_product(self.product_id),
            current_position_quote=position_quote,
            total_exposure_quote=exposure,
            open_orders_count=self._open_orders_count(),
            open_positions_count=len(self.positions.open_positions(self.account_kind)),
            cash_available=cash,
            daily_drawdown_pct=self.ledger.drawdown_pct(cash + exposure, now=moment),
            stale_data=stale,
            cooldown_active=self._cooldown_active(),
            kill_switch_active=self.controller.kill_switch_active(),
        )
        gate = self.risk.check_entry(context)
        next_state = "risk_approved" if gate.allowed else "rejected"
        self.intents.intents().mark(intent.client_order_id, next_state)
        if not gate.allowed:
            self._pending_intent_id = None
            self._consecutive_rejections += 1
            self.status.details["last_risk_rejection"] = gate.message
            return False
        self._consecutive_rejections = 0
        self._pending_base = sized.base_size
        return True

    def _is_stale(self, candle: Candle, moment: datetime) -> bool:
        bucket_end = candle.start_time + timedelta(seconds=self.bucket_seconds)
        age = (moment - bucket_end).total_seconds()
        return age > self.stale_after_seconds

    def _position_size(self) -> Decimal:
        position = self.positions.get(self.product_id, self.account_kind)
        return (position.size or Decimal(0)) if position else Decimal(0)

    def _position(self) -> StrategyPosition:
        position = self.positions.get(self.product_id, self.account_kind)
        if position is None or (position.size or Decimal(0)) == 0:
            return FLAT_POSITION
        return StrategyPosition(
            side="long",
            size=position.size,
            entry_price=position.average_entry_price,
        )
