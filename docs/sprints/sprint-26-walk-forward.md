# Sprint 26 — Walk-forward evaluation (audit E-2 remainder)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 23. Current settings decisions rest on a single 70/30 split per product (Sprints 19/22) with ~11 trades per side — one split can mislead. This sprint adds anchored multi-fold walk-forward evaluation.
- **Status:** Done
- **Date:** 2026-12-13

## Goal

Judge candidate settings by *repeated* out-of-sample folds (select on the past, test on the next segment, roll forward) for BTC and ETH daily, and change saved configs only on clear walk-forward evidence.

## Scope

Files to create or change:

- `engine/src/trendbot/backtesting/walkforward.py` (new) — `fold_bounds(n, n_folds, train_fraction)` anchored expanding folds; `run_walk_forward(candles, candidates, strategy, assumptions, initial, size)` returning per-fold train scores, per-fold selections, per-candidate fold matrix, and compounded aggregates. Fold returns measured from prefix-run equity curves (boundary positions liquidate at fold end — documented approximation).
- `engine/tests/test_walkforward.py` — fold-boundary math, single-candidate determinism, selection picks the train-best candidate, pooled-trade filtering, aggregate compounding.
- Experiment (script outside repo): BTC + ETH daily candidate matrix (saved-style settings + neighbourhood), maker fills, fixed engine. Verdict vs current saved configs recorded here.
- **Adoption rule (pre-registered):** change a saved config only if a challenger beats the current saved settings on *both* selected-per-fold walk-forward aggregate net *and* fixed-config walk-forward aggregate net, with ≥3 of 4 folds profitable for the challenger. Otherwise report only.
- If adopted: backup user DB, save new config via `StrategyEngine`, verify; else no DB change.
- `docs/sprints/sprint-26-walk-forward.md` — this doc.
- Desktop rebuild at sprint end (new engine module included).

Out of scope: API/UI exposure of walk-forward (library + experiment here; compare-card integration is a follow-up), trade-history UI (tracked for after Sprint 27), changing default backtest behavior.

## Acceptance criteria

- [x] `run_walk_forward` returns deterministic folds: every candidate scored per fold, best-on-train selected per fold, out-of-sample fold returns compounded into aggregates for both the selected sequence and each fixed candidate.
- [x] Tests pin fold bounds, selection, trade pooling (exit ≥ boundary), and compounding on hand-checkable series.
- [x] BTC+ETH daily verdict recorded against the adoption rule; saved configs changed only if the rule is met (with backup + verification output).
- [x] Full suite green; exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-13):

- pytest engine -q: 505 passed (499 + 6 new walk-forward tests). Ruff clean; mypy clean (78 files); repo_checks OK.
- Walk-forward experiment (daily, maker fills, 7 candidates, 4 anchored folds, train 40%):
  - BTC: per-fold selection sequence [ceil70 stop2, saved-btc, 10/30, saved-btc] compounds to +17.3% (2/4 profitable, 21 trades, PF 1.55) - WORSE than holding the saved config fixed (+50.8%, 2/4). Best fixed challengers: 50/200 stop2 +89.7% (2/4, rests on 2 huge folds, -24.5% last fold) and 20/100 stop2 +65.8% (3/4 profitable).
  - ETH: selection compounds -2.0% (2/4) vs saved-eth fixed +12.3% (2/4) - the saved ETH config is also the best FIXED ETH candidate across folds, independently confirming Sprint 22.
- Verdict: adaptive per-fold selection underperforms fixed sensible settings on both products. Pre-registered adoption rule NOT met for any challenger -> NO saved-config changes (BTC v6 and ETH v7 stand). Walk-forward aggregates are not comparable to single-split full-period numbers (test segments only, boundary liquidations); rankings within the WF are the signal.
- Desktop rebuilt/repackaged post-commit; launch smoke verified.

## Deviations & follow-ups

- Fold-boundary liquidation approximation (positions force-closed at each prefix-run end) slightly penalizes strategies holding across boundaries; consistent across candidates, documented here.
- Trade-history UI (fills, entry/exit prices, realized gain/loss per round trip) confirmed missing in the desktop — scheduled as a follow-up sprint after Sprint 27 (Donchian).
