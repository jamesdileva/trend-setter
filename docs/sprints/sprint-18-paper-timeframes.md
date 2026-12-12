# Sprint 18 — Paper timeframes (audit D-2)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 17, driven by `claude-audit.md` finding D-2: only 5m/1h could actually run in paper; 4h/15m/1m saved configs idled silently. Audit §5e step 2.
- **Status:** Done
- **Date:** 2026-12-12

## Goal

Make every derivable timeframe (15m, 1h, 4h, 1d from the live 5-minute feed) actually run in the paper loop, and make non-derivable configs fail loudly instead of idling.

## Scope

Files to create or change:

- `engine/src/trendbot/market_data/granularity.py` — map `1d` → `ONE_DAY`.
- `engine/src/trendbot/strategies/config.py` — add `1d` to `SUPPORTED_TIMEFRAMES` (backtests/imports gain daily too).
- `engine/src/trendbot/market_data/rollup.py` — generalize `HourlyRollupService.rollup` to any target granularity that is a whole multiple of the 5m source (15m/1h/4h/1d), keeping Sprint 17's rescan; export `DERIVABLE_TARGETS`.
- `engine/src/trendbot/paper/runner.py` — derive all targets each cycle; non-derivable active config (1m) sets a loud `config_error` status + one notification instead of silent idle.
- `engine/src/trendbot/application/strategy_engine.py` — `set_config` rejects `1m` for the active (paper) config with a plain-language message; 1m remains available for backtests over imported history.
- `engine/src/trendbot/tools/import_history.py` — accept `1d`.
- `engine/tests/test_rollup.py`, `test_paper_runner.py`, `test_strategy_config.py`, `test_market_data.py`, `test_backtest_engine.py` — derivation, runner, validation, daily backtest pins.
- `docs/sprints/sprint-18-paper-timeframes.md` — this doc.
- Desktop rebuild/repackage + stale artifact cleanup (manual step at sprint end, no source change expected): rebuild engine exe (`pyinstaller ../build/engine.spec`), `npm run build`, `electron-builder --win` → `apps/desktop/dist-packaged/win-unpacked/trend-setter.exe`; remove superseded generated dirs (`app-release`, `dist-build`, PyInstaller work dirs).

Out of scope: desktop timeframe-picker UI (UI currently uses the saved config's timeframe; engine/API support 4h/1d/15m now), feed subscription change to 1m, percent-of-equity sizing, multi-product paper (P-1), RSI-ceiling default change (E-1).

## Acceptance criteria

- [x] Rollup derives complete FIFTEEN_MINUTE, FOUR_HOUR, and ONE_DAY buckets from 5m candles; incomplete buckets are not stored; ONE_HOUR behavior unchanged.
- [x] Paper runner with a 4h config derives FOUR_HOUR candles from stored 5m candles and evaluates (no silent idle); same path serves 15m/1d.
- [x] Saving a 1m active config is rejected with a plain-language reason; a pre-existing 1m config row makes the runner report `config_error` loudly (status + notification), never silent idle.
- [x] `1d` is a valid strategy timeframe (config validation, granularity mapping, daily backtest runs).
- [x] Full suite: `pytest`, `ruff check`, `mypy`, `scripts/repo_checks.py` green.
- [x] Desktop rebuilt: `apps/desktop/dist-packaged/win-unpacked/trend-setter.exe` refreshed from current sources; stale generated dirs cleaned.

## Verification (fill in before closing)

Commands run and their results (2026-12-12, Windows venv):

- `python -m pytest engine -q` — **458 passed** (451 + 7 new). New pins:
  rollup derives FIFTEEN_MINUTE (16 buckets), FOUR_HOUR, and ONE_DAY from
  5m candles and stores nothing for incomplete/non-multiple targets;
  paper runner with a 4h config derives 51 FOUR_HOUR buckets and reaches
  a real `no_crossover` decision; a pre-existing 1m config row yields a
  persistent `config_error` status + exactly one notification;
  `set_config` rejects 1m and accepts 5m/15m/1h/4h/1d; daily backtest
  over ONE_DAY candles trades; `1d` valid in config + granularity maps.
- `python -m ruff check engine` — clean.
- `python -m mypy engine/src` — clean (76 files).
- `python scripts/repo_checks.py` — OK.
- Desktop rebuild/repackage (2026-12-12): stale generated dirs removed
  (`app-release` 502 MB, `dist-build` 329 MB, PyInstaller work dirs;
  `build/engine.spec`, `apps/desktop/build` icon assets, `node_modules`,
  fresh `engine/dist` and `dist-packaged` kept). Engine rebuilt with
  PyInstaller (`build/engine.spec`, frozen exe boots, `/health` 200),
  desktop packaged with `npm run dist` (electron-builder → NSIS +
  win-unpacked). Launch smoke: `dist-packaged/win-unpacked/trend-setter.exe`
  starts, spawns the bundled engine (`/health` 200), shuts down cleanly.

## Deviations & follow-ups

- Desktop timeframe-picker UI deferred (engine/API ready); until it exists, timeframe changes go through the strategy config API.
- `1m` live paper remains unavailable by design (live feed records 5-minute candles); backtests/imports at 1m are unaffected.
