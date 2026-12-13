# Sprint 23 — Honest metrics and benchmark (audit E-2)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 22, driven by `claude-audit.md` finding E-2: the 100%-invested buy-and-hold benchmark was compared against a ~50%-sized strategy, and risk-adjusted metrics (Sharpe/Sortino/Calmar), CAGR, trade distribution, and low-evidence warnings were missing.
- **Status:** Done
- **Date:** 2026-12-13

## Goal

Report backtest performance honestly: a same-risk benchmark, annualized risk-adjusted metrics, trade-distribution extremes, and an explicit evidence-strength note whenever a result rests on few trades.

## Scope

Files to create or change:

- `engine/src/trendbot/backtesting/engine.py` — `BacktestMetrics` gains `cagr_pct`, `sharpe_ratio`, `sortino_ratio`, `calmar_ratio`, `benchmark_exposure_matched_pct`, `worst_trade_pct`, `best_trade_pct` (all defaulted for compatibility); computed in `_metrics` from the equity curve/trades; surfaced in `summary_dict`. Existing metric fields and values unchanged.
- `engine/src/trendbot/application/backtest_service.py` — persist the new metrics; `evidence_note(trade_count)` helper (≥30 solid, 10–29 small sample, 3–9 weak, <3 too few) returned top-level and for the out-of-sample split.
- `engine/src/trendbot/application/strategy_compare.py` — benchmark dict gains `exposure_matched_net_return_pct` (fee-adjusted buy-and-hold at the strategy's 50% sizing fraction); caveats mention exposure matching.
- `apps/desktop/src/components/BacktestCard.tsx`, `StrategyCompareCard.tsx` — show the same-risk benchmark (labeled as such, 100% buy-and-hold retained as secondary context), CAGR/Sharpe rows when present, and the evidence note.
- `engine/tests/test_backtest_engine.py`, `test_backtest_results.py`, `test_strategy_compare.py` — metric pins (hand-checkable CAGR/fair-benchmark cases, flat-series None guards, evidence thresholds).
- Desktop component tests if the cards have coverage; at minimum `npm run typecheck` + `npm test`.
- `docs/sprints/sprint-23-honest-metrics.md` — this doc.
- Desktop rebuild at sprint end.

Metric definitions (fixed here to avoid drift):
- Per-candle simple returns from consecutive equity-curve points; population standard deviation.
- Sharpe = mean/std × √periods-per-year (risk-free 0); Sortino uses downside deviation over all observations; None when the denominator is 0/non-positive.
- CAGR from span years (365.25-day years) between first/last candle; Calmar = CAGR ÷ max drawdown.
- Exposure-matched benchmark = fee-adjusted buy-and-hold return (entry/exit fills + fees, same assumptions) × sizing fraction (position_size ÷ initial_quote). It matches initial capital-at-risk; it does not match the strategy's in/out timing — labeled an approximation in UI/docs.

Out of scope: full walk-forward engine (multi-fold anchored evaluation remains a follow-up; the existing 70/30 holdout and compare OOS ranking stay), changing strategy selection logic, maker-model defaults.

## Acceptance criteria

- [x] `summary_dict` exposes CAGR, Sharpe, Sortino, Calmar, exposure-matched benchmark, worst/best trade without removing or altering existing fields.
- [x] Fair-benchmark hand-math pin: fee-adjusted B&H at 50% sizing (e.g. +100% price move at 1% fees ⇒ +48.02%).
- [x] Flat/degenerate series yield None (not crashes) for ratio metrics; evidence thresholds pinned at 2/3/9/10/29/30 trades.
- [x] Compare benchmark includes the exposure-matched figure; desktop cards label benchmarks honestly and show the evidence note.
- [x] Full verify: engine pytest/ruff/mypy/repo_checks + desktop typecheck/vitest; exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-13):

- pytest engine -q: 496 passed (483 + 13 new). Pins: exposure-matched benchmark hand-math (+100% move at 1% fees = +48.02% at 50% sizing, in engine and compare), 2-year CAGR ~22.5%, flat-series ratio Nones, worst/best trade, evidence thresholds at 0/2/3/9/10/29/30 trades.
- ruff clean; mypy clean (77 files); repo_checks OK (232 files).
- Desktop: npm run typecheck clean; vitest 20 passed. Cards now label the 100% benchmark as such, show the same-risk figure, CAGR/Sharpe/Sortino/Calmar/worst/best rows when present, and the evidence note for full and out-of-sample results.
- Desktop rebuilt/repackaged post-commit; launch smoke verified.

## Deviations & follow-ups

- Walk-forward evaluation deferred (see Scope): multi-fold anchored walk-forward is a separate sprint; until then the single 70/30 holdout plus compare-card OOS ranking carry the out-of-sample burden, and evidence notes say how thin the trade counts are.
