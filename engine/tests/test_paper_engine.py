"""Paper trading tests (roadmap Sprint 9 verification).

The crossover decision fires on the jump candle (index 50 in the fixture),
so candles are added progressively: seed the flat run, then feed the jump
candle (BUY decision), then the next candle (fill at its open).
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trendbot.backtesting.assumptions import FeeAssumptions
from trendbot.database import Database, upgrade_to_head
from trendbot.database.repositories import CandleRepository, PositionRepository
from trendbot.exchange.fake import FakeExchangeAdapter
from trendbot.exchange.types import Fill, OrderSide
from trendbot.market_data.candles import Candle
from trendbot.paper.account import PaperAccount, ResetNotConfirmedError
from trendbot.paper.engine import PaperTradingEngine
from trendbot.strategies.config import EmaRsiConfig

START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
HOURLY = timedelta(hours=1)


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "paper.db")
    upgrade_to_head(database)
    return database


@pytest.fixture()
def adapter() -> FakeExchangeAdapter:
    return FakeExchangeAdapter()


def candles_upto(count: int) -> list[Candle]:
    """49 candles at 60, one dip to 55 (index 49), then rises from 200."""
    closes = [Decimal(60)] * 49 + [Decimal(55)] + [
        Decimal(200 + index - 50) for index in range(50, count)
    ]
    return [
        Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + index * HOURLY,
            open=close,
            high=close + 1,
            low=close - 1,
            close=close,
            volume=Decimal(1),
        )
        for index, close in enumerate(closes[:count])
    ]


def make_engine(db: Database, adapter: FakeExchangeAdapter, **overrides) -> PaperTradingEngine:
    return PaperTradingEngine(
        db,
        adapter,
        config=EmaRsiConfig(product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0),
        assumptions=FeeAssumptions(fee_bps=100.0, slippage_bps=0.0),
        starting_quote=Decimal("1000"),
        position_size_quote=Decimal("500"),
        poll_seconds=0.0,
        **overrides,
    )


def step(db: Database, engine: PaperTradingEngine, count: int, *, now: datetime) -> str | None:
    """Add candles up to `count` total, then process once."""
    all_candles = candles_upto(count)
    stored = CandleRepository(db).get_range("BTC-USD", "ONE_HOUR", START, START + count * HOURLY)
    fresh = all_candles[len(stored):]
    if fresh:
        CandleRepository(db).upsert_many(fresh)
    return engine.process_once(now=now)


class TestPaperLoop:
    def test_buy_fills_at_next_open_with_fees(self, db, adapter):
        engine = make_engine(db, adapter)
        step(db, engine, 50, now=START + timedelta(hours=50))  # seed: flat + dip
        step(db, engine, 51, now=START + timedelta(hours=51))  # jump candle → BUY pending
        step(db, engine, 52, now=START + timedelta(hours=52))  # fill at open 201

        position = PositionRepository(db).get("BTC-USD")
        assert position is not None and position.size == Decimal("2.5")
        # Cash paid: base 2.5 × fill 201 = 502.5 notional + 1% fee (5.025).
        assert PaperAccount(db).cash() == Decimal("492.475")
        for row in PaperAccount(db).snapshots():
            assert row.account_kind == "paper"

    def test_fees_are_charged_on_entry(self, db, adapter):
        engine = make_engine(db, adapter)
        step(db, engine, 50, now=START + timedelta(hours=50))
        step(db, engine, 51, now=START + timedelta(hours=51))
        step(db, engine, 52, now=START + timedelta(hours=52))
        assert PaperAccount(db).cash() == Decimal("492.475")  # 1000 - 502.5 - 5.025


class TestExit:
    @staticmethod
    def seed_long_position(db: Database, adapter: FakeExchangeAdapter) -> PaperAccount:
        """Paper account with a long 2.5 position and 495 cash (post-entry)."""
        account = PaperAccount(db)
        account.ensure_session()
        account.apply_entry(Decimal("500"), Decimal("5"))
        from trendbot.database.repositories import ExchangeOrderRepository, FillRepository

        ExchangeOrderRepository(db).record(
            client_order_id="seed-intent",
            exchange_order_id="seed-000001",
            product_id="BTC-USD",
            side="buy",
            status="FILLED",
        )
        fill = Fill(
            exchange_order_id="seed-000001",
            trade_id="seed-trade-1",
            product_id="BTC-USD",
            side=OrderSide.BUY,
            price=Decimal("100"),
            size=Decimal("2.5"),
            commission=Decimal("5"),
            trade_time=datetime.now(UTC),
        )
        FillRepository(db).record_fill(fill)
        PositionRepository(db).apply_fill(fill)
        return account

    @staticmethod
    def crafted_bearish_window() -> list[Candle]:
        """50 candles at 65, then 50 — exact bearish cross on the 51st candle.

        The window must hold required_history (51) candles: 50 flat candles
        like both EMAs exactly at 65, so the drop to 50 is a guaranteed
        bearish transition on that candle.
        """
        candles = []
        for index in range(50):
            moment = START + index * HOURLY
            candles.append(
                Candle(
                    product_id="BTC-USD",
                    granularity="ONE_HOUR",
                    start_time=moment,
                    open=Decimal(65),
                    high=Decimal(66),
                    low=Decimal(64),
                    close=Decimal(65),
                    volume=Decimal(1),
                )
            )
        candles.append(
            Candle(
                product_id="BTC-USD",
                granularity="ONE_HOUR",
                start_time=START + 50 * HOURLY,
                open=Decimal(50),
                high=Decimal(51),
                low=Decimal(49),
                close=Decimal(50),
                volume=Decimal(1),
            )
        )
        return candles

    def test_exit_fills_and_restores_cash_with_fees(self, db, adapter):
        account = self.seed_long_position(db, adapter)
        engine = make_engine(db, adapter)
        engine._window = self.crafted_bearish_window()[:50]
        engine._last_processed = START + 49 * HOURLY

        # The bearish-cross candle: SELL pending (protective exit).
        engine._process_candle(self.crafted_bearish_window()[50], START + 50 * HOURLY)
        assert engine._pending is not None and engine._pending.value == "sell"

        # Fill at the next candle's open (48): proceeds 2.5 × 48 = 120,
        # fee 1% (1.2) → cash 495 + 118.8 = 613.8.
        exit_candle = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 51 * HOURLY,
            open=Decimal(48),
            high=Decimal(49),
            low=Decimal(47),
            close=Decimal(48),
            volume=Decimal(1),
        )
        engine._process_candle(exit_candle, START + 51 * HOURLY)
        assert engine._position_size() == Decimal("0")
        assert account.cash() == pytest.approx(Decimal("613.8"), abs=Decimal("0.01"))


class TestIsolation:
    def test_paper_module_never_imports_the_real_coinbase_client(self):
        from pathlib import Path

        paper_root = Path(__file__).resolve().parents[1] / "src" / "trendbot" / "paper"
        for source in paper_root.rglob("*.py"):
            text = source.read_text(encoding="utf-8")
            assert "coinbase_rest" not in text, f"{source.name} imports the real client"
            assert "CoinbaseRestClient" not in text, f"{source.name} imports the real client"

    def test_paper_snapshots_are_never_exchange_balances(self, db):
        account = PaperAccount(db)
        account.ensure_session()
        account.record_equity(Decimal("1234"))
        for row in account.snapshots():
            assert row.account_kind == "paper"
            assert row.account_kind != "exchange"


class TestRestart:
    def test_state_survives_a_restart(self, db, adapter):
        engine = make_engine(db, adapter)
        step(db, engine, 50, now=START + timedelta(hours=50))
        step(db, engine, 51, now=START + timedelta(hours=51))
        step(db, engine, 52, now=START + timedelta(hours=52))
        cash_before = PaperAccount(db).cash()
        position_before = PositionRepository(db).get("BTC-USD")
        assert position_before is not None and position_before.size == Decimal("2.5")

        # "Restart": a brand-new engine adopts persisted state.
        restarted = make_engine(db, adapter)
        restarted.process_once(now=START + timedelta(hours=53))
        assert PaperAccount(db).cash() == cash_before
        position_after = PositionRepository(db).get("BTC-USD")
        assert position_after is not None and position_after.size == Decimal("2.5")

    def test_mode_persists_across_restart(self, db):
        from trendbot.application.trading_controls import TradingController, TradingMode

        controller = TradingController(db)
        controller.set_mode(TradingMode.ENTRIES_PAUSED, reason="test")
        assert TradingController(db).current_mode() == TradingMode.ENTRIES_PAUSED


class TestPauseBehavior:
    def test_paused_entries_are_suppressed_but_exits_continue(self, db, adapter):
        from trendbot.application.trading_controls import TradingController, TradingMode

        TestExit.seed_long_position(db, adapter)
        engine = make_engine(db, adapter)
        engine._window = TestExit.crafted_bearish_window()[:50]
        engine._last_processed = START + 49 * HOURLY

        controller = TradingController(db)
        controller.set_mode(TradingMode.ENTRIES_PAUSED, reason="test")
        assert controller.entries_allowed() is False

        # Bearish cross while paused: the protective exit still fires.
        engine._process_candle(TestExit.crafted_bearish_window()[50], START + 50 * HOURLY)
        assert engine._pending is not None and engine._pending.value == "sell"

        exit_candle = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 51 * HOURLY,
            open=Decimal(48),
            high=Decimal(49),
            low=Decimal(47),
            close=Decimal(48),
            volume=Decimal(1),
        )
        engine._process_candle(exit_candle, START + 51 * HOURLY)
        assert engine._position_size() == Decimal("0")


def candles_gapless_upto(count: int) -> list[Candle]:
    """Like candles_upto, but the post-jump closes stay at 200, so the fill
    candle opens exactly at the decision price (no gap)."""
    closes = [Decimal(60)] * 49 + [Decimal(55)] + [Decimal(200)] * (count - 50)
    return [
        Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + index * HOURLY,
            open=close,
            high=close + 1,
            low=close - 1,
            close=close,
            volume=Decimal(1),
        )
        for index, close in enumerate(closes[:count])
    ]


def step_gapless(
    db: Database, engine: PaperTradingEngine, count: int, *, now: datetime
) -> str | None:
    all_candles = candles_gapless_upto(count)
    stored = CandleRepository(db).get_range("BTC-USD", "ONE_HOUR", START, START + count * HOURLY)
    fresh = all_candles[len(stored):]
    if fresh:
        CandleRepository(db).upsert_many(fresh)
    return engine.process_once(now=now)


class TestAuditSprint17:
    """Sprint 17 pins: B-2 shrink-to-fit (never negative / never stalled),
    P-2 fee sync, P-3 fill-time re-gates, S-3 missed signals, L-1 cooldown."""

    def test_cash_503_no_longer_goes_negative(self, db, adapter):
        # Audit B-2 reproduction fixture: cash $503 used to pass the bare
        # $500 gate then debit ~$507.50 at fill → -$4.525. Sprint 19
        # percent sizing targets 50% of equity ($251.50 here), fully
        # covered incl. fee: cash ends at $248.985, never negative.
        account = PaperAccount(db)
        account.ensure_session()
        account.apply_entry(Decimal("497"), Decimal("0"))
        assert account.cash() == Decimal("503")
        engine = make_engine(db, adapter)
        step_gapless(db, engine, 50, now=START + timedelta(hours=50))
        step_gapless(db, engine, 51, now=START + timedelta(hours=51))
        step_gapless(db, engine, 52, now=START + timedelta(hours=52))
        position = PositionRepository(db).get("BTC-USD")
        assert position is not None and position.size > 0
        assert account.cash() == pytest.approx(Decimal("248.985"), abs=Decimal("0.01"))

    def test_fill_aborted_when_gap_makes_entry_unaffordable(self, db, adapter):
        # P-3: decision priced at close 200 (percent-sized base 1.2575 on
        # $503 cash), then the fill candle gaps up to open 500 — notional
        # + fee at the fill price exceeds cash: abort (durable rejected)
        # instead of filling into negative cash.
        account = PaperAccount(db)
        account.ensure_session()
        account.apply_entry(Decimal("497"), Decimal("0"))
        engine = make_engine(db, adapter)
        step(db, engine, 50, now=START + timedelta(hours=50))
        step(db, engine, 51, now=START + timedelta(hours=51))
        assert engine._pending is not None and engine._pending.value == "buy"
        spike = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 51 * HOURLY,
            open=Decimal(500),
            high=Decimal(501),
            low=Decimal(499),
            close=Decimal(500),
            volume=Decimal(1),
        )
        engine._process_candle(spike, START + 52 * HOURLY)
        position = PositionRepository(db).get("BTC-USD")
        assert position is None or (position.size or Decimal(0)) == 0
        assert account.cash() == Decimal("503")
        assert "no longer covers" in engine.status.details["last_fill_abort"]

    def test_pending_entry_aborted_when_entries_paused_before_fill(self, db, adapter):
        from trendbot.application.trading_controls import TradingController, TradingMode

        engine = make_engine(db, adapter)
        step(db, engine, 50, now=START + timedelta(hours=50))
        step(db, engine, 51, now=START + timedelta(hours=51))  # BUY pending
        TradingController(db).set_mode(TradingMode.ENTRIES_PAUSED, reason="test")
        step(db, engine, 52, now=START + timedelta(hours=52))
        position = PositionRepository(db).get("BTC-USD")
        assert position is None or (position.size or Decimal(0)) == 0
        assert PaperAccount(db).cash() == Decimal("1000")
        assert "paused" in engine.status.details["last_fill_abort"]

    def test_pending_exit_aborted_when_kill_switch_engages(self, db, adapter):
        from trendbot.application.trading_controls import TradingController, TradingMode

        TestExit.seed_long_position(db, adapter)
        engine = make_engine(db, adapter)
        engine._window = TestExit.crafted_bearish_window()[:50]
        engine._last_processed = START + 49 * HOURLY
        engine._process_candle(
            TestExit.crafted_bearish_window()[50], START + 50 * HOURLY
        )
        assert engine._pending is not None and engine._pending.value == "sell"
        TradingController(db).set_mode(TradingMode.EMERGENCY_STOPPED, reason="test")
        exit_candle = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 51 * HOURLY,
            open=Decimal(48),
            high=Decimal(49),
            low=Decimal(47),
            close=Decimal(48),
            volume=Decimal(1),
        )
        engine._process_candle(exit_candle, START + 51 * HOURLY)
        # Kill switch blocks the pending exit fill; position is untouched.
        assert engine._position_size() == Decimal("2.5")
        assert "kill switch" in engine.status.details["last_fill_abort"]

    def test_paper_fees_follow_configured_assumptions(self, db, tmp_path):
        # P-2: fee_bps=50 must halve paper commissions (previously the fake
        # adapter hardcoded 1% regardless of FeeAssumptions).
        database = db
        adapter = FakeExchangeAdapter()
        engine = PaperTradingEngine(
            database,
            adapter,
            config=EmaRsiConfig(product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0),
            assumptions=FeeAssumptions(fee_bps=50.0, slippage_bps=0.0),
            starting_quote=Decimal("1000"),
            position_size_quote=Decimal("500"),
            poll_seconds=0.0,
        )
        assert adapter.fee_rate == Decimal("0.005")
        step(db, engine, 50, now=START + timedelta(hours=50))
        step(db, engine, 51, now=START + timedelta(hours=51))
        step(db, engine, 52, now=START + timedelta(hours=52))
        # 1000 - 502.5 notional - 0.5% fee (2.5125)
        assert PaperAccount(db).cash() == Decimal("494.9875")

    def test_missed_crosses_in_seed_window_are_counted(self, db, adapter):
        # S-3: seeding replays only the newest candle; the cross inside the
        # seed window passed unevaluated and must be surfaced, not lost.
        CandleRepository(db).upsert_many(candles_upto(53))
        engine = make_engine(db, adapter)
        assert engine.process_once(now=START + timedelta(hours=60)) == "seeded"
        assert engine.status.details.get("missed_signals", 0) >= 1

    def test_cooldown_after_consecutive_rejections(self, db, adapter):
        engine = make_engine(db, adapter)
        step(db, engine, 50, now=START + timedelta(hours=50))
        engine._consecutive_rejections = 3
        assert engine._cooldown_active() is True
        step(db, engine, 51, now=START + timedelta(hours=51))
        assert engine._pending is None
        assert "cooldown" in engine.status.details["last_risk_rejection"].lower()


class TestMakerEntries:
    """Sprint 20: resting limit entries fill only on trade-through at the
    limit price with the maker fee; exact touches rest until expiry."""

    @staticmethod
    def make_limit_engine(db, adapter, *, expiry=3):
        return PaperTradingEngine(
            db,
            adapter,
            config=EmaRsiConfig(
                product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
            ),
            assumptions=FeeAssumptions(
                fee_bps=100.0,
                slippage_bps=0.0,
                fill_model="limit_touch",
                maker_fee_bps=50.0,
                limit_expiry_candles=expiry,
            ),
            starting_quote=Decimal("1000"),
            position_size_quote=Decimal("500"),
            poll_seconds=0.0,
        )

    def test_limit_fills_on_trade_through_with_maker_fee(self, db, adapter):
        engine = self.make_limit_engine(db, adapter)
        step(db, engine, 50, now=START + timedelta(hours=50))
        step(db, engine, 51, now=START + timedelta(hours=51))  # limit rests @200
        assert engine._pending_limit_price == Decimal("200")
        through = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 51 * HOURLY,
            open=Decimal(205),
            high=Decimal(206),
            low=Decimal(199),
            close=Decimal(205),
            volume=Decimal(1),
        )
        engine._process_candle(through, START + 52 * HOURLY)
        position = PositionRepository(db).get("BTC-USD")
        assert position is not None and position.size == Decimal("2.5")
        # 1000 - 500 notional - 0.5% maker fee (2.5)
        assert PaperAccount(db).cash() == Decimal("497.5")
        assert engine._pending_limit_price is None

    def test_exact_touch_rests_then_expires(self, db, adapter):
        engine = self.make_limit_engine(db, adapter, expiry=1)
        step(db, engine, 50, now=START + timedelta(hours=50))
        step(db, engine, 51, now=START + timedelta(hours=51))
        touch = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 51 * HOURLY,
            open=Decimal(201),
            high=Decimal(202),
            low=Decimal(200),  # exactly the limit: touch, not through
            close=Decimal(201),
            volume=Decimal(1),
        )
        engine._process_candle(touch, START + 52 * HOURLY)
        position = PositionRepository(db).get("BTC-USD")
        assert position is None or (position.size or Decimal(0)) == 0
        assert PaperAccount(db).cash() == Decimal("1000")
        assert "expired" in engine.status.details["last_fill_abort"]
        # The same candle's decision (recent-cross window still open)
        # rests a fresh limit at the new close — expired, then replaced.
        assert engine._pending_limit_price == Decimal("201")


class TestCrossRestartFillIdentity:
    """Sprint 25 regression: a sell filled by a FRESH adapter (new app
    session) must zero the position — previously its deterministic IDs
    (fake-000001/trade-1) collided with the buy fill from the prior
    session, the fill was deduped, yet cash was still credited."""

    def test_sell_from_new_session_zeroes_position(self, db):
        adapter1 = FakeExchangeAdapter()
        engine1 = make_engine(db, adapter1)
        step(db, engine1, 50, now=START + timedelta(hours=50))
        step(db, engine1, 51, now=START + timedelta(hours=51))
        step(db, engine1, 52, now=START + timedelta(hours=52))
        assert engine1._position_size() == Decimal("2.5")
        assert PaperAccount(db).cash() == Decimal("492.475")

        # Restart: brand-new engine + fresh fake adapter, same database.
        engine2 = make_engine(db, FakeExchangeAdapter())
        engine2._window = TestExit.crafted_bearish_window()[:50]
        engine2._last_processed = START + 49 * HOURLY
        engine2._process_candle(
            TestExit.crafted_bearish_window()[50], START + 50 * HOURLY
        )
        assert engine2._pending is not None and engine2._pending.value == "sell"
        exit_candle = Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + 51 * HOURLY,
            open=Decimal(48),
            high=Decimal(49),
            low=Decimal(47),
            close=Decimal(48),
            volume=Decimal(1),
        )
        engine2._process_candle(exit_candle, START + 51 * HOURLY)
        assert engine2._position_size() == Decimal(0)
        # 492.475 + proceeds 120 - 1% fee 1.2
        assert PaperAccount(db).cash() == pytest.approx(
            Decimal("611.275"), abs=Decimal("0.01")
        )

    def test_duplicate_fill_is_rejected_and_moves_no_cash(self, db, adapter):
        from trendbot.exchange.types import OrderRequest
        from trendbot.execution.state_machine import (
            ACKNOWLEDGED,
            OPEN,
            RISK_APPROVED,
            SUBMITTING,
        )

        engine = make_engine(db, adapter)

        def open_intent(bucket: str) -> str:
            intent, _ = engine.intents.get_or_create_entry(
                product_id="BTC-USD",
                side="buy",
                bucket_key=bucket,
                config_hash=engine.config.config_hash(),
                base_size=Decimal("1"),
                price=Decimal("100"),
            )
            created = adapter.create_order(
                OrderRequest(
                    client_order_id=intent.client_order_id,
                    product_id="BTC-USD",
                    side=OrderSide.BUY,
                    base_size=Decimal("1"),
                    limit_price=Decimal("100"),
                )
            )
            assert created.exchange_order_id is not None
            engine.intents.exchange_orders().record(
                client_order_id=intent.client_order_id,
                exchange_order_id=created.exchange_order_id,
                product_id="BTC-USD",
                side="buy",
                status="OPEN",
            )
            for state in (RISK_APPROVED, SUBMITTING, ACKNOWLEDGED, OPEN):
                engine.intents.intents().mark(intent.client_order_id, state)
            return intent.client_order_id

        first_id = open_intent("dup-first")
        fill = adapter.simulate_fill(first_id, price=Decimal("100"))
        assert fill is not None
        assert engine._apply_fill_or_reject(first_id, fill) is True
        # Replay the identical fill against a second intent: deduped, and
        # the guard reports it instead of applying (callers move cash only
        # on True — see _fill_entry/_fill_exit).
        second_id = open_intent("dup-second")
        assert engine._apply_fill_or_reject(second_id, fill) is False
        assert "duplicate" in engine.status.details["last_fill_error"]


class TestDonchianAccount:
    """Sprint 27: Donchian paper engine trades on its OWN account —
    EMA cash/positions in the same DB stay untouched."""

    @staticmethod
    def candle(index: int, close_price: int, open_price: int | None = None) -> Candle:
        open_ = Decimal(open_price if open_price is not None else close_price)
        close = Decimal(close_price)
        return Candle(
            product_id="BTC-USD",
            granularity="ONE_HOUR",
            start_time=START + index * HOURLY,
            open=open_,
            high=max(open_, close) + 1,
            low=min(open_, close) - 1,
            close=close,
            volume=Decimal(1),
        )

    def test_donchian_round_trip_isolated_from_ema_account(self, db, adapter):
        from trendbot.strategies.config import DonchianConfig

        engine = PaperTradingEngine(
            db,
            adapter,
            config=DonchianConfig(product_id="BTC-USD", timeframe="1h"),
            account_kind="donchian",
            assumptions=FeeAssumptions(fee_bps=100.0, slippage_bps=0.0),
            poll_seconds=0.0,
        )
        flats = [self.candle(i, 100) for i in range(20)]
        engine._window = flats
        engine._last_processed = START + 19 * HOURLY
        # Breakout: close 110 above prior-20 high (101) → BUY pending.
        engine._process_candle(self.candle(20, 110), START + 21 * HOURLY)
        assert engine._pending is not None and engine._pending.value == "buy"
        # Fill at next open 110 (market model): 500 notional, 1% fee.
        engine._process_candle(
            self.candle(21, 110, open_price=110), START + 22 * HOURLY
        )
        donchian_cash = PaperAccount(db, "donchian").cash()
        ema_cash = PaperAccount(db).cash()
        assert donchian_cash == pytest.approx(Decimal("495"), abs=Decimal("0.01"))
        assert ema_cash == Decimal("1000")  # untouched
        don_pos = PositionRepository(db).get("BTC-USD", "donchian")
        ema_pos = PositionRepository(db).get("BTC-USD")
        assert don_pos is not None and don_pos.size > 0
        assert ema_pos is None or (ema_pos.size or Decimal(0)) == 0
        # Breakdown: close 90 below prior-10 low (99) → exit pending, fills.
        engine._process_candle(self.candle(22, 90), START + 23 * HOURLY)
        engine._process_candle(
            self.candle(23, 90, open_price=90), START + 24 * HOURLY
        )
        assert engine._position_size() == Decimal(0)
        # 495 + proceeds (size x 90 x 0.99)
        expected = donchian_cash + don_pos.size * Decimal(90) * Decimal("0.99")
        assert PaperAccount(db, "donchian").cash() == pytest.approx(
            expected, abs=Decimal("0.01")
        )
        assert PaperAccount(db).cash() == Decimal("1000")


class TestSprint19PercentSizing:
    def test_entry_size_scales_with_equity(self, db, adapter):
        # $400 cash ⇒ 50% of equity = $200 notional ⇒ 1.0 unit at 200,
        # where the old fixed $500 target would have needed $505 cash.
        account = PaperAccount(db)
        account.ensure_session()
        account.apply_entry(Decimal("600"), Decimal("0"))
        assert account.cash() == Decimal("400")
        engine = make_engine(db, adapter)
        step_gapless(db, engine, 50, now=START + timedelta(hours=50))
        step_gapless(db, engine, 51, now=START + timedelta(hours=51))
        step_gapless(db, engine, 52, now=START + timedelta(hours=52))
        position = PositionRepository(db).get("BTC-USD")
        assert position is not None and position.size == Decimal("1.0")
        assert account.cash() == Decimal("198")  # 400 - 200 - 1% fee (2)

    def test_position_slows_growth_past_per_order_cap(self, db, adapter):
        # Equity $2000 ⇒ 50% = $1000 desired, bounded by the $500
        # per-order risk cap: entry is 2.5 units at 200, not rejected.
        account = PaperAccount(db)
        account.ensure_session(starting_quote=Decimal("2000"))
        engine = make_engine(db, adapter)
        step_gapless(db, engine, 50, now=START + timedelta(hours=50))
        step_gapless(db, engine, 51, now=START + timedelta(hours=51))
        step_gapless(db, engine, 52, now=START + timedelta(hours=52))
        position = PositionRepository(db).get("BTC-USD")
        assert position is not None and position.size == Decimal("2.5")


class TestResetAndExport:
    def test_reset_requires_confirmation(self, db):
        account = PaperAccount(db)
        account.ensure_session()
        with pytest.raises(ResetNotConfirmedError):
            account.reset()
        account.reset(confirm=True)
        assert account.cash() == Decimal("1000")

    def test_export_is_json_safe_and_paper_scoped(self, db):
        account = PaperAccount(db)
        account.ensure_session()
        account.record_equity(Decimal("1500"))
        state = account.export_state()
        assert state["account_kind"] == "paper"
        assert state["cash"] == str(account.cash())
        json.dumps(state)
