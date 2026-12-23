"""Derived higher-timeframe candles from the live 5-minute feed.

The live feed stores FIVE_MINUTE candles only (architecture.md §7). Strategy
configs saved with a larger timeframe (15m/1h/4h/1d) need those buckets to
exist before anything can evaluate them. This service derives any whole
multiple of the 5-minute source (Sprint 18, audit D-2) from complete
5-minute candles via the shared, validated aggregation helper.

Only fully complete buckets are stored: ``upsert_many`` conflicts on the
candle key and does nothing, so an incomplete bucket stored today would
block its complete replacement tomorrow. Late-arriving 5-minute candles
(backfill) are picked up by rescanning the last ``RESCAN_BUCKETS`` buckets
every cycle (audit D-1): previously the scan only moved forward from the
latest stored hour, so an hour skipped while incomplete stayed a permanent
hole once a later hour was stored.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trendbot.database.repositories import CandleRepository
from trendbot.database.session import Database
from trendbot.market_data.aggregate import aggregate_candles
from trendbot.market_data.granularity import bucket_floor, granularity_seconds

SOURCE_GRANULARITY = "FIVE_MINUTE"
# Historical default target (kept for existing callers/tests).
TARGET_GRANULARITY = "ONE_HOUR"
# Every target the paper loop derives from the 5-minute feed (Sprint 18).
# FIVE_MINUTE itself comes straight from the feed and needs no derivation;
# ONE_MINUTE cannot be derived from 5-minute candles at all.
DERIVABLE_TARGETS: tuple[str, ...] = (
    "FIFTEEN_MINUTE",
    "ONE_HOUR",
    "FOUR_HOUR",
    "ONE_DAY",
)
MAX_STORED_PER_CYCLE = 48
MAX_CATCHUP_HOURS = MAX_STORED_PER_CYCLE  # historical alias (per-call cap)
# Audit D-1: how far back each cycle looks for buckets skipped while their
# 5-minute sub-candles were missing (bounded so the scan stays cheap).
# Counted in target buckets: 72 hours for ONE_HOUR, 72 days for ONE_DAY —
# plus a 7-day floor (Sprint 30) so recent holes are always revisited
# regardless of target granularity.
RESCAN_BUCKETS = 72
RESCAN_HOURS = RESCAN_BUCKETS  # historical alias
RESCAN_MIN_DAYS = 7


class HourlyRollupService:
    """Derive and store higher-timeframe candles from stored FIVE_MINUTE candles.

    Historical name retained (Sprint 15 built the hourly derivation);
    Sprint 18 generalized the target granularity.
    """

    def __init__(self, database: Database) -> None:
        self._candles = CandleRepository(database)

    def rollup(
        self,
        product_id: str,
        *,
        now: datetime | None = None,
        target_granularity: str = TARGET_GRANULARITY,
    ) -> int:
        """Store every newly complete ``target_granularity`` bucket.

        Returns the number stored. Buckets are considered in ascending
        order, rescanning the last ``RESCAN_BUCKETS`` buckets for holes
        (audit D-1) plus all forward buckets after the latest stored one,
        bounded by ``MAX_STORED_PER_CYCLE`` stores per call so a long
        outage catches up over a few cycles instead of one burst.
        Targets that are not a whole multiple of the 5-minute source
        (including anything finer) store nothing.
        """
        moment = now or datetime.now(UTC)
        source_seconds = granularity_seconds(SOURCE_GRANULARITY)
        target_seconds = granularity_seconds(target_granularity)
        if target_seconds <= source_seconds or target_seconds % source_seconds != 0:
            return 0
        ratio = target_seconds // source_seconds

        latest_stored = self._candles.latest_complete_start(product_id, target_granularity)
        latest_source = self._candles.latest_complete_start(product_id, SOURCE_GRANULARITY)
        if latest_source is None:
            return 0

        # A bucket is derivable when every one of its 5-minute candles is
        # complete — the newest possible bucket ends at the floor of the
        # newest complete source candle.
        oldest_source = self._candles.oldest_start(product_id, SOURCE_GRANULARITY)
        if oldest_source is None:
            return 0
        oldest_bucket = bucket_floor(oldest_source, target_seconds)
        if latest_stored is None:
            first_candidate = oldest_bucket
        else:
            # Sprint 30: lookback is max(72 buckets, 7 days) so a hole a
            # few days old is revisited even for coarse targets whose
            # later buckets were stored meanwhile (Dec 2026 incident).
            lookback_seconds = max(
                RESCAN_BUCKETS * target_seconds,
                RESCAN_MIN_DAYS * 24 * 3600,
            )
            rescan_start = latest_stored - timedelta(seconds=lookback_seconds)
            first_candidate = max(oldest_bucket, rescan_start)
        # The newest derivable bucket is the one containing the newest
        # complete 5-minute candle — but only when that bucket already has
        # its final sub-candle; otherwise the previous bucket is the newest
        # one we can fully cover.
        newest_bucket = bucket_floor(latest_source, target_seconds)
        bucket_fully_covered = latest_source == newest_bucket + timedelta(
            seconds=target_seconds - source_seconds
        )
        last_candidate = (
            newest_bucket
            if bucket_fully_covered
            else newest_bucket - timedelta(seconds=target_seconds)
        )

        # Buckets already stored in the scan window are skipped; missing
        # ones (holes from interrupted feeds) are retried now that their
        # 5-minute sub-candles may have been backfilled.
        already_stored = {
            candle.start_time
            for candle in self._candles.get_range(
                product_id,
                target_granularity,
                first_candidate,
                last_candidate + timedelta(seconds=target_seconds),
            )
            if candle.is_complete
        }

        stored = 0
        bucket = first_candidate
        while bucket <= last_candidate and stored < MAX_STORED_PER_CYCLE:
            window_end = bucket + timedelta(seconds=target_seconds)
            if bucket in already_stored:
                bucket = window_end
                continue
            sub_candles = self._candles.get_range(
                product_id, SOURCE_GRANULARITY, bucket, window_end
            )
            complete_sub = [candle for candle in sub_candles if candle.is_complete]
            if len(complete_sub) == ratio:
                derived = aggregate_candles(
                    complete_sub,
                    from_granularity=SOURCE_GRANULARITY,
                    to_granularity=target_granularity,
                )
                complete = [
                    candle
                    for candle in derived
                    if candle.is_complete and candle.start_time < moment
                ]
                if complete:
                    stored += self._candles.upsert_many(complete, source="derived_5m")
            bucket = window_end
        return stored
