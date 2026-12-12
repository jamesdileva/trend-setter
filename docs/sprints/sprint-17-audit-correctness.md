# Sprint 17 — Audit correctness fixes (post-roadmap)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 16, driven by `claude-audit.md` (adversarial audit, 2026-12-10) whose claims were re-verified against the codebase and re-run experiments in `audit_experiments/` before implementation.
- **Status:** Done (CI green on `main`)
- **Date:** 2026-12-12

## Goal

Fix the audit's correctness findings (S-2, S-3 entry-loss policy, B-1, B-2, D-1, P-2, P-3, L-1) so indicators, sizing, fees, rollup, and pending fills behave as documented in both backtest and paper paths.

## Scope

Files to create or change:

- `engine/src/trendbot/strategies/base.py` — `warmup_history()` default (= `required_history`).
- `engine/src/trendbot/strategies/config.py` — `entry_window_candles` config (default 4, validated 1–20, hashed).
- `engine/src/trendbot/strategies/ema_rsi.py` — warmup = max(required, 5×slow); contiguous-window `data_gap` HOLD; recent-cross entry window (`bullish_crossover_recent_rsi_ok`).
- `engine/src/trendbot/strategies/donchian.py` — `data_gap` HOLD guard.
- `engine/src/trendbot/backtesting/engine.py` — trailing warmup window; B-1 shrink-to-fit sizing (`min(target, cash/(1+fee))`) + `skipped_entries` counter in metrics.
- `engine/src/trendbot/backtesting/results.py` / metrics — surface skipped count if needed.
- `engine/src/trendbot/paper/engine.py` — warmup window seed/trim; B-2 shrink-to-fit + fee-aware gate; P-2 fee sync from assumptions; P-3 fill-time re-gate (controls + affordability, abort → `rejected`); L-1 truthful `open_orders_count` + consecutive-rejection cooldown; S-3 missed-signal detection on seed.
- `engine/src/trendbot/exchange/fake.py` — configurable `fee_rate` for `simulate_fill` (default unchanged 1%).
- `engine/src/trendbot/risk/manager.py` — `estimated_fee` in affordability check.
- `engine/src/trendbot/market_data/rollup.py` — rescan last 72h for holes each cycle.
- `engine/src/trendbot/application/strategy_engine.py` — evaluate over warmup window; config round-trips `entry_window_candles`.
- `engine/src/trendbot/api/schemas.py`, `engine/src/trendbot/api/app.py` — `entry_window_candles` request fields.
- `engine/tests/test_ema_rsi_strategy.py`, `test_backtest_engine.py`, `test_paper_engine.py`, `test_rollup.py`, `test_risk_limits.py`, `test_donchian.py`, `test_indicators.py` — regression/pinning tests.
- `docs/research/strategy-notes.md` — honest exit/cooldown/drawdown wording (S-4/L-1/L-2).
- `docs/sprints/sprint-17-audit-correctness.md` — this doc.

Out of scope (later sprints, per audit §5e): timeframe generalization (4h/1d paper, D-2), percent-of-equity sizing as a strategy-visible change beyond shrink-to-fit correctness (B-2 follow-up), multi-product paper (P-1), maker-order modelling, benchmark/metrics overhaul (E-2), RSI-ceiling default change (E-1 — evidence recorded in audit; default stays 70 this sprint), Donchian paper trading (E-3).

## Acceptance criteria

- [x] S-2: slow EMA computed over ≥5×slow trailing window in backtester, paper, and StrategyEngine; reference-EMA pinning test passes.
- [x] B-1: backtester with cash < $505 still enters (shrunk size); `skipped_entries` reported; lockout regression test passes.
- [x] B-2/P-3: paper gate is fee-aware; cash $503 fixture can no longer go negative; cash $450 can still trade (shrunk); pending fill aborted (intent `rejected`) if paused/kill-switched/unaffordable at fill time.
- [x] D-1: rollup repairs a hole created before a later hour was stored; non-contiguous windows yield explicit `data_gap` HOLD in both strategies.
- [x] P-2: paper fill commission follows `FeeAssumptions.fee_bps` (non-default rate test).
- [x] S-3: bullish cross within `entry_window_candles` enters while flat with RSI ok (exact-bar reason preserved at offset 0); missed crosses in a seed window are counted and notified.
- [x] L-1: `open_orders_count`/`cooldown_active` reflect real engine state; strategy-notes wording matches implemented behavior.
- [x] Full suite: `pytest`, `ruff check`, `mypy`, `scripts/repo_checks.py` green.

## Verification (fill in before closing)

Commands run and their results (2026-12-12, Windows venv):

- `python -m pytest engine -q` — **451 passed** (434 baseline + 17 new).
  New/updated pins: reference-EMA full-history test and `warmup_history`
  250 assertion; recent-cross recovery vs exact-bar (`entry_window_candles=1`);
  `data_gap` HOLDs in both strategies; B-1 shrunk-entry below $505 +
  `skipped_entries` counter; B-2 cash-$503 never-negative (gapless fixture)
  and gap-up fill abort; P-3 pause/kill fill aborts; P-2 `fee_bps=50`
  halves paper commission; fee-aware risk gate; rollup hole repair;
  missed-signal seed count; cooldown after 3 rejections. Two pre-existing
  fixture bugs exposed by the guards were fixed (duplicate/missing
  timestamps in sustained-uptrend and bearish-window fixtures).
- `python -m ruff check engine` — clean.
- `python -m mypy engine/src` — clean (76 files).
- `python scripts/repo_checks.py` — OK (256 files).
- Audit experiments re-run post-fix (`audit_experiments/lockout.py`):
  last repo trade now 2026-12-10 at $79.73 equity (was: stuck at
  2026-06-09 / $423.02) — the backtester no longer locks out below $505.

## Deviations & follow-ups

- B-2 percent-of-equity sizing deferred: this sprint implements shrink-to-fit fixed-target sizing (never negative, never stalled) identically in paper and backtester to preserve parity; percent-of-equity remains the §5e step-4 follow-up.
- `data_gap` guard refuses decisions for the full warmup window containing a hole; rollup rescan + backfill repair is the primary mitigation (a permanent hole ages out after warmup bars).
- S-3 recent-cross default window is 4 candles; exact-bar semantics remain available with `entry_window_candles=1`.
- Audit `claude-audit.md` + `audit_experiments/` remain untracked working files (data pickle kept locally for re-runs; raw downloads removed).
