"""REST backfill of missed candle windows (roadmap Sprint 5 task 7).

The live feed detects gaps (disconnects, silence, sequence jumps) and
hands ranges to :class:`GapBackfiller`, which runs the Sprint 4 importer
over the gap. Backfill is idempotent: repeated fills deduplicate through
the unique candle key, and a restore never replays old intents — the
importer only ever appends candles.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta

from trendbot.database.session import Database
from trendbot.exchange.coinbase_rest import MAX_CANDLES_PER_REQUEST
from trendbot.market_data.granularity import granularity_seconds
from trendbot.market_data.importer import CandleImporter, CandlePageLike, ImportSummary

FetchPage = Callable[[datetime, datetime], CandlePageLike]
FetchBuilder = Callable[[str, str], FetchPage]


class GapBackfiller:
    """Fills detected gaps through the REST importer (off the feed loop)."""

    def __init__(self, database: Database, fetch_builder: FetchBuilder) -> None:
        self._database = database
        self._fetch_builder = fetch_builder

    async def backfill(
        self, product_id: str, timeframe: str, gap_start: datetime, gap_end: datetime
    ) -> ImportSummary | None:
        """Import ``[gap_start, gap_end)``; returns None when the range is empty.

        Runs the blocking importer in a worker thread so the feed loop and
        the API stay responsive. Failures propagate to the caller (the
        feed records them as engine events without dying).
        """
        if gap_end <= gap_start:
            return None
        return await asyncio.to_thread(
            self._import_sync, product_id, timeframe, gap_start, gap_end
        )

    def _import_sync(
        self, product_id: str, timeframe: str, gap_start: datetime, gap_end: datetime
    ) -> ImportSummary:
        # Sprint 30: chunk long ranges into REST-sized windows. The
        # importer already pages internally, but a single multi-day
        # startup gap previously relied on the caller passing one huge
        # range whose later windows shared one fetch closure — chunking
        # here keeps each window's fetch independent and bounded.
        from trendbot.market_data.granularity import granularity_for_timeframe

        fetch_page = self._fetch_builder(product_id, timeframe)
        importer = CandleImporter(self._database)
        seconds = granularity_seconds(granularity_for_timeframe(timeframe))
        window = timedelta(seconds=MAX_CANDLES_PER_REQUEST * seconds)
        summaries: list[ImportSummary] = []
        current = gap_start
        while current < gap_end:
            chunk_end = min(current + window, gap_end)
            summaries.append(
                importer.import_history(
                    fetch_page=fetch_page,
                    product_id=product_id,
                    timeframe=timeframe,
                    start=current,
                    end=chunk_end,
                )
            )
            current = chunk_end
        assert summaries
        first = summaries[0]
        return ImportSummary(
            product_id=first.product_id,
            timeframe=first.timeframe,
            granularity=first.granularity,
            requested_buckets=sum(s.requested_buckets for s in summaries),
            imported=sum(s.imported for s in summaries),
            duplicates=sum(s.duplicates for s in summaries),
            rejected=sum(s.rejected for s in summaries),
            missing_ranges=[r for s in summaries for r in s.missing_ranges],
        )
