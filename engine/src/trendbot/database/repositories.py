"""Repositories: the only write path into durable state (architecture.md §14).

Repositories own the mapping between domain types (``market_data``,
``exchange``) and rows, and use the database's transactional sessions.
Replayed/duplicate inserts are deduplicated at the storage boundary via
unique constraints (ON CONFLICT DO NOTHING), never by "check then insert".
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol, cast

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult

from trendbot.database.models import (
    AppSetting,
    BacktestRun,
    BacktestTrade,
    CandleRecord,
    EngineEvent,
    ExchangeOrder,
    FillRecord,
    OrderIntent,
    Position,
    RiskEvent,
    Signal,
    StrategyConfig,
    utc_now,
)
from trendbot.database.session import Database
from trendbot.exchange.types import Fill
from trendbot.market_data.candles import Candle
from trendbot.strategies.decisions import StrategyDecision


class TradeRecordLike(Protocol):
    """Structural view of a backtest trade for persistence."""

    @property
    def entry_time(self) -> datetime: ...

    @property
    def exit_time(self) -> datetime: ...

    @property
    def entry_price(self) -> Decimal: ...

    @property
    def exit_price(self) -> Decimal: ...

    @property
    def base_size(self) -> Decimal: ...

    @property
    def entry_notional(self) -> Decimal: ...

    @property
    def fee_entry(self) -> Decimal: ...

    @property
    def fee_exit(self) -> Decimal: ...

    @property
    def pnl_quote(self) -> Decimal: ...

    @property
    def note(self) -> str: ...


def fill_entry_key(fill: Fill) -> str:
    """Composite storage identity for a fill (documented, stable format).

    The exchange-side ``entry_id`` from the verified fills schema is not
    carried on the typed ``Fill`` yet (added with the reconciliation
    sprint), so the identity combines the two immutable ids we have.
    """
    return f"{fill.exchange_order_id}:{fill.trade_id}"


class CandleRepository:
    """Persists validated candles; duplicates are safely skipped."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def upsert_many(self, candles: list[Candle], *, source: str = "exchange") -> int:
        """Insert candles, skipping duplicates on the unique candle key.

        Returns the number of newly stored candles. Dedup happens inside
        the database (``uq_candle_key``), so a replayed import never
        duplicates rows.
        """
        if not candles:
            return 0
        inserted = 0
        with self._db.session() as session:
            for candle in candles:
                statement = (
                    sqlite_insert(CandleRecord)
                    .values(
                        product_id=candle.product_id,
                        granularity=candle.granularity,
                        start_time=candle.start_time,
                        open=candle.open,
                        high=candle.high,
                        low=candle.low,
                        close=candle.close,
                        volume=candle.volume,
                        is_complete=candle.is_complete,
                        source=source,
                    )
                    .on_conflict_do_nothing(
                        index_elements=["product_id", "granularity", "start_time"]
                    )
                )
                inserted += int(
                    cast("CursorResult[Any]", session.execute(statement)).rowcount or 0
                )
        return inserted

    def get_range(
        self, product_id: str, granularity: str, start: datetime, end: datetime
    ) -> list[Candle]:
        """Return candles with ``start_time`` in ``[start, end)``, oldest first."""
        with self._db.session() as session:
            rows = session.scalars(
                select(CandleRecord)
                .where(
                    CandleRecord.product_id == product_id,
                    CandleRecord.granularity == granularity,
                    CandleRecord.start_time >= start,
                    CandleRecord.start_time < end,
                )
                .order_by(CandleRecord.start_time)
            ).all()
        return [
            Candle(
                product_id=row.product_id,
                granularity=row.granularity,
                start_time=row.start_time,
                open=row.open,
                high=row.high,
                low=row.low,
                close=row.close,
                volume=row.volume,
                is_complete=row.is_complete,
            )
            for row in rows
        ]

    def count(self) -> int:
        with self._db.session() as session:
            return int(session.scalar(select(func.count()).select_from(CandleRecord)) or 0)

    def latest_start(self, product_id: str, granularity: str) -> datetime | None:
        """Newest stored candle start for the product/timeframe (freshness)."""
        with self._db.session() as session:
            return session.scalar(
                select(CandleRecord.start_time)
                .where(
                    CandleRecord.product_id == product_id,
                    CandleRecord.granularity == granularity,
                )
                .order_by(CandleRecord.start_time.desc())
                .limit(1)
            )

    def latest_complete_start(self, product_id: str, granularity: str) -> datetime | None:
        """Newest stored **complete** candle start (freshness gate input)."""
        with self._db.session() as session:
            return session.scalar(
                select(CandleRecord.start_time)
                .where(
                    CandleRecord.product_id == product_id,
                    CandleRecord.granularity == granularity,
                    CandleRecord.is_complete.is_(True),
                )
                .order_by(CandleRecord.start_time.desc())
                .limit(1)
            )

    def oldest_start(self, product_id: str, granularity: str) -> datetime | None:
        """Oldest stored candle start for the product/timeframe."""
        with self._db.session() as session:
            return session.scalar(
                select(CandleRecord.start_time)
                .where(
                    CandleRecord.product_id == product_id,
                    CandleRecord.granularity == granularity,
                )
                .order_by(CandleRecord.start_time.asc())
                .limit(1)
            )


