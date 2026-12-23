"""The automated paper-trading loop (Sprint 15).

This is the wiring that makes the engine trade on its own: an asyncio task
that, every cycle —

1. derives newly completed candles for every derivable timeframe
   (15m/1h/4h/1d, Sprint 18) from the 5-minute feed, so any saved
   timeframe has data to evaluate;
2. reads each product's active strategy config and (re)builds a
   ``PaperTradingEngine`` per configured product whenever its config
   changes (Sprint 21) — account state lives in the database and
   ``recover()`` adopts it, so a rebuild is restart-safe;
3. calls ``process_once()`` per engine, which evaluates the newest
   completed candle and runs the full pipeline (risk gate → order intent
   → simulated fill). Cash and exposure caps are shared across products.

Trading modes (normal/paused/stopped/emergency) gate inside the engine per
candle; the loop itself always runs so equity tracking continues. A saved
config whose timeframe cannot be derived live (1m — finer than the feed)
fails loudly with a status error instead of idling silently (audit D-2).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from trendbot.application.strategy_engine import StrategyEngine
from trendbot.backtesting.assumptions import FILL_MODEL_LIMIT_TOUCH, FeeAssumptions
from trendbot.database.repositories import CandleRepository, EngineEventRepository
from trendbot.database.session import Database
from trendbot.exchange.fake import FakeExchangeAdapter
from trendbot.market_data.granularity import (
    bucket_floor,
    granularity_for_timeframe,
    granularity_seconds,
)
from trendbot.market_data.importer import CandleImporter
from trendbot.market_data.rollup import DERIVABLE_TARGETS, HourlyRollupService
from trendbot.market_data.source import build_fetch_page
from trendbot.notifications import NotificationService
from trendbot.paper.engine import PaperStatus, PaperTradingEngine
from trendbot.strategies.config import DONCHIAN_STRATEGY_NAME, STRATEGY_NAME

# Sprint 27: paper account kinds paired with their strategy. Each kind
# has fully separate simulated cash/positions (local simulation only —
# no exchange account involved).
_ACCOUNT_STRATEGIES: tuple[tuple[str, str], ...] = (
    ("paper", STRATEGY_NAME),
    ("donchian", DONCHIAN_STRATEGY_NAME),
)


class PaperLoopRunner:
    """Drives the paper pipeline on an interval; rebuilds on config changes."""

    def __init__(
        self,
        database: Database,
        *,
        status: PaperStatus | None = None,
        notifier: NotificationService | None = None,
        products: tuple[str, ...] = ("BTC-USD", "ETH-USD"),
        poll_seconds: float = 2.0,
        now_provider: Callable[[], datetime] | None = None,
        assumptions: FeeAssumptions | None = None,
        native_bucket_backfill: bool = True,
    ) -> None:
        self._database = database
        self._strategy_engine = StrategyEngine(database)
        self._rollup = HourlyRollupService(database)
        # Sprint 21: ONE fake exchange per runner session, shared by all
        # product engines. Per-engine fakes collide on deterministic IDs
        # (fake-000001 / trade-1) in the shared ledger, silently deduping
        # the second product's fills as duplicates.
        self._adapter = FakeExchangeAdapter()
        self._notifier = notifier
        self._products = products
        self._poll_seconds = poll_seconds
        # Injectable clock for tests; production uses the real UTC clock via
        # engine.process_once()'s own default.
        self._now_provider = now_provider
        # Sprint 20: production paper entries rest as maker limits
        # (adopted on walk-forward evidence); tests may pass market
        # assumptions explicitly.
        self._assumptions = assumptions or FeeAssumptions(
            fill_model=FILL_MODEL_LIMIT_TOUCH
        )
        # Sprint 30: native-bucket backfill is on in production; tests
        # driving synthetic cycles disable it (no network in unit tests).
        self._native_bucket_backfill = native_bucket_backfill
        self.status = status or PaperStatus()
        # Sprint 21/27: one engine (and status) per (account, product).
        # ``self._engine`` remains as the EMA-primary alias for
        # compatibility with existing callers/tests.
        self._engines: dict[tuple[str, str], PaperTradingEngine] = {}
        self._statuses: dict[tuple[str, str], PaperStatus] = {}
        self._engine: PaperTradingEngine | None = None
        self._stop_requested = False
        self._config_error_hashes: dict[str, str] = {}

    async def run(self) -> None:
        self._stop_requested = False
        try:
            while not self._stop_requested:
                await asyncio.sleep(self._poll_seconds)
                try:
                    # The cycle does synchronous SQLite work; running it in a
                    # worker thread keeps the event loop (API, health checks,
                    # feed) responsive even under writer contention.
                    await asyncio.to_thread(self.cycle)
                except Exception as exc:  # noqa: BLE001 - the loop must survive
                    self.status.details["last_error"] = str(exc)
                    if self._notifier is not None:
                        self._notifier.problem(
                            "paper_loop_error",
                            f"The paper trading loop hit an error: {exc}",
                        )
        finally:
            self.status.running = False

    def stop(self) -> None:
        self._stop_requested = True

    def _backfill_missing_buckets(self, product_id: str, target: str) -> None:
        """Fetch native candles for derived buckets the 5m rollup cannot form.

        Coinbase occasionally has holes in its own 5-minute series; the
        rollup (correctly) refuses to fabricate those buckets, but the
        native 1h/1d candles exist. Backfill only the missing buckets in
        the last 7 days (≤7 per cycle), best-effort with event logging.
        """
        seconds = granularity_seconds(target)
        now = datetime.now(UTC)
        horizon = now - timedelta(days=7)
        repo = CandleRepository(self._database)
        stored = {
            c.start_time
            for c in repo.get_range(product_id, target, horizon, now)
            if c.is_complete
        }
        missing: list[datetime] = []
        bucket = bucket_floor(horizon, seconds)
        last = bucket_floor(now - timedelta(seconds=seconds), seconds)
        while bucket <= last:
            if bucket not in stored:
                missing.append(bucket)
            bucket += timedelta(seconds=seconds)
        missing = [b for b in missing if b < now][:7]
        if not missing:
            return
        timeframe = {
            "FIFTEEN_MINUTE": "15m",
            "ONE_HOUR": "1h",
            "FOUR_HOUR": "4h",
            "ONE_DAY": "1d",
        }[target]
        try:
            fetch = build_fetch_page(self._database, product_id, timeframe)
            for bucket_start in missing:
                CandleImporter(self._database).import_history(
                    fetch_page=fetch,
                    product_id=product_id,
                    timeframe=timeframe,
                    start=bucket_start,
                    end=bucket_start + timedelta(seconds=seconds),
                )
        except Exception as exc:  # noqa: BLE001 - loop must survive
            self._record_runner_event(
                "native_bucket_backfill_failed",
                f"Native {timeframe} backfill failed for {product_id}: {exc or repr(exc)}",
            )

    def _record_runner_event(self, event_type: str, message: str) -> None:
        try:
            EngineEventRepository(self._database).append(
                event_type=event_type,
                component="paper_loop",
                message=message,
                dedupe_key=None,
            )
        except Exception:  # noqa: BLE001 - events are best-effort
            pass

    def cycle(self) -> str | None:
        """One unit of work: rollup + per-product config sync + processing."""
        # Derive every live timeframe from the 5-minute feed (Sprint 18):
        # 15m/1h/4h/1d all have data whatever the saved configs ask for.
        # Sprint 30: buckets that still cannot form (Coinbase-side 5m
        # holes — REST has no 5m candles there) are backfilled natively.
        for product_id in self._products:
            for target in DERIVABLE_TARGETS:
                self._rollup.rollup(product_id, target_granularity=target)
                if self._native_bucket_backfill:
                    self._backfill_missing_buckets(product_id, target)

        # Clear last cycle's per-product config errors; re-added below.
        for key in [k for k in self.status.details if k.startswith("config_error")]:
            self.status.details.pop(key, None)

        results: dict[str, str] = {}
        primary_status: PaperStatus | None = None
        any_engine = False
        for kind, strategy_name in _ACCOUNT_STRATEGIES:
            for product_id in self._products:
                config = self._strategy_engine.current_config(product_id, strategy_name)
                if config is None:
                    continue  # not configured for this account+product

                # Audit D-2 (per account+product): a config saved before
                # the set_config guard must never idle silently. Finer
                # than the feed (1m) cannot be derived; surface a loud
                # config error for THIS slot without stopping others.
                granularity = granularity_for_timeframe(config.timeframe)
                if granularity not in ("FIVE_MINUTE", *DERIVABLE_TARGETS):
                    message = (
                        f"Paper trading {product_id} at {config.timeframe} isn't "
                        "available: the live feed records 5-minute candles, so "
                        "1-minute candles can't be derived live. Choose 5m, 15m, "
                        "1h, 4h, or 1d in the strategy settings."
                    )
                    err_key = (
                        f"config_error:{product_id}"
                        if kind == "paper"
                        else f"config_error:{kind}:{product_id}"
                    )
                    self.status.details[err_key] = message
                    self.status.details.setdefault("config_error", message)
                    hash_key = f"{kind}:{product_id}"
                    if self._config_error_hashes.get(hash_key) != config.config_hash():
                        self._config_error_hashes[hash_key] = config.config_hash()
                        if self._notifier is not None:
                            self._notifier.problem("paper_config_error", message)
                    continue

                any_engine = True
                engine_key = (kind, product_id)
                status = self._statuses.setdefault(engine_key, PaperStatus())
                if kind == "paper" and primary_status is None:
                    primary_status = status
                engine = self._engines.get(engine_key)
                if engine is None or engine.config.config_hash() != config.config_hash():
                    # New/changed strategy for this slot: discard its
                    # in-memory window and rebuild. Positions and cash
                    # persist per account in the database.
                    engine = PaperTradingEngine(
                        self._database,
                        self._adapter,
                        product_id=config.product_id,
                        timeframe=config.timeframe,
                        config=config,
                        account_kind=kind,
                        assumptions=self._assumptions,
                        status=status,
                        notifier=self._notifier,
                        signal_recorder=self._strategy_engine.record_decision,
                    )
                    engine.recover()
                    self._engines[engine_key] = engine
                    self.status.details["last_config_change"] = (
                        f"{kind}:{product_id} strategy config "
                        f"{config.config_hash()[:12]}… active"
                    )
                result = engine.process_once(
                    now=self._now_provider() if self._now_provider else None
                )
                if result:
                    label = product_id if kind == "paper" else f"{kind}:{product_id}"
                    results[label] = result

        # Primary alias for legacy callers/tests (first EMA-configured product).
        self._engine = next(
            (
                self._engines[("paper", p)]
                for p in self._products
                if ("paper", p) in self._engines
            ),
            None,
        )
        if primary_status is None and self._statuses:
            primary_status = next(iter(self._statuses.values()))
        if not any_engine:
            self.status.running = False
            return None
        self.status.running = True
        if primary_status is not None:
            self._refresh_aggregate(primary_status)
        if not results:
            return None
        if len(results) == 1:
            return next(iter(results.values()))
        return "; ".join(f"{pid}: {text}" for pid, text in results.items())

    def _refresh_aggregate(self, primary: PaperStatus) -> None:
        """Mirror primary fields + true total equity into the shared status.

        Legacy snapshot fields keep their single-product meaning (primary
        product); equity/session_pnl are corrected to cover every engine
        (shared cash counted once), and per-product summaries ride in
        ``details["by_product"]`` (Sprint 21, backward compatible).
        """
        from decimal import Decimal, InvalidOperation

        def dec(value: str) -> Decimal:
            try:
                return Decimal(value)
            except (InvalidOperation, ValueError):
                return Decimal(0)

        self.status.cash = primary.cash
        self.status.position_size = primary.position_size
        self.status.position_side = primary.position_side
        self.status.last_decision = primary.last_decision
        self.status.last_decision_reason = primary.last_decision_reason
        self.status.last_processed_candle = primary.last_processed_candle
        self.status.pending = primary.pending
        self.status.processed_candles = primary.processed_candles
        self.status.mode = primary.mode
        cash = dec(primary.cash)
        # Legacy aggregate covers the EMA ('paper') account only; the
        # Donchian account reports separately under details["accounts"].
        equities = [
            dec(s.equity)
            for (kind, _pid), s in self._statuses.items()
            if kind == "paper" and s.equity
        ]
        if equities:
            total = sum(equities, start=Decimal(0)) - cash * (len(equities) - 1)
            self.status.equity = str(total)
            try:
                starting = dec(primary.equity) - dec(primary.session_pnl)
                self.status.session_pnl = str(total - starting)
            except Exception:  # noqa: BLE001 - status is display-only
                self.status.session_pnl = primary.session_pnl
        for key, value in primary.details.items():
            self.status.details[key] = value
        def product_summary(s: PaperStatus) -> dict[str, object]:
            return {
                "position_size": s.position_size,
                "position_side": s.position_side,
                "equity": s.equity,
                "last_decision": s.last_decision,
                "last_decision_reason": s.last_decision_reason,
                "pending": s.pending,
                "last_processed_candle": s.last_processed_candle,
            }

        self.status.details["by_product"] = {
            pid: product_summary(s)
            for (kind, pid), s in self._statuses.items()
            if kind == "paper"
        }
        self.status.details["accounts"] = {
            kind: {
                "cash": next(
                    (
                        s.cash
                        for (k, _p), s in self._statuses.items()
                        if k == kind
                    ),
                    None,
                ),
                "by_product": {
                    pid: product_summary(s)
                    for (k, pid), s in self._statuses.items()
                    if k == kind
                },
            }
            for kind, _strategy in _ACCOUNT_STRATEGIES
            if any(k == kind for k, _p in self._statuses)
        }
