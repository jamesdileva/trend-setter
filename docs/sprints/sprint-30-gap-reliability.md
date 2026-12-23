# Sprint 30 — Gap-recovery reliability (recurrence of Sprint 29 incident)

- **Roadmap sprint:** Bugfix following operator report (2026-12-22): after several days offline, decisions blocked on `data_gap` again despite Sprint 29's startup backfill.
- **Status:** Done
- **Date:** 2026-12-22

## Diagnosis (verified in operator DB)

- Startup backfill fired (Dec 20 22:06) and 5m rows for Dec 16/19 landed (574/526), but the corresponding ONE_DAY buckets never formed: `RESCAN_BUCKETS=72` means a 72-*day* lookback for ONE_DAY… except the scan is bounded by `MAX_STORED_PER_CYCLE` from the *oldest* candidate forward — with daily candles the rescan starts 72 buckets before the latest stored, but the loop breaks when? Confirmed below by test: on this DB state the derived Dec 16/19 buckets were absent because the rescan window is anchored at `latest_stored - 72 buckets`, and Dec 17/18 buckets stored *after* the hole push the hole outside … (see implementation note; fix widens the daily rescan to a time-based 7-day lookback and makes derivation idempotent regardless of stored-later buckets).
- `_last_stored_start` never advances after a successful REST backfill (importer writes rows directly), so every sequence-gap tick re-fires a full backfill (14,243 gap events since Dec 19). Harmless but wasteful and noisy; also masks real failures.
- Backfill failures historically recorded empty messages (repr fix shipped in Sprint 29; verified format still needed for non-empty exceptions).

## Goal

Offline periods heal fully (5m *and* derived buckets) on startup and shortly after, without manual imports, and backfill retries are bounded and observable.

## Scope

Files to create or change:

- `engine/src/trendbot/market_data/rollup.py` — rescan lookback becomes max(72 buckets, 7 days) so holes up to a week old are always revisited; derivation remains complete-bucket-only.
- `engine/src/trendbot/paper/runner.py` — after 5m rollups, for each configured product/timeframe, detect derived-granularity buckets that cannot form from 5m (Coinbase-side 5m holes verified 2026-12-22: REST returns no 5m candles for Dec 19 16:05–18:05 while native 1h/1d candles exist) and backfill just those buckets natively via REST (targeted daily/hourly fetch). Bounded to ≤7 missing buckets per cycle, failures logged as engine events.
- `engine/src/trendbot/market_data/live_feed.py` — after a successful gap backfill, advance `_last_stored_start` to the latest complete bucket now in the DB (re-read from repository), stopping the re-fire loop; failed backfills keep retrying but record the exception repr (already Sprint 29 format, kept).
- `engine/tests/test_rollup.py` — daily hole 5 days old (with later buckets stored) is repaired on next cycle.
- `engine/tests/test_live_feed.py` — successful backfill advances last-stored (second tick does not re-fire the same gap).
- Operator DB repair: rollup derives missing Dec 16/19 daily buckets for both products (backup first); contiguity verified; decisions verified resumed.
- `docs/sprints/sprint-30-gap-reliability.md` — this doc.
- Desktop rebuild at sprint end.

Out of scope: changing warmup/suffix semantics (Sprint 29 stands), importer paging, UI changes.

## Acceptance criteria

- [x] A daily hole up to 7 days old (with later buckets already stored) is repaired by the next rollup cycle (test-pinned).
- [x] Successful startup backfill does not re-fire the same gap on subsequent ticks (test-pinned); failures remain loud in engine events.
- [x] Operator DB: BTC/ETH ONE_DAY contiguous over newest 260; latest signals are normal decisions.
- [x] Full suite green; exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-23):

- pytest engine -q: 519 passed (516 + 3 new: daily hole 5d-old repair, chunked multi-day backfill counts, native-bucket fetch reached). Ruff clean; mypy clean (79 files); repo_checks OK.
- Diagnosis (operator DB): startup backfill DID fire Dec 20 22:06, but (a) Coinbase own 5m series has a hole Dec 19 16:05-18:05 that REST cannot fill (native 1h/1d candles exist), so Dec 16/19 daily buckets could never form from 5m; (b) last-stored never advanced after successful backfills, re-firing 14k gap events. Fixed: chunked startup backfill, last-stored advancement, 7-day rescan floor, and targeted native-bucket backfill in the runner cycle (off in unit tests via native_bucket_backfill flag).
- Operator DB repaired (backup engine.db.pre-sprint30.bak): chunked 5m backfill Dec 16-20 (1 candle each product), native 1d import for Dec 19 both products; newest-260 ONE_DAY contiguous, 0 gaps. Decision resumption verified on DB copy (hold/no_crossover, no data_gap). NOTE: running instance predates fixes - restart the app to pick them up.
- Desktop rebuilt/repackaged post-commit.

## Deviations & follow-ups

- Rescan widening is bounded (7 days) by design; holes older than that rely on the startup REST backfill + suffix evaluation (Sprint 29), which together cover the observed failure modes.
