# Sprint 28 — Trade history (fills ledger → round trips → UI)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 27, from the operator's review: the UI showed current positions and signal history but no transaction history (what was bought/sold, at what price, realized gain/loss).
- **Status:** Done
- **Date:** 2026-12-13

## Goal

Show every completed round trip per paper account (entry/exit time and price, size, fees, realized PnL) in the desktop app, reconstructed FIFO from the durable fills ledger.

## Scope

Files to create or change:

- `engine/migrations/versions/<new>_intent_account_kind.py` — add `order_intents.account_kind` (default `'paper'`; all pre-existing intents are EMA-account, backfill correct by construction).
- `engine/src/trendbot/database/models.py` — `OrderIntent.account_kind`.
- `engine/src/trendbot/database/repositories.py` — `FillRepository.list_ordered(product_id=None)`, `ExchangeOrderRepository.by_exchange_id(...)`, `OrderIntentRepository.create(..., account_kind=...)`.
- `engine/src/trendbot/execution/intents.py` — `get_or_create_entry(..., account_kind="paper")` threaded through.
- `engine/src/trendbot/paper/engine.py` — pass `account_kind=self.account_kind` at both intent creations (entry + exit).
- `engine/src/trendbot/application/paper_trades.py` (new) — FIFO pairing per (product, account): fills attributed via exchange_orders → intent.account_kind; partial closes split lots; fees allocated pro-rata; returns closed trips (with realized PnL/return %) and still-open lots.
- `engine/src/trendbot/api/app.py` — `GET /paper/trades?account_kind=&product_id=&limit=` (token required; kind validated).
- `apps/desktop/electron/main.ts`, `preload.ts`, `src/types/electron.d.ts` — `getPaperTrades(accountKind)` bridge.
- `apps/desktop/src/components/PaperCard.tsx` — trade-history rows (latest first) under each account section, with realized total.
- `engine/tests/test_paper_trades.py` (new) — pairing math (full/partial closes, fee allocation), account attribution/filtering, repair-fill inclusion; API shape test in `test_paper_api.py`.
- `docs/sprints/sprint-28-trade-history.md` — this doc.
- Desktop rebuild at sprint end.

Out of scope: editing/deleting ledger history, tax reporting, live-account trade history (separate readiness work), charting cumulative realized PnL (table only).

## Acceptance criteria

- [x] `/paper/trades` returns FIFO-paired round trips per account with entry/exit price+time, size, fees, realized PnL and return %; open lots listed separately; unknown account kinds rejected plainly.
- [x] The operator's repaired BTC round trip (Nov 22 buy → Dec 2 repair sell) appears correctly in the EMA account history with its small realized loss.
- [x] Paper card shows history for both accounts (empty state when no trades); typecheck/vitest green.
- [x] Full suite green; exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-13):

- pytest engine -q: 513 passed (508 + 5 new: FIFO pairing full/partial with fee allocation, account attribution isolation, unknown-kind rejection, API round-trip + 400 shape). Ruff clean; mypy clean (79 files); repo_checks OK.
- Desktop: typecheck clean; vitest 20 passed.
- Real-DB verification (after migration b7e2c9a41f03 via standard upgrade path, backup taken): paper history = 1 trip (BTC buy 2026-11-22 @60832.4717 -> sell @59477.89257 repair fill, realized -20.98, -4.20%); donchian history empty. Note the repair fill's exit_time is its recording instant (2026-12-13), not the original Dec 2 exit - price/PnL are the derived Dec 2 economics.
- Desktop rebuilt/repackaged post-commit; launch smoke verified.

## Deviations & follow-ups

- Fill attribution falls back to the EMA (`paper`) account when an exchange-order/intent link is missing (pre-existing orphan fills) — documented in code; all paper-engine fills carry the link.
- Final-pass review (post-sprint): decide whether remaining deferred items (live post-only readiness, snapshot-history correction) merit further sprints before letting paper run long-term.
