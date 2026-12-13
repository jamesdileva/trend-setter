# Sprint 24 — Product + timeframe picker UI (deferred picker, delivered)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 23. Sprints 18/21 made the engine multi-product/multi-timeframe, but the desktop UI hardcoded BTC-USD in the candles IPC handler, `/paper/status`, and every card default — ETH was invisible in the app.
- **Status:** Done
- **Date:** 2026-12-13

## Goal

Make the selected product (BTC-USD/ETH-USD) and timeframe (5m/15m/1h/4h/1d) first-class in the desktop UI: one picker in the header drives chart, strategy config save/evaluate, backtest, compare, and per-product paper positions.

## Scope

Files to create or change:

- `engine/src/trendbot/api/app.py` — `/paper/status` gains a `positions` list (every supported product with size/side/avg entry); legacy `position` field (BTC) unchanged.
- `apps/desktop/electron/main.ts` — `strategy:get-current` forwards optional `productId`; `candles:get` uses the requested product (allowlisted BTC/ETH, default BTC) instead of hardcoding BTC-USD.
- `apps/desktop/electron/preload.ts`, `apps/desktop/src/types/electron.d.ts` — typed bridge signatures (`getStrategyCurrent(productId?)`, `getCandles(productId, timeframe)`), config view gains the Sprint 19/20 fields as optional.
- `apps/desktop/src/app/App.tsx` — Market picker (product + timeframe selects) holding selection state passed to all cards; defaults BTC-USD / 1d (the saved configs' timeframe).
- `apps/desktop/src/components/CandleChart.tsx` — product-aware fetch + price label.
- `apps/desktop/src/components/StrategyCard.tsx` — loads/saves the selected product's config (draft resets per product), saves with the picker timeframe, evaluates the selected product/timeframe.
- `apps/desktop/src/components/BacktestCard.tsx`, `StrategyCompareCard.tsx` — run for the selected product/timeframe with dynamic labels.
- `apps/desktop/src/components/PaperCard.tsx` — per-product position rows from the new `positions` list (legacy row retained when the list is absent).
- `apps/desktop/src/styles/app.css` — picker select styling.
- `engine/tests/test_paper_api.py` — positions list pin.
- Desktop rebuild/repackage at sprint end.

Out of scope: persisting picker selection across restarts (defaults are the saved configs' product/timeframe), editing ATR/entry-window fields in the form (engine/API support them; form keeps the four period fields), 1m in the picker (not derivable live; backtest-only via API).

## Acceptance criteria

- [x] Header picker switches product/timeframe; chart, strategy card, backtest, and compare all follow the selection (no hardcoded BTC-USD/1h left in renderer or IPC handlers).
- [x] Strategy card loads the selected product's saved config, resets its draft on product switch, and saves under the selected product + picker timeframe.
- [x] Paper card shows a position row per product (size/side/avg entry) from `/paper/status` `positions`; legacy response consumers unaffected.
- [x] `npm run typecheck` + `npm test` green; engine suite green; exe rebuilt and launch-smoke verified.

## Verification (fill in before closing)

Commands run and their results (2026-12-13):

- pytest engine -q: 496 passed (paper API test extended: /paper/status positions lists BTC+ETH, legacy position field unchanged). Ruff clean; mypy clean (77 files); repo_checks OK.
-Desktop: npm run typecheck clean; vitest 20 passed. Wiring verified by typecheck + code review (picker state in App flows to chart/strategy/backtest/compare; IPC handlers allowlist products; StrategyCard resets draft per product). GUI clicks cannot be driven headlessly here.
- Desktop rebuilt/repackaged post-commit; launch smoke verified.

## Deviations & follow-ups

- Picker selection is session state (not persisted); defaults match the saved daily configs.
- GUI interaction cannot be driven headlessly here — verification is typecheck/tests/build/launch-smoke plus code-level wiring review; picker clicks are for the operator's first run to confirm.
