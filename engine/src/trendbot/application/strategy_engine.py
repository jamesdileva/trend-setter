"""Strategy engine: config lifecycle and decision evaluation (Sprint 6).

Glues the registry, the versioned config store, the candle repository,
and the signal repository together:

- ``set_config`` validates and stores a new active config version;
- ``evaluate`` loads enough stored candles, runs the registered strategy,
  and persists the decision (idempotent per candle).

Decisions are evidence only — this layer never submits orders, and
config changes apply at the next completed-candle evaluation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import cast

from trendbot.database.repositories import (
    CandleRepository,
    SignalRepository,
    StrategyConfigRepository,
)
from trendbot.database.session import Database
from trendbot.market_data.granularity import granularity_for_timeframe, granularity_seconds
from trendbot.strategies.base import Strategy
from trendbot.strategies.config import (
    DONCHIAN_STRATEGY_NAME,
    STRATEGY_NAME,
    DonchianConfig,
    EmaRsiConfig,
    StrategyConfig,
    StrategyConfigError,
)
from trendbot.strategies.decisions import FLAT_POSITION, SignalType, StrategyDecision
from trendbot.strategies.registry import get_strategy


class StrategyNotConfiguredError(RuntimeError):
    """Raised when evaluation is requested before any config exists."""


class StrategyEngine:
    """Evaluates the registered baseline strategy over stored candles."""

    def __init__(self, database: Database) -> None:
        self._db = database
        self._configs = StrategyConfigRepository(database)
        self._signals = SignalRepository(database)
        self._candles = CandleRepository(database)

    def set_config(
        self,
        *,
        product_id: str,
        timeframe: str,
        fast_ema_period: int = 20,
        slow_ema_period: int = 50,
        rsi_period: int = 14,
        rsi_entry_ceiling: float = 70.0,
        rsi_exit_floor: float | None = None,
        entry_window_candles: int = 4,
        atr_period: int = 14,
        stop_atr_multiple: float | None = None,
        strategy_name: str = STRATEGY_NAME,
        entry_lookback: int = 20,
        exit_lookback: int = 10,
    ) -> dict[str, object]:
        """Validate and store a new active config version (plain errors on failure)."""
        # Audit D-2: the active config drives live paper evaluation, whose
        # finest candle is the 5-minute feed itself — a 1m config could
        # never produce candles live and used to idle silently. Reject it
        # here with a plain reason. Backtests over imported 1m history do
        # not go through set_config and remain available.
        if timeframe == "1m":
            raise StrategyConfigError(
                "Paper trading at 1m isn't available yet: the live feed "
                "records 5-minute candles, so 1-minute candles can't be "
                "derived live. Choose 5m, 15m, 1h, 4h, or 1d. "
                "(1m remains available for backtests over imported history.)"
            )
        # Sprint 27: build the config class matching the requested
        # strategy (EMA baseline default; Donchian breakout optional).
        built: StrategyConfig
        if strategy_name == DONCHIAN_STRATEGY_NAME:
            built = DonchianConfig(
                product_id=product_id,
                timeframe=timeframe,
                entry_lookback=entry_lookback,
                exit_lookback=exit_lookback,
            )
        elif strategy_name == STRATEGY_NAME:
            built = EmaRsiConfig(
                product_id=product_id,
                timeframe=timeframe,
                fast_ema_period=fast_ema_period,
                slow_ema_period=slow_ema_period,
                rsi_period=rsi_period,
                rsi_entry_ceiling=rsi_entry_ceiling,
                rsi_exit_floor=rsi_exit_floor,
                entry_window_candles=entry_window_candles,
                atr_period=atr_period,
                stop_atr_multiple=stop_atr_multiple,
            )
        else:
            raise StrategyConfigError(
                f"Unknown strategy {strategy_name!r}. "
                f"Available strategies: {STRATEGY_NAME}, {DONCHIAN_STRATEGY_NAME}."
            )
        config = built
        config.require_valid()
        strategy = self._strategy(strategy_name)
        strategy.validate_config(config)
        row = self._configs.save_active(
            name=strategy_name,
            config_json=config.to_dict(),
            config_hash=config.config_hash(),
        )
        return {
            "status": "saved",
            "name": strategy_name,
            "version": row.version,
            "config_hash": row.config_hash,
            "config": config.to_dict(),
        }

    def current_config(
        self, product_id: str | None = None, strategy_name: str = STRATEGY_NAME
    ) -> StrategyConfig | None:
        """The active configuration for ``product_id`` (Sprint 21), or None.

        Without a product, returns the primary config: BTC-USD's active
        config when one exists, else the latest active config overall
        (legacy single-product behavior).
        """
        if product_id is not None:
            row = self._configs.get_active(strategy_name, product_id)
            return self._config_from_row(row.name, row.config_json) if row is not None else None
        btc = self.current_config("BTC-USD", strategy_name)
        if btc is not None:
            return btc
        row = self._configs.get_active(strategy_name)
        if row is None:
            return None
        return self._config_from_row(row.name, row.config_json)

    def record_decision(self, decision: StrategyDecision) -> None:
        """Persist one decision made outside the manual evaluate endpoint.

        Used by the automated paper loop so the dashboard's decision history
        reflects what the loop actually decided (deduped per candle by the
        repository). The config row is resolved by the decision's hash; a
        missing row is saved as the active config, mirroring ``evaluate``.
        """
        # Resolve against the decision's own product+strategy (Sprint 21/27):
        # each product/strategy has its own active config row.
        config = self.current_config(decision.product_id, decision.strategy_name)
        if config is None or decision.config_hash != config.config_hash():
            return  # decision made under a different config; don't mislabel it
        config_row = self._configs.get_by_hash(
            decision.strategy_name, decision.config_hash
        )
        if config_row is None:
            config_row = self._configs.save_active(
                name=decision.strategy_name,
                config_json=config.to_dict(),
                config_hash=decision.config_hash,
            )
        self._signals.record(decision, strategy_config_id=config_row.id)

    def evaluate(
        self, product_id: str | None = None, timeframe: str | None = None
    ) -> StrategyDecision:
        """Evaluate the latest completed candle and persist the decision.

        ``product_id``/``timeframe`` overrides select which stored candle
        series to evaluate (per-product/per-timeframe instances); the
        indicator parameters always come from the active config. Repeated
        evaluation of the same candle does not duplicate signal rows.
        """
        primary = self.current_config()
        if primary is None:
            raise StrategyNotConfiguredError(
                "No strategy is configured yet. Set the strategy parameters first."
            )
        strategy = self._strategy()
        product = product_id or primary.product_id
        # Sprint 21: prefer the requested product's own active config;
        # fall back to the primary's parameters (legacy override behavior).
        config = self.current_config(product) or primary
        engine_timeframe = timeframe or config.timeframe
        granularity = granularity_for_timeframe(engine_timeframe)
        seconds = granularity_seconds(granularity)

        latest = self._candles.latest_complete_start(product, granularity)
        if latest is None:
            return self._no_data_decision(strategy, config, product, engine_timeframe)

        warmup = strategy.warmup_history(config)
        # The stored series has holes (feed gaps leave missing hours), so a
        # minimal span can come up short and every evaluation would report
        # insufficient_history (observed 2026-11-20 on the manual path — the
        # paper loop had the same bug). Take a 3x span, keep the newest
        # warmup window (audit S-2); the strategy refuses non-contiguous
        # windows with an explicit data_gap HOLD (audit D-1).
        span = warmup * 3
        window_start = latest - timedelta(seconds=span * seconds)
        candles = self._candles.get_range(
            product, granularity, window_start, latest + timedelta(seconds=1)
        )

        decision = strategy.evaluate(
            candles[-warmup:], config, position=FLAT_POSITION
        )
        if product_id is not None:
            decision = self._rebrand(decision, product_id, engine_timeframe)

        config_row = self._configs.get_by_hash(STRATEGY_NAME, decision.config_hash)
        if config_row is None:
            config_row = self._configs.save_active(
                name=STRATEGY_NAME,
                config_json=config.to_dict(),
                config_hash=decision.config_hash,
            )
        self._signals.record(decision, strategy_config_id=config_row.id)
        return decision

    def recent_signals(
        self, product_id: str, timeframe: str, limit: int = 20
    ) -> list[dict[str, object]]:
        granularity = granularity_for_timeframe(timeframe)
        rows = self._signals.recent(product_id, granularity, limit)
        return [
            {
                "candle_time": row.candle_start_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "decision": row.decision,
                "reason_code": row.reason_code,
                "explanation": row.explanation,
                "strategy_version": row.strategy_version,
                "config_hash": row.config_hash,
            }
            for row in rows
        ]

    def _strategy(self, name: str = STRATEGY_NAME) -> Strategy:
        return get_strategy(name)

    @staticmethod
    def _config_from_row(name: str, config_json: dict[str, object]) -> StrategyConfig:
        if name == DONCHIAN_STRATEGY_NAME:
            return DonchianConfig(
                product_id=cast(str, config_json["product_id"]),
                timeframe=cast(str, config_json["timeframe"]),
                entry_lookback=cast(int, config_json.get("entry_lookback", 20)),
                exit_lookback=cast(int, config_json.get("exit_lookback", 10)),
            )
        return EmaRsiConfig(
            product_id=cast(str, config_json["product_id"]),
            timeframe=cast(str, config_json["timeframe"]),
            fast_ema_period=cast(int, config_json["fast_ema_period"]),
            slow_ema_period=cast(int, config_json["slow_ema_period"]),
            rsi_period=cast(int, config_json["rsi_period"]),
            rsi_entry_ceiling=cast(float, config_json["rsi_entry_ceiling"]),
            rsi_exit_floor=cast("float | None", config_json.get("rsi_exit_floor")),
            # Rows stored before Sprint 17 lack the field; default matches
            # EmaRsiConfig's own default so old rows stay readable.
            entry_window_candles=cast(int, config_json.get("entry_window_candles", 4)),
            atr_period=cast(int, config_json.get("atr_period", 14)),
            stop_atr_multiple=cast(
                "float | None", config_json.get("stop_atr_multiple")
            ),
        )

    @staticmethod
    def _rebrand(
        decision: StrategyDecision, product_id: str, timeframe: str
    ) -> StrategyDecision:
        """Re-point a decision at the requested product/timeframe instance."""
        return StrategyDecision(
            product_id=product_id,
            timeframe=timeframe,
            candle_time=decision.candle_time,
            signal=decision.signal,
            reason_code=decision.reason_code,
            explanation=decision.explanation,
            indicator_values=decision.indicator_values,
            strategy_name=decision.strategy_name,
            strategy_version=decision.strategy_version,
            config_hash=decision.config_hash,
        )

    @staticmethod
    def _no_data_decision(
        strategy: Strategy, config: StrategyConfig, product_id: str, timeframe: str
    ) -> StrategyDecision:
        return StrategyDecision(
            product_id=product_id,
            timeframe=timeframe,
            candle_time=datetime.now(UTC),
            signal=SignalType.HOLD,
            reason_code="no_data",
            explanation=(
                f"No completed candles stored for {product_id} at {timeframe} yet. "
                f"Import history or wait for the live feed (need at least "
                f"{strategy.required_history(config)} candles before signals)."
            ),
            indicator_values={},
            strategy_name=strategy.name,
            strategy_version=strategy.version,
            config_hash=config.config_hash(),
        )