class FillRepository:
    """Idempotent fill storage keyed on the composite fill identity."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def record_fill(self, fill: Fill) -> bool:
        """Store one confirmed fill. Returns True if newly recorded.

        Replayed fill events (same identity) return False and never
        double-count (roadmap Sprint 2 verification).
        """
        statement = (
            sqlite_insert(FillRecord)
            .values(
                entry_id=fill_entry_key(fill),
                trade_id=fill.trade_id,
                exchange_order_id=fill.exchange_order_id,
                product_id=fill.product_id,
                side=fill.side.value,
                price=fill.price,
                size=fill.size,
                commission=fill.commission,
                trade_time=fill.trade_time,
            )
            .on_conflict_do_nothing(index_elements=["entry_id"])
        )
        with self._db.session() as session:
            result = cast("CursorResult[Any]", session.execute(statement))
            return int(result.rowcount or 0) == 1

    def list_ordered(self, product_id: str | None = None) -> list[FillRecord]:
        """All fills chronologically (Sprint 28 trade-history pairing)."""
        with self._db.session() as session:
            stmt = select(FillRecord).order_by(FillRecord.trade_time, FillRecord.id)
            if product_id is not None:
                stmt = stmt.where(FillRecord.product_id == product_id)
            return list(session.scalars(stmt))


class EngineEventRepository:
    """Append-only lifecycle/health events with optional idempotency."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def append(
        self,
        *,
        event_type: str,
        component: str,
        message: str,
        detail: dict[str, object] | None = None,
        correlation_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> int:
        """Append one event and return its row id.

        When ``dedupe_key`` is set and already exists, the existing
        event's id is returned and nothing new is stored.
        """
        with self._db.session() as session:
            if dedupe_key is not None:
                existing = session.scalar(
                    select(EngineEvent.id).where(EngineEvent.dedupe_key == dedupe_key)
                )
                if existing is not None:
                    return int(existing)
            row = EngineEvent(
                event_type=event_type,
                component=component,
                message=message,
                detail=detail,
                correlation_id=correlation_id,
                dedupe_key=dedupe_key,
            )
            session.add(row)
            session.flush()
            return int(row.id)


