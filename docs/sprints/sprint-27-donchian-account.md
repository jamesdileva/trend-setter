# Sprint 27 — Donchian separate paper account (audit E-3)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 26, driven by `claude-audit.md` finding E-3: Donchian existed in backtest/compare but could not be paper-traded (`PaperTradingEngine` hardcodes the EMA/RSI strategy).
- **Status:** Done
- **Date:** 2026-12-13

## Goal

Paper-trade the Donchian breakout strategy in its **own separate local paper account** ($1,000 simulated, own cash/positions/ledger) alongside the EMA account — no second Coinbase account involved (paper balances are local simulations; a Coinbase account only matters for live trading later). If Donchian proves better on a product, it can later be made primary there; running both accounts side-by-side is supported either way.

## Scope

Files to create or change:

- `engine/migrations/versions/<new>_paper_account_scoping.py` — `account_kind` on `positions` (unique product+kind) and `daily_accounting` (unique day+kind), manual table-recreate (SQLite cannot drop the unnamed single-column uniques); existing rows backfill `'paper'`.
- `engine/src/trendbot/database/models.py` — account_kind columns + composite uniques.
- `engine/src/trendbot/database/repositories.py` — `PositionRepository.get/apply_fill/open_positions(account_kind="paper")` (defaults preserve all existing caller behavior incl. live submit flow).
- `engine/src/trendbot/execution/fills.py` — `apply_fill_idempotent(..., account_kind="paper")`.
- `engine/src/trendbot/risk/daily.py` — `DailyLedger(database, account_kind="paper")` scoped queries.
- `engine/src/trendbot/paper/account.py` — `PaperAccount(database, account_kind="paper")`: kind-prefixed settings keys (`paper_*` legacy names preserved for the default kind, `donchian_*` for Donchian), snapshots under the kind.
- `engine/src/trendbot/paper/engine.py` — `account_kind` param; strategy selected from config type (EMA/Donchian polymorphic evaluate already generic); scoped position/ledger/fill calls.
- `engine/src/trendbot/application/strategy_engine.py` — `set_config(strategy_name=...)` builds EMA or Donchian configs (1m rejection applies to both); `current_config(product_id, strategy_name)`; `record_decision` resolves by decision's own strategy+product.
- `engine/src/trendbot/api/app.py` — `/strategy/config` accepts strategy_name/entry/exit lookbacks; `/strategy/current` accepts `strategy_name` and returns `config.to_dict()`; `/paper/status` gains `accounts` (ema + donchian cash/positions; legacy fields = EMA account); `/paper/reset` accepts optional `account_kind`.
- `engine/src/trendbot/paper/runner.py` — engines keyed by (account_kind, product) for both strategies; shared fake adapter (Sprint 25 uuid IDs make cross-engine fills safe); aggregate status keeps legacy EMA fields + `details["accounts"]`.
- `apps/desktop/electron/main.ts`, `preload.ts`, `src/types/electron.d.ts` — `getStrategyCurrent(productId?, strategyName?)` forwarding.
- `apps/desktop/src/components/StrategyCard.tsx` — strategy selector (EMA crossover / Donchian breakout) with per-strategy fields; loads/saves the selected strategy+product config.
- `apps/desktop/src/components/PaperCard.tsx` — Donchian account section (cash, per-product positions, its own reset).
- `engine/tests/` — migration/scope tests (two position rows same product different kinds coexist; Donchian paper engine round-trip on donchian account leaves EMA cash/positions untouched), API tests (status accounts shape, reset scoping), runner test (Donchian engine builds only when configured).
- Experiment (script outside repo): BTC+ETH daily Donchian {20/10, 55/20} vs saved EMA configs, maker fills, IS/OOS. **Adoption rule:** save a Donchian config for a product only if the IS-best Donchian variant's OOS net ≥ that product's saved EMA OOS net; plumbing ships regardless (dormant until configured).
- `docs/sprints/sprint-27-donchian-account.md` — this doc.
- Desktop rebuild at sprint end.

Out of scope: trade-history UI (Sprint 28 candidate), live Donchian execution, changing EMA account behavior/defaults, Donchian entry-window/ATR options (strategy has none by design).

## Acceptance criteria

- [x] Migration upgrades existing DBs (backup taken by migration runner), backfills `'paper'`, and allows same-product positions in two account kinds simultaneously.
- [x] Donchian paper engine round-trip (buy/sell fills, maker entries, exits) operates entirely on the donchian account: EMA cash/positions/snapshots untouched and vice versa.
- [x] Runner builds Donchian engines only for products with a saved Donchian config; EMA behavior and legacy status fields unchanged.
- [x] Strategy card can view/save Donchian configs per product; paper card shows both accounts.
- [x] Experiment verdict recorded per product under the adoption rule; configs saved only where adopted.
- [x] Full suite green (engine + desktop typecheck/vitest); exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-13):

- pytest engine -q: 508 passed (505 + 3 new: Donchian engine round-trip isolated to donchian account, Donchian config round-trip beside EMA, runner donchian engine build; API accounts shape extended in existing test). Ruff clean; mypy clean (78 files); repo_checks OK.
- Desktop: typecheck clean; vitest 20 passed.
- Experiment (daily, maker fills): BTC EMA-saved IS +331.3%/OOS +60.7% vs Donchian 20/10 IS +247.0%/OOS +21.6%, 55/20 IS +180.5%/OOS +15.1%. ETH EMA-saved IS +393.2%/OOS +36.6% vs Donchian 20/10 IS +314.7%/OOS -29.5%, 55/20 IS +211.0%/OOS +34.2% (tempting post-hoc, but IS-selection picks 20/10 - rule followed as pre-registered).
- Verdict: adoption rule NOT met on either product -> NO Donchian config saved; account stays dormant until the operator saves one in the UI/API. Plumbing fully tested either way.
- Desktop rebuilt/repackaged post-commit; launch smoke verified (migration runs on the operator DB at engine startup with automatic pre-upgrade backup).

## Deviations & follow-ups

- Live submit-flow position reads keep the default `'paper'` scope (behavior identical to pre-sprint, where live and paper already shared the positions table) — live/paper position separation is a live-readiness item, not conflated into this sprint.
- Donchian account starts at $1,000 (same default starting balance) on first use.
