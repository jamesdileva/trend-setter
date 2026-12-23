"""Hourly rollup from the live 5-minute feed (Sprint 15)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trendbot.database import CandleRepository, Database, upgrade_to_head
from trendbot.market_data.candles import Candle
from trendbot.market_data.rollup import HourlyRollupService


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "rollup.db")
    upgrade_to_head(database)
    return database


def five_minute_candle(
    start: datetime,
    close_base: int = 100,
    *,
    complete: bool = True,
    product_id: str = "BTC-USD",
) -> Candle:
    """Deterministic 5m candle; the 12 candles of an hour step open 100..111."""
    step = start.minute // 5
    open_price = close_base + step
    return Candle(
        product_id=product_id,
        granularity="FIVE_MINUTE",
        start_time=start,
        open=Decimal(open_price),
        high=Decimal(open_price + 2),
        low=Decimal(open_price - 2),
        close=Decimal(open_price + 1),
        volume=Decimal("1.5"),
        is_complete=complete,
    )


def hour_candles(hour_start: datetime, *, complete: bool = True) -> list[Candle]:
    return [
        five_minute_candle(hour_start + timedelta(minutes=5 * i), complete=complete)
        for i in range(12)
    ]


class TestHourlyRollup:
    def test_derives_complete_hour(self, db):
        repo = CandleRepository(db)
        hour = datetime(2026, 11, 16, 14, tzinfo=UTC)
        repo.upsert_many(hour_candles(hour), source="exchange")

        service = HourlyRollupService(db)
        stored = service.rollup("BTC-USD")

        assert stored == 1
        derived = repo.get_range(
            "BTC-USD", "ONE_HOUR", hour, hour + timedelta(hours=1)
        )
        assert len(derived) == 1
        candle = derived[0]
        assert candle.is_complete is True
        # open = first sub-candle open, close = last sub-candle close,
        # high/low cover the whole group, volume summed.
        assert candle.open == Decimal(100)
        assert candle.close == Decimal(112)
        assert candle.high == Decimal(113)
        assert candle.low == Decimal(98)
        assert candle.volume == Decimal("18.0")

    def test_skips_hour_with_missing_candle_and_stores_it_after_backfill(self, db):
        repo = CandleRepository(db)
        hour = datetime(2026, 11, 16, 14, tzinfo=UTC)
        # A feed gap: the 55-minute candle is missing entirely (the feed
        # stores only complete candles; backfill fills the hole later).
        repo.upsert_many(hour_candles(hour)[:-1], source="exchange")

        service = HourlyRollupService(db)
        assert service.rollup("BTC-USD") == 0
        assert repo.get_range("BTC-USD", "ONE_HOUR", hour, hour + timedelta(hours=1)) == []

        # Backfill inserts the missing candle; the next cycle stores the hour.
        repo.upsert_many(
            [five_minute_candle(hour + timedelta(minutes=55))], source="exchange"
        )
        assert service.rollup("BTC-USD") == 1

    def test_does_not_restore_existing_hours(self, db):
        repo = CandleRepository(db)
        hour = datetime(2026, 11, 16, 14, tzinfo=UTC)
        repo.upsert_many(hour_candles(hour), source="exchange")
        service = HourlyRollupService(db)

        assert service.rollup("BTC-USD") == 1
        assert service.rollup("BTC-USD") == 0  # already stored

    def test_catches_up_multiple_hours_after_gap(self, db):
        repo = CandleRepository(db)
        base = datetime(2026, 11, 16, 12, tzinfo=UTC)
        candles: list[Candle] = []
        for offset in range(3):
            candles.extend(hour_candles(base + timedelta(hours=offset)))
        repo.upsert_many(candles, source="exchange")

        service = HourlyRollupService(db)
        assert service.rollup("BTC-USD") == 3
        assert service.rollup("BTC-USD") == 0

    def test_no_source_data_is_a_noop(self, db):
        service = HourlyRollupService(db)
        assert service.rollup("BTC-USD") == 0

    def test_repairs_hole_left_before_later_stored_hour(self, db):
        # Audit D-1: hour 0 is incomplete when hour 1 stores; the old
        # forward-only scan never revisited hour 0. The rescan must repair
        # it once backfill lands.
        repo = CandleRepository(db)
        base = datetime(2026, 11, 16, 12, tzinfo=UTC)
        hour0 = base
        # Hour 0 missing its 55-minute candle; hours 1-2 complete.
        repo.upsert_many(hour_candles(hour0)[:-1], source="exchange")
        for offset in (1, 2):
            repo.upsert_many(
                hour_candles(base + timedelta(hours=offset)), source="exchange"
            )

        service = HourlyRollupService(db)
        assert service.rollup("BTC-USD") == 2
        assert (
            repo.get_range("BTC-USD", "ONE_HOUR", hour0, hour0 + timedelta(hours=1))
            == []
        )

        repo.upsert_many(
            [five_minute_candle(hour0 + timedelta(minutes=55))], source="exchange"
        )
        assert service.rollup("BTC-USD") == 1
        repaired = repo.get_range(
            "BTC-USD", "ONE_HOUR", hour0, hour0 + timedelta(hours=1)
        )
        assert len(repaired) == 1 and repaired[0].is_complete is True

    def test_derives_fifteen_minute_and_four_hour_buckets(self, db):
        # Sprint 18 (audit D-2): targets beyond ONE_HOUR derive from the
        # same 5-minute feed; incomplete buckets are not stored.
        repo = CandleRepository(db)
        base = datetime(2026, 11, 16, 12, tzinfo=UTC)
        # 48 five-minute candles = one complete FOUR_HOUR bucket (12:00).
        fives = [
            five_minute_candle(base + timedelta(minutes=5 * i)) for i in range(48)
        ]
        repo.upsert_many(fives, source="exchange")

        service = HourlyRollupService(db)
        assert service.rollup("BTC-USD", target_granularity="FIFTEEN_MINUTE") == 16
        assert service.rollup("BTC-USD", target_granularity="FOUR_HOUR") == 1

        quarters = repo.get_range(
            "BTC-USD", "FIFTEEN_MINUTE", base, base + timedelta(hours=4)
        )
        assert len(quarters) == 16 and all(c.is_complete for c in quarters)
        four = repo.get_range("BTC-USD", "FOUR_HOUR", base, base + timedelta(hours=4))
        assert len(four) == 1 and four[0].is_complete is True
        assert four[0].open == Decimal(100)

    def test_derives_one_day_bucket_and_skips_incomplete_day(self, db):
        repo = CandleRepository(db)
        day = datetime(2026, 11, 16, tzinfo=UTC)
        fives = [
            five_minute_candle(day + timedelta(minutes=5 * i)) for i in range(288)
        ]
        repo.upsert_many(fives, source="exchange")

        service = HourlyRollupService(db)
        assert service.rollup("BTC-USD", target_granularity="ONE_DAY") == 1
        derived = repo.get_range(
            "BTC-USD", "ONE_DAY", day, day + timedelta(days=1)
        )
        assert len(derived) == 1 and derived[0].is_complete is True

        # A day missing one sub-candle stores nothing (fresh product/day).
        day2 = day + timedelta(days=1)
        fives2 = [
            five_minute_candle(day2 + timedelta(minutes=5 * i)) for i in range(287)
        ]
        repo.upsert_many(fives2, source="exchange")
        assert service.rollup("BTC-USD", target_granularity="ONE_DAY") == 0
        assert (
            repo.get_range("BTC-USD", "ONE_DAY", day2, day2 + timedelta(days=1)) == []
        )

    def test_daily_hole_older_than_a_week_bucket_window_is_repaired(self, db):
        # Sprint 30 regression: Dec 2026 incident — a ONE_DAY hole 5 days
        # old (later buckets already stored) must still be revisited.
        repo = CandleRepository(db)
        base = datetime(2026, 11, 1, 0, tzinfo=UTC)
        # Days 0..9 complete except day 5 missing its last 5m candle.
        for day in range(10):
            day_start = base + timedelta(days=day)
            count = 288 if day != 5 else 287
            fives = [
                five_minute_candle(day_start + timedelta(minutes=5 * i))
                for i in range(count)
            ]
            repo.upsert_many(fives, source="exchange")
        service = HourlyRollupService(db)
        service.rollup("BTC-USD", target_granularity="ONE_DAY")
        day5 = base + timedelta(days=5)
        assert (
            repo.get_range("BTC-USD", "ONE_DAY", day5, day5 + timedelta(days=1)) == []
        )
        # Backfill the missing sub-candle; next cycle must repair day 5
        # even though days 6-9 were stored after it.
        repo.upsert_many(
            [five_minute_candle(day5 + timedelta(minutes=5 * 287))],
            source="exchange",
        )
        service.rollup("BTC-USD", target_granularity="ONE_DAY")
        repaired = repo.get_range(
            "BTC-USD", "ONE_DAY", day5, day5 + timedelta(days=1)
        )
        assert len(repaired) == 1 and repaired[0].is_complete is True

    def test_non_multiple_targets_store_nothing(self, db):
        repo = CandleRepository(db)
        hour = datetime(2026, 11, 16, 14, tzinfo=UTC)
        repo.upsert_many(hour_candles(hour), source="exchange")
        service = HourlyRollupService(db)
        # Finer than the source (1m) and the source itself cannot derive.
        assert service.rollup("BTC-USD", target_granularity="ONE_MINUTE") == 0
        assert service.rollup("BTC-USD", target_granularity="FIVE_MINUTE") == 0

    def test_products_do_not_mix(self, db):
        repo = CandleRepository(db)
        hour = datetime(2026, 11, 16, 14, tzinfo=UTC)
        repo.upsert_many(
            hour_candles(hour), source="exchange"
        )
        eth = HourlyRollupService(db)
        assert eth.rollup("ETH-USD") == 0