class SettingsRepository:
    """Non-secret application settings as string key/value pairs."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def get(self, key: str, default: str | None = None) -> str | None:
        with self._db.session() as session:
            row = session.get(AppSetting, key)
        return default if row is None else row.value

    def set(self, key: str, value: str) -> None:
        statement = (
            sqlite_insert(AppSetting)
            .values(key=key, value=value, updated_at=utc_now())
            .on_conflict_do_update(
                index_elements=["key"], set_={"value": value, "updated_at": utc_now()}
            )
        )
        with self._db.session() as session:
            session.execute(statement)


class StrategyConfigRepository:
    """Versioned strategy configurations, one active per (name, product).

    Sprint 21 (audit P-1): multiple products may each have an active
    configuration under the same strategy name. The active product is
    parsed from ``config_json["product_id"]`` (no schema change);
    ``product_id=None`` keeps the legacy latest-active semantics.
    """

    def __init__(self, database: Database) -> None:
        self._db = database

    @staticmethod
    def _row_product(row: StrategyConfig) -> str | None:
        value = row.config_json.get("product_id") if isinstance(row.config_json, dict) else None
        return value if isinstance(value, str) else None

    def get_active(self, name: str, product_id: str | None = None) -> StrategyConfig | None:
        with self._db.session() as session:
            rows = list(
                session.scalars(
                    select(StrategyConfig)
                    .where(StrategyConfig.name == name, StrategyConfig.is_active.is_(True))
                    .order_by(StrategyConfig.version.desc())
                )
            )
            if product_id is None:
                return rows[0] if rows else None
            for row in rows:  # newest first
                if self._row_product(row) == product_id:
                    return row
            return None

    def get_by_hash(self, name: str, config_hash: str) -> StrategyConfig | None:
        with self._db.session() as session:
            return session.scalars(
                select(StrategyConfig).where(
                    StrategyConfig.name == name,
                    StrategyConfig.config_hash == config_hash,
                )
            ).first()

    def save_active(
        self, name: str, config_json: dict[str, Any], config_hash: str
    ) -> StrategyConfig:
        """Store a new active version; identical content reactivates its row.

        Previous versions stay as history. Re-saving identical content does
        not create a duplicate row (same content = same version).
        """
        with self._db.session() as session:
            existing = session.scalars(
                select(StrategyConfig).where(
                    StrategyConfig.name == name,
                    StrategyConfig.config_hash == config_hash,
                )
            ).first()
            # Sprint 21: deactivate only the same product's active row(s);
            # other products' actives stay live (multi-product paper).
            new_product = (
                config_json.get("product_id") if isinstance(config_json, dict) else None
            )
            for row in session.scalars(
                select(StrategyConfig).where(
                    StrategyConfig.name == name, StrategyConfig.is_active.is_(True)
                )
            ):
                if new_product is None or self._row_product(row) in (new_product, None):
                    row.is_active = False
            if existing is not None:
                existing.is_active = True
                return existing
            latest_version = session.scalar(
                select(func.max(StrategyConfig.version)).where(StrategyConfig.name == name)
            )
            row = StrategyConfig(
                name=name,
                version=int(latest_version or 0) + 1,
                config_hash=config_hash,
                config_json=config_json,
                is_active=True,
            )
            session.add(row)
            session.flush()
            return row

    def get_or_create(
        self, name: str, config_json: dict[str, Any], config_hash: str
    ) -> StrategyConfig:
        """Fetch the row for this content, creating an (inactive) one if needed.

        Used by backtests: recording a run must never change the user's
        active configuration.
        """
        with self._db.session() as session:
            existing = session.scalars(
                select(StrategyConfig).where(
                    StrategyConfig.name == name,
                    StrategyConfig.config_hash == config_hash,
                )
            ).first()
            if existing is not None:
                return existing
            latest_version = session.scalar(
                select(func.max(StrategyConfig.version)).where(StrategyConfig.name == name)
            )
            row = StrategyConfig(
                name=name,
                version=int(latest_version or 0) + 1,
                config_hash=config_hash,
                config_json=config_json,
                is_active=False,
            )
            session.add(row)
            session.flush()
            return row


class SignalRepository:
    """Signal persistence, idempotent per candle (uq_signal_per_candle)."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def record(self, decision: StrategyDecision, strategy_config_id: int) -> int | None:
        """Store one decision; returns None when this candle already has one."""
        from datetime import UTC, datetime

        from trendbot.market_data.granularity import granularity_for_timeframe

        with self._db.session() as session:
            existing = session.scalar(
                select(Signal.id).where(
                    Signal.product_id == decision.product_id,
                    Signal.granularity == granularity_for_timeframe(decision.timeframe),
                    Signal.config_hash == decision.config_hash,
                    Signal.candle_start_time == decision.candle_time,
                )
            )
            if existing is not None:
                return None
            row = Signal(
                product_id=decision.product_id,
                granularity=granularity_for_timeframe(decision.timeframe),
                strategy_config_id=strategy_config_id,
                candle_start_time=decision.candle_time,
                decision=decision.signal.value,
                reason_code=decision.reason_code,
                explanation=decision.explanation,
                indicator_values=dict(decision.indicator_values),
                strategy_version=decision.strategy_version,
                config_hash=decision.config_hash,
                decided_at=datetime.now(UTC),
            )
            session.add(row)
            session.flush()
            return int(row.id)

    def recent(self, product_id: str, granularity: str, limit: int = 20) -> list[Signal]:
        with self._db.session() as session:
            return list(
                session.scalars(
                    select(Signal)
                    .where(Signal.product_id == product_id, Signal.granularity == granularity)
                    .order_by(Signal.candle_start_time.desc(), Signal.id.desc())
                    .limit(limit)
                ).all()
            )


