# Sprint 29 — Gap recovery: startup backfill + contiguous-suffix evaluation

- **Roadmap sprint:** Post-roadmap bugfix from operator report (2026-12-16): after ~1–2 days offline, daily decisions show `data_gap` and stay blocked. Diagnosis: BTC ONE_DAY missing Dec 13–14, ETH missing Dec 14 (5m never backfilled for the offline window); the 250-candle warmup window contains the hole, so every daily decision refuses until it ages out (~250 days).
- **Status:** Done
- **Date:** 2026-12-16

## Root causes

1. **Startup gap blindness:** `CandleFeed` tracks last-stored candles in memory only. On (re)connect after the app was closed, `_fire_gaps` has no baseline and only backfills the last ~10 minutes — the whole offline period is never requested from REST, so 5m holes (and therefore derived 1d holes) are permanent.
2. **250-day poison window:** any hole inside the trailing warmup window makes the whole window non-contiguous → `data_gap` HOLD (Sprint 17 design). Correct for indicator integrity, but a single recent hole blocks trading for months instead of re-warming on the contiguous suffix.

## Goal

Offline periods self-heal at startup, and residual holes degrade to re-warmup on the newest contiguous suffix instead of a 250-day block.

## Scope

Files to create or change:

- `engine/src/trendbot/market_data/live_feed.py` — seed `_last_stored_start` from the repository (latest complete per product) before consuming; fire gap backfill on connect; backfill-failure events include `repr(exc)` (historical failures recorded empty messages).
- `engine/src/trendbot/strategies/base.py` — `contiguous_suffix(candles)` helper (candles after the last gap).
- `engine/src/trendbot/strategies/ema_rsi.py`, `donchian.py` — evaluate on the contiguous suffix when it meets `required_history`; `data_gap` HOLD only when the suffix itself is too short (explanation names the gap and needed count). Full-window behavior unchanged when contiguous.
- `engine/tests/test_live_feed.py` — startup seeding emits a gap from DB last-stored.
- `engine/tests/test_ema_rsi_strategy.py`, `test_donchian.py` — suffix evaluation pins (hole + long suffix evaluates; short suffix still `data_gap`).
- Operator DB repair: backfill missing 5m ranges via the importer tool (BTC Dec 13–15, ETH Dec 14–15, exact ranges from DB gaps; backup first; app closed), rollup derives the missing daily buckets, contiguity verified.
- `docs/sprints/sprint-29-gap-recovery.md` — this doc.
- Desktop rebuild at sprint end.

Out of scope: changing the 250-candle warmup, importer changes, alerting on gaps beyond existing events/notifications.

## Acceptance criteria

- [x] On startup the feed requests backfill from the last stored 5m candle to now (test-pinned), so offline periods heal without manual imports.
- [x] A hole inside the warmup window no longer blocks decisions when the post-gap suffix meets `required_history`; too-short suffixes still yield explicit `data_gap`.
- [x] Operator DB: BTC/ETH ONE_DAY contiguous over the newest 250 candles; latest daily signals are normal decisions (not `data_gap`).
- [x] Full suite green; exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-16):

- pytest engine -q: 516 passed (513 + 3 new: feed startup seeding fires gap from DB last-stored; EMA and Donchian suffix evaluation == suffix-only decisions; seeding-with-holes expectation updated to suffix no_crossover). Ruff clean; mypy clean (79 files); repo_checks OK.
- Incident repair on operator DB (backup engine.db.pre-sprint29.bak): imported missing 5m candles (BTC 121 for Dec 13-14, ETH 3 for Dec 14 - scattered dropped minutes had blocked whole daily buckets), rollup derived BTC +2 / ETH +1 ONE_DAY buckets; newest-260 daily series now contiguous for both products (0 gaps).
- Decision resumption verified on a snapshot COPY of the DB (operator app was running): BTC and ETH paper engines seed and decide hold/no_crossover - no data_gap. Packaged launch smoke deferred while operator instance runs; exe rebuilt for next restart.
- Desktop rebuilt/repackaged post-commit.

## Deviations & follow-ups

- Suffix evaluation re-warms indicators from the suffix start (EMAs seeded there), so decisions in the first ~250 candles after a gap use partially-warmed indicators — explicitly preferred over months of no trading; `required_history` still gates the minimum.
