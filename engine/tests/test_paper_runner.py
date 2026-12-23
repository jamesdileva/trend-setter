"""PaperLoopRunner tests (Sprint 15): the automated trading loop wiring.

The crossover decision fires on the jump candle (index 50 in the fixture),
so candles are added progressively: seed the flat run, then feed the jump
candle (BUY decision), then the next candle (fill at its open).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trendbot.application.strategy_engine import StrategyEngine
from trendbot.backtesting.assumptions import FeeAssumptions
from trendbot.database import Database, upgrade_to_head
from trendbot.database.repositories import (
    CandleRepository,
    OrderIntentRepository,
    PositionRepository,
)
from trendbot.market_data.candles import Candle
from trendbot.paper.runner import PaperLoopRunner

START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
HOURLY = timedelta(hours=1)


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "runner.db")
    upgrade_to_head(database)
    return database


class RecordingNotifier:
    def __init__(self) -> None:
        self.fills: list[dict[str, str]] = []
        self.problems: list[tuple[str, str]] = []

    def order_filled(self, **kwargs: str) -> None:
        self.fills.append(kwargs)

    def problem(self, key: str, message: str) -> None:
        self.problems.append((key, message))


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


def db_signals(db):
    from sqlalchemy import select

    from trendbot.database.models import Signal

    with db.session() as session:
        return session.scalars(select(Signal)).all()


def make_runner(db, notifier=None, clock=None) -> PaperLoopRunner:
    # Injectable clock: the risk gate correctly rejects entries evaluated
    # against stale data, so `now` must track the newest candle (the step
    # helper advances it as candles complete).
    # Existing loop tests pin the market-fill model explicitly; Sprint 20
    # maker behavior has its own tests (production default is limit_touch).
    return PaperLoopRunner(
        db,
        notifier=notifier,
        products=("BTC-USD",),
        now_provider=(lambda: clock["now"]) if clock else None,
        assumptions=FeeAssumptions(),
        native_bucket_backfill=False,
    )


def step(db, runner: PaperLoopRunner, count: int, clock: dict | None = None) -> str | None:
    """Add candles up to `count` total, then run one loop cycle."""
    all_candles = candles_upto(count)
    stored = CandleRepository(db).get_range("BTC-USD", "ONE_HOUR", START, START + count * HOURLY)
    fresh = all_candles[len(stored):]
    if fresh:
        CandleRepository(db).upsert_many(fresh)
    if clock is not None:
        clock["now"] = START + count * HOURLY  # moment the newest candle completed
    return runner.cycle()


class TestRunnerLifecycle:
    def test_no_config_idles_but_stays_alive(self, db):
        runner = make_runner(db)
        assert runner.cycle() is None
        assert runner.status.running is False

    def test_config_builds_engine_and_seeds_window(self, db):
        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
        )
        runner = make_runner(db)
        result = step(db, runner, 50)
        assert result == "seeded"
        assert runner.status.running is True
        assert runner.status.last_processed_candle is not None

    def test_config_change_rebuilds_engine(self, db):
        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
        )
        runner = make_runner(db)
        step(db, runner, 50)

        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=80.0
        )
        result = runner.cycle()
        assert result == "seeded"  # fresh window seeded for the new config
        assert "strategy config" in str(runner.status.details.get("last_config_change"))


class TestAutomatedTrade:
    def test_crossover_buys_and_notifies_without_any_manual_step(self, db):
        """The Sprint 15 acceptance path: signal → intent → fill → email."""
        notifier = RecordingNotifier()
        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
        )
        clock = {"now": START}
        runner = make_runner(db, notifier=notifier, clock=clock)

        step(db, runner, 50, clock)  # seed: flat run + dip
        assert runner.status.last_decision in (None, "hold")
        step(db, runner, 51, clock)  # jump candle → automated BUY decision
        assert runner.status.last_decision == "buy"
        step(db, runner, 52, clock)  # fill at next open

        # The intent walked the full state machine (filled = resolved).
        assert OrderIntentRepository(db).list_unresolved() == []
        # The automated decision is persisted for the dashboard history.
        signals = db_signals(db)
        assert any(row.decision == "buy" for row in signals)
        position = PositionRepository(db).get("BTC-USD")
        assert position is not None
        assert position.size == Decimal("2.5")
        assert runner.status.position_size == "2.5"

        # The fill triggered an order notification (email body inputs).
        assert len(notifier.fills) == 1
        fill = notifier.fills[0]
        assert fill["side"] == "buy"
        assert fill["mode"] == "paper"

    def test_notifier_disabled_leaves_trading_intact(self, db):
        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
        )
        clock = {"now": START}
        runner = make_runner(db, notifier=None, clock=clock)
        step(db, runner, 50, clock)
        step(db, runner, 51, clock)
        step(db, runner, 52, clock)
        assert Decimal(str(runner.status.position_size)) > 0


class TestRollupIntegration:
    def test_hourly_config_evaluates_derived_candles(self, db):
        """A 1h config works from 5m candles alone: the loop derives hours."""
        repo = CandleRepository(db)
        # Seed 5m candles for 60 hours (flat + dip + jump) at 12 per hour.
        for index in range(60):
            hour_start = START + index * HOURLY
            level = 60 if index < 49 else (55 if index == 49 else 200 + index - 50)
            repo.upsert_many(
                [
                    Candle(
                        product_id="BTC-USD",
                        granularity="FIVE_MINUTE",
                        start_time=hour_start + timedelta(minutes=5 * sub),
                        open=Decimal(level),
                        high=Decimal(level + 1),
                        low=Decimal(level - 1),
                        close=Decimal(level),
                        volume=Decimal(1),
                    )
                    for sub in range(12)
                ],
                source="exchange",
            )

        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
        )
        runner = make_runner(db)
        # The rollup catches up at most 48 hours per cycle (burst cap), so a
        # couple of cycles derive all 59 complete hours before seeding.
        runner.cycle()
        runner.cycle()
        derived = repo.get_range("BTC-USD", "ONE_HOUR", START, START + 60 * HOURLY)
        assert len(derived) >= 55
        # Next cycle processes the newest derived hour as a live candle.
        runner.cycle()
        assert runner.status.running is True
        assert runner.status.last_processed_candle is not None


class TestSeedingWithHoles:
    def test_seed_tolerates_missing_hours(self, db):
        """Feed gaps leave holes in the derived series; the seed must still
        produce a full window (regression: the engine reported
        insufficient_history forever when the minimal span came up short)."""
        from trendbot.database.repositories import CandleRepository

        repo = CandleRepository(db)
        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
        )
        # 200 contiguous hours, then delete 12 hours inside the seed span
        # (a feed gap) — the last 51 candles remain intact.
        clock0 = {"now": START + 201 * HOURLY}
        runner = make_runner(db, clock=clock0)
        step(db, runner, 201, clock0)
        # Remove candles 60..71 (older than the last 51, inside the 3x span).
        with db.session() as session:
            from sqlalchemy import delete

            from trendbot.database.models import CandleRecord

            session.execute(
                delete(CandleRecord).where(
                    CandleRecord.product_id == "BTC-USD",
                    CandleRecord.granularity == "ONE_HOUR",
                    CandleRecord.start_time >= START + 60 * HOURLY,
                    CandleRecord.start_time < START + 72 * HOURLY,
                )
            )
        fresh_engine_window = len(
            repo.get_range("BTC-USD", "ONE_HOUR", START, START + 201 * HOURLY)
        )
        assert fresh_engine_window == 189  # 12-hole gap created

        # A rebuilt engine (restart) must seed a FULL window from the gappy
        # series and decide on the next candle instead of stalling forever.
        clock = {"now": START + 199 * HOURLY}
        runner2 = make_runner(db, clock=clock)
        runner2.cycle()  # rebuild + seed
        assert runner2._engine is not None
        # Sprint 17 (audit S-2): the seed keeps the warm-up window (250),
        # so all 189 stored candles (incl. the hole) are retained.
        assert len(runner2._engine._window) == 189
        clock["now"] = START + 200 * HOURLY
        runner2.cycle()  # processes the newest candle with the full window
        # The decision is real — no more perpetual insufficient_history.
        # Sprint 29: the window still contains the hole, but evaluation
        # runs on the post-gap contiguous suffix (117 candles ≥ required),
        # so the decision is a normal HOLD/no_crossover instead of the
        # Sprint 17 whole-window data_gap refusal.
        assert runner2.status.last_decision is not None
        assert runner2.status.last_decision_reason != "insufficient_history"
        assert runner2.status.last_decision_reason == "no_crossover"
        assert runner2.status.last_processed_candle is not None


class TestManualEvaluateWithHoles:
    def test_strategy_engine_evaluate_tolerates_missing_hours(self, db):
        """The manual /strategy/evaluate path had the same hole bug as the
        paper seed (observed 2026-11-20: 'have 41' forever)."""

        from sqlalchemy import delete

        from trendbot.database.models import CandleRecord
        from trendbot.strategies.decisions import SignalType

        repo = CandleRepository(db)
        StrategyEngine(db).set_config(
            product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0
        )
        repo.upsert_many(candles_upto(201))
        # Punch a 12-hour hole inside the minimal 50-hour span.
        with db.session() as session:
            session.execute(
                delete(CandleRecord).where(
                    CandleRecord.product_id == "BTC-USD",
                    CandleRecord.granularity == "ONE_HOUR",
                    CandleRecord.start_time >= START + 140 * HOURLY,
                    CandleRecord.start_time < START + 152 * HOURLY,
                )
            )
        engine = StrategyEngine(db)
        decision = engine.evaluate("BTC-USD", "1h")
        assert decision.signal in (SignalType.BUY, SignalType.SELL, SignalType.HOLD)
        assert decision.reason_code != "insufficient_history"


class TestMakerDefault:
    def test_runner_defaults_to_limit_touch_entries(self, db):
        # Sprint 20 adoption: production paper entries rest as maker
        # limits unless a caller passes explicit market assumptions.
        runner = PaperLoopRunner(db, products=("BTC-USD",))
        assert runner._assumptions.fill_model == "limit_touch"
        assert runner._assumptions.maker_fee_bps == 50.0


class TestPaperTimeframes:
    """Sprint 18 (audit D-2): derivable timeframes run live; 1m fails loudly."""

    def test_set_config_rejects_1m_but_accepts_slow_timeframes(self, db):
        from trendbot.strategies.config import StrategyConfigError

        engine = StrategyEngine(db)
        with pytest.raises(StrategyConfigError, match="1m"):
            engine.set_config(product_id="BTC-USD", timeframe="1m")
        for timeframe in ("5m", "15m", "1h", "4h", "1d"):
            saved = engine.set_config(product_id="BTC-USD", timeframe=timeframe)
            assert saved["config"]["timeframe"] == timeframe

    def test_4h_config_derives_and_evaluates_from_5m_feed(self, db):
        # 51 complete FOUR_HOUR buckets need 51*48 5-minute candles.
        repo = CandleRepository(db)
        StrategyEngine(db).set_config(product_id="BTC-USD", timeframe="4h")
        start5 = datetime(2026, 1, 1, tzinfo=UTC)
        fives = [
            Candle(
                product_id="BTC-USD",
                granularity="FIVE_MINUTE",
                start_time=start5 + timedelta(minutes=5 * i),
                open=Decimal(100),
                high=Decimal(101),
                low=Decimal(99),
                close=Decimal(100),
                volume=Decimal(1),
            )
            for i in range(51 * 48)
        ]
        repo.upsert_many(fives, source="exchange")
        clock = {"now": start5 + timedelta(hours=204, minutes=2)}
        runner = make_runner(db, clock=clock)
        runner.cycle()  # derives first 48 FOUR_HOUR buckets (per-cycle cap), seeds
        runner.cycle()  # derives the rest, processes newest as live candle
        runner.cycle()
        derived = repo.get_range(
            "BTC-USD", "FOUR_HOUR", start5, start5 + timedelta(hours=205)
        )
        assert len(derived) == 51
        assert "config_error" not in runner.status.details
        # Flat closes: a real no_crossover decision, not silent idle /
        # insufficient_history.
        assert runner.status.last_decision_reason == "no_crossover"

    def test_1m_config_row_is_a_loud_error_not_silent_idle(self, db):
        from trendbot.database.repositories import StrategyConfigRepository
        from trendbot.strategies.config import EmaRsiConfig

        config = EmaRsiConfig(product_id="BTC-USD", timeframe="1m")
        StrategyConfigRepository(db).save_active(
            name="ema_rsi_baseline",
            config_json=config.to_dict(),
            config_hash=config.config_hash(),
        )
        notifier = RecordingNotifier()
        clock = {"now": START + 10 * HOURLY}
        runner = make_runner(db, notifier=notifier, clock=clock)
        runner.cycle()
        assert runner.status.running is False
        assert "1m" in runner.status.details["config_error"]
        runner.cycle()  # second cycle must not re-notify the same config
        problems = [p for p in notifier.problems if p[0] == "paper_config_error"]
        assert len(problems) == 1


class TestDonchianRunner:
    """Sprint 27: Donchian engine builds only when a Donchian config is
    saved, on its own account, alongside the EMA engine."""

    def test_donchian_engine_builds_beside_ema(self, db):
        engine = StrategyEngine(db)
        engine.set_config(product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0)
        engine.set_config(
            product_id="BTC-USD",
            timeframe="1h",
            strategy_name="donchian_breakout",
            entry_lookback=20,
            exit_lookback=10,
        )
        clock = {"now": START + 50 * HOURLY}
        runner = PaperLoopRunner(
            db,
            products=("BTC-USD",),
            now_provider=lambda: clock["now"],
            assumptions=FeeAssumptions(),
            native_bucket_backfill=False,
        )
        TestMultiProduct.add_upto(db, "BTC-USD", 50)
        runner.cycle()
        assert ("paper", "BTC-USD") in runner._engines
        assert ("donchian", "BTC-USD") in runner._engines
        accounts = runner.status.details["accounts"]
        assert accounts["paper"]["cash"] is not None
        assert accounts["donchian"]["cash"] is not None
        assert runner._engines[("donchian", "BTC-USD")].account_kind == "donchian"


class TestMultiProduct:
    """Sprint 21 (audit P-1): per-product engines on shared cash."""

    @staticmethod
    def product_candles(product_id: str, count: int) -> list[Candle]:
        closes = [Decimal(60)] * 49 + [Decimal(55)] + [
            Decimal(200 + index - 50) for index in range(50, count)
        ]
        return [
            Candle(
                product_id=product_id,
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

    @classmethod
    def add_upto(cls, db, product_id: str, count: int) -> None:
        repo = CandleRepository(db)
        stored = repo.get_range(
            product_id, "ONE_HOUR", START, START + count * HOURLY
        )
        fresh = cls.product_candles(product_id, count)[len(stored) :]
        if fresh:
            repo.upsert_many(fresh)

    def test_btc_and_eth_engines_both_trade_on_shared_cash(self, db):
        from trendbot.paper.account import PaperAccount

        # Fund $2000 so BOTH same-cycle fills are affordable on shared
        # cash (with $1000, BTC fills first and ETH's pending fill rightly
        # aborts at fill-time affordability re-check — Sprint 17 P-3).
        PaperAccount(db).ensure_session(starting_quote=Decimal("2000"))
        engine = StrategyEngine(db)
        engine.set_config(product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0)
        engine.set_config(product_id="ETH-USD", timeframe="1h", rsi_entry_ceiling=97.0)
        clock = {"now": START + 50 * HOURLY}
        runner = PaperLoopRunner(
            db,
            products=("BTC-USD", "ETH-USD"),
            now_provider=lambda: clock["now"],
            assumptions=FeeAssumptions(),
            native_bucket_backfill=False,
        )
        for count in (50, 51, 52):
            clock["now"] = START + count * HOURLY
            self.add_upto(db, "BTC-USD", count)
            self.add_upto(db, "ETH-USD", count)
            runner.cycle()
        assert set(runner._engines) == {("paper", "BTC-USD"), ("paper", "ETH-USD")}
        btc = PositionRepository(db).get("BTC-USD")
        eth = PositionRepository(db).get("ETH-USD")
        assert btc is not None and (btc.size or Decimal(0)) > 0
        assert eth is not None and (eth.size or Decimal(0)) > 0
        cash = PaperAccount(db).cash()
        # 2 x (2.5 @ 201.201 incl. default slippage + 1% fee) debited once each.
        assert cash == pytest.approx(Decimal("983.935"), abs=Decimal("0.01"))
        by_product = runner.status.details["by_product"]
        assert set(by_product) == {"BTC-USD", "ETH-USD"}
        assert runner._engine is runner._engines[("paper", "BTC-USD")]  # EMA primary alias

    def test_unconfigured_product_gets_no_engine(self, db):
        engine = StrategyEngine(db)
        engine.set_config(product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0)
        clock = {"now": START + 50 * HOURLY}
        runner = PaperLoopRunner(
            db,
            products=("BTC-USD", "ETH-USD"),
            now_provider=lambda: clock["now"],
            assumptions=FeeAssumptions(),
            native_bucket_backfill=False,
        )
        self.add_upto(db, "BTC-USD", 50)
        runner.cycle()
        assert set(runner._engines) == {("paper", "BTC-USD")}
        assert runner.status.running is True

    def test_bad_timeframe_for_one_product_does_not_stop_other(self, db):
        from trendbot.database.repositories import StrategyConfigRepository
        from trendbot.strategies.config import EmaRsiConfig

        engine = StrategyEngine(db)
        engine.set_config(product_id="BTC-USD", timeframe="1h", rsi_entry_ceiling=97.0)
        eth1m = EmaRsiConfig(product_id="ETH-USD", timeframe="1m")
        StrategyConfigRepository(db).save_active(
            name="ema_rsi_baseline",
            config_json=eth1m.to_dict(),
            config_hash=eth1m.config_hash(),
        )
        clock = {"now": START + 50 * HOURLY}
        runner = PaperLoopRunner(
            db,
            products=("BTC-USD", "ETH-USD"),
            now_provider=lambda: clock["now"],
            assumptions=FeeAssumptions(),
            native_bucket_backfill=False,
        )
        self.add_upto(db, "BTC-USD", 50)
        runner.cycle()
        assert set(runner._engines) == {("paper", "BTC-USD")}
        assert "config_error:ETH-USD" in runner.status.details
        assert runner.status.running is True


class TestNativeBucketBackfill:
    """Sprint 30: buckets unformable from 5m (exchange-side 5m holes)
    are backfilled natively so decisions are not blocked."""

    def test_missing_daily_bucket_is_fetched_natively(self, db, monkeypatch):
        from decimal import Decimal as D

        from trendbot.exchange.coinbase_rest import CandlePage
        from trendbot.market_data.candles import Candle as C

        fetched: list[tuple] = []

        def fake_fetch(database, product_id, timeframe):
            def fetch(w_start, w_end):
                fetched.append((product_id, timeframe, w_start, w_end))
                return CandlePage(
                    candles=[
                        C(
                            product_id=product_id,
                            granularity="ONE_DAY",
                            start_time=w_start,
                            open=D(100),
                            high=D(101),
                            low=D(99),
                            close=D(100),
                            volume=D(1),
                        )
                    ],
                    rejected_reasons=[],
                )

            return fetch

        monkeypatch.setattr("trendbot.paper.runner.build_fetch_page", fake_fetch)
        runner = PaperLoopRunner(
            db, products=("BTC-USD",), assumptions=FeeAssumptions()
        )
        runner._backfill_missing_buckets("BTC-USD", "ONE_DAY")
        assert fetched, "native daily fetch should be attempted for missing buckets"
        stored = CandleRepository(db).get_range(
            "BTC-USD",
            "ONE_DAY",
            fetched[0][2],
            fetched[0][3],
        )
        assert len(stored) >= 1