class BacktestRepository:
    """Persistence for simulation runs and their trade ledgers."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def record_run(
        self,
        *,
        strategy_config_id: int,
        product_id: str,
        timeframe: str,
        start_time: datetime,
        end_time: datetime,
        assumptions: dict[str, object],
        metrics: dict[str, object],
    ) -> int:
        """Store one simulation run header; returns its id."""
        from trendbot.market_data.granularity import granularity_for_timeframe

        with self._db.session() as session:
            row = BacktestRun(
                strategy_config_id=strategy_config_id,
                product_id=product_id,
                granularity=granularity_for_timeframe(timeframe),
                start_time=start_time,
                end_time=end_time,
                assumptions=assumptions,
                metrics=metrics,
            )
            session.add(row)
            session.flush()
            return int(row.id)

    def record_trade(self, run_id: int, trade: TradeRecordLike) -> None:
        """Append one ledger entry for a run (side always long in this model)."""
        with self._db.session() as session:
            session.add(
                BacktestTrade(
                    backtest_run_id=run_id,
                    side="long",
                    entry_time=trade.entry_time,
                    exit_time=trade.exit_time,
                    entry_price=trade.entry_price,
                    exit_price=trade.exit_price,
                    size=trade.base_size,
                    fees=trade.fee_entry + trade.fee_exit,
                    pnl=trade.pnl_quote,
                    reason=trade.note or "simulated",
                )
            )

    def list_runs(self, limit: int = 20) -> list[BacktestRun]:
        with self._db.session() as session:
            return list(
                session.scalars(
                    select(BacktestRun)
                    .order_by(BacktestRun.id.desc())
                    .limit(limit)
                ).all()
            )

    def trades_for(self, run_id: int) -> list[BacktestTrade]:
        with self._db.session() as session:
            return list(
                session.scalars(
                    select(BacktestTrade)
                    .where(BacktestTrade.backtest_run_id == run_id)
                    .order_by(BacktestTrade.entry_time)
                ).all()
            )


class OrderIntentRepository:
    """Durable order intents: persisted before any network submission."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def create(
        self,
        *,
        client_order_id: str,
        product_id: str,
        side: str,
        order_kind: str = "limit",
        base_size: Decimal | None = None,
        quote_size: Decimal | None = None,
        limit_price: Decimal | None = None,
        account_kind: str = "paper",
    ) -> OrderIntent | None:
        """Persist one intent; returns None when the id already exists."""
        with self._db.session() as session:
            existing = session.scalar(
                select(OrderIntent).where(OrderIntent.client_order_id == client_order_id)
            )
            if existing is not None:
                return None
            row = OrderIntent(
                client_order_id=client_order_id,
                product_id=product_id,
                side=side,
                order_kind=order_kind,
                base_size=base_size,
                quote_size=quote_size,
                limit_price=limit_price,
                state="created",
                account_kind=account_kind,
            )
            session.add(row)
            session.flush()
            return row

    def get(self, client_order_id: str) -> OrderIntent | None:
        with self._db.session() as session:
            return session.scalars(
                select(OrderIntent).where(OrderIntent.client_order_id == client_order_id)
            ).first()

    def mark(
        self, client_order_id: str, new_state: str, *, risk_reason: str | None = None
    ) -> OrderIntent:
        """Validate and persist one state transition (state machine enforced)."""
        from trendbot.execution.state_machine import validate_transition

        with self._db.session() as session:
            row = session.scalars(
                select(OrderIntent).where(OrderIntent.client_order_id == client_order_id)
            ).first()
            if row is None:
                raise KeyError(f"Unknown order intent {client_order_id!r}.")
            validate_transition(row.state, new_state)
            row.state = new_state
            if risk_reason is not None:
                row.risk_decision = "rejected"
                row.risk_reason = risk_reason
            session.flush()
            return row

    def list_unresolved(self) -> list[OrderIntent]:
        from trendbot.execution.state_machine import is_unresolved

        with self._db.session() as session:
            rows = list(session.scalars(select(OrderIntent)).all())
        return [row for row in rows if is_unresolved(row.state)]


