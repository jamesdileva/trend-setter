# Sprint 21 — Multi-product paper trading (audit P-1)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 20, driven by `claude-audit.md` finding P-1 / §5e step 6: `PaperLoopRunner` built one engine for the single saved config's product; ETH never traded despite `products=(BTC,ETH)`.
- **Status:** Done
- **Date:** 2026-12-12

## Goal

Run one paper engine per configured product (BTC + ETH) with per-product active configs, shared cash/exposure caps, and a backward-compatible aggregate status.

## Scope

Files to create or change:

- `engine/src/trendbot/database/repositories.py` — `StrategyConfigRepository.get_active(name, product_id=None)` and product-scoped `save_active` deactivation (product parsed from `config_json`; no schema migration). Versions stay global per name (documented).
- `engine/src/trendbot/application/strategy_engine.py` — `current_config(product_id=None)` (primary = BTC-USD active if present, else latest active); `record_decision` resolves by the decision's product; `evaluate` uses the requested product's config when one exists.
- `engine/src/trendbot/api/app.py` — `/strategy/current` accepts optional `product_id` query (default behavior unchanged for the desktop).
- `engine/src/trendbot/paper/runner.py` — per-product engines dict with per-engine `PaperStatus`; cycle rolls up all products/targets, builds/rebuilds per product independently, keeps the 1m loud-error per product, aggregates status (primary fields + true total equity + `details["by_product"]`); legacy `_engine` alias kept for compatibility.
- `engine/tests/test_strategy_persistence.py` (or repository tests), `test_paper_runner.py`, `test_strategy_api.py` — per-product actives coexist; dual-engine run processes both products with independent positions on shared cash; unconfigured product creates no engine; aggregate status shape.
- `docs/sprints/sprint-21-multi-product-paper.md` — this doc.
- Desktop rebuild/repackage at sprint end.

Out of scope: desktop product/timeframe pickers (saved-config API is per-product already; UI follow-up), per-product accounts (cash stays shared by design), aggregate equity-snapshot recording (each engine still records cash+own-position snapshots; aggregate status equity is computed correctly — snapshot series remains an approximation, noted in Deviations), ETH parameter tuning (ETH activates only when an ETH config is saved; defaults mirror BTC until tested on ETH data).

## Acceptance criteria

- [x] Saving BTC and ETH configs leaves both active; re-saving BTC deactivates only the old BTC row; `current_config(product)` returns the right row; legacy no-arg call returns the primary.
- [x] Runner with BTC+ETH configs builds two engines, processes both products' candles, positions independent, cash debited for both; exposure counted across products by the risk gate.
- [x] Product without a config creates no engine and does not block the configured product; a 1m config for one product raises its loud `config_error` without stopping the other.
- [x] Aggregate `PaperStatus.snapshot()` keeps every legacy field; `details["by_product"]` carries per-product summaries; single-product behavior/tests unchanged.
- [x] Full suite green; exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-12, Windows venv):

- pytest engine -q: 483 passed (477 + 6 new). Pins: per-product actives coexist and resave isolation; dual-engine run trades BTC+ETH on shared cash with independent positions; unconfigured product creates no engine; 1m-for-ETH loud error does not stop BTC.
- Bug caught by the dual-engine test: per-engine FakeExchangeAdapter instances collide on deterministic IDs (fake-000001/trade-1), so the second product's fill was deduped as a duplicate in the shared ledger. Fix: one shared adapter per PaperLoopRunner session.
- ruff clean; mypy clean (77 files); repo_checks OK (230 files).
- Desktop rebuilt/repackaged post-commit; launch smoke verified (user DB has only the BTC daily config, so ETH correctly stays unconfigured until an ETH config is saved).

## Deviations & follow-ups

- Config `version` numbers remain global per strategy name (BTC v5, ETH v6…), not per-product sequences — cosmetic only.
- Equity snapshots in `balance_snapshots` are recorded per engine (cash + own position); with two products the series interleaves two partial valuations. The aggregate status equity is exact; a single aggregate recorder is a follow-up.
- Desktop UI still shows the primary (BTC) product's position; per-product detail is available in `details["by_product"]` for a future UI pass.