class ExchangeOrderRepository:
    """Maps local intents to exchange order ids and statuses."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def record(
        self,
        *,
        client_order_id: str,
        exchange_order_id: str,
        product_id: str,
        side: str,
        status: str,
    ) -> None:
        with self._db.session() as session:
            existing = session.scalar(
                select(ExchangeOrder).where(
                    ExchangeOrder.exchange_order_id == exchange_order_id
                )
            )
            if existing is not None:
                existing.status = status
                existing.synced_at = utc_now()
                return
            intent = session.scalars(
                select(OrderIntent).where(OrderIntent.client_order_id == client_order_id)
            ).first()
            session.add(
                ExchangeOrder(
                    exchange_order_id=exchange_order_id,
                    client_order_id=client_order_id,
                    order_intent_id=intent.id if intent else None,
                    product_id=product_id,
                    side=side,
                    status=status,
                )
            )

    def exchange_id_for(self, client_order_id: str) -> str | None:
        with self._db.session() as session:
            return session.scalar(
                select(ExchangeOrder.exchange_order_id).where(
                    ExchangeOrder.client_order_id == client_order_id
                )
            )

    def by_exchange_id(self, exchange_order_id: str) -> ExchangeOrder | None:
        """Fetch one mapped exchange order (Sprint 28 attribution chain)."""
        with self._db.session() as session:
            return session.scalars(
                select(ExchangeOrder).where(
                    ExchangeOrder.exchange_order_id == exchange_order_id
                )
            ).first()


class PositionRepository:
    """Position snapshots derived from confirmed fills (exchange truth wins)."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def apply_fill(self, fill: Fill, account_kind: str = "paper") -> Position:
        """Apply one confirmed fill to the position snapshot.

        BUY fills accumulate; SELL fills reduce (never below zero). The
        average entry price updates only on accumulations. Sprint 27:
        ``account_kind`` scopes the row ('paper' default preserves all
        existing callers; Donchian paper passes 'donchian').
        """
        with self._db.session() as session:
            row = session.scalars(
                select(Position).where(
                    Position.product_id == fill.product_id,
                    Position.account_kind == account_kind,
                )
            ).first()
            if row is None:
                row = Position(
                    product_id=fill.product_id,
                    account_kind=account_kind,
                    side="flat",
                    size=Decimal(0),
                )
                session.add(row)
            if fill.side.value == "buy":
                previous = row.size or Decimal(0)
                total = previous + fill.size
                row.average_entry_price = (
                    ((row.average_entry_price or Decimal(0)) * previous + fill.price * fill.size)
                    / total
                    if total > 0
                    else None
                )
                row.size = total
                row.side = "long" if total > 0 else "flat"
            else:
                remaining = max((row.size or Decimal(0)) - fill.size, Decimal(0))
                row.size = remaining
                row.side = "long" if remaining > 0 else "flat"
            row.updated_at = utc_now()
            session.flush()
            return row

    def get(self, product_id: str, account_kind: str = "paper") -> Position | None:
        with self._db.session() as session:
            return session.scalars(
                select(Position).where(
                    Position.product_id == product_id,
                    Position.account_kind == account_kind,
                )
            ).first()

    def open_positions(self, account_kind: str = "paper") -> list[Position]:
        with self._db.session() as session:
            rows = list(
                session.scalars(
                    select(Position).where(Position.account_kind == account_kind)
                )
            )
        return [row for row in rows if (row.size or Decimal(0)) > 0]


class RiskRepository:
    """Persisted risk decisions, rejections, and kill-switch events."""

    def __init__(self, database: Database) -> None:
        self._db = database

    def record(
        self,
        *,
        event_kind: str,
        product_id: str | None = None,
        detail: dict[str, object] | None = None,
    ) -> int:
        with self._db.session() as session:
            row = RiskEvent(event_kind=event_kind, product_id=product_id, detail=detail)
            session.add(row)
            session.flush()
            return int(row.id)

    def count_for(self, event_kind: str) -> int:
        with self._db.session() as session:
            return int(
                session.scalar(
                    select(func.count()).select_from(RiskEvent).where(
                        RiskEvent.event_kind == event_kind
                    )
                )
                or 0
            )
