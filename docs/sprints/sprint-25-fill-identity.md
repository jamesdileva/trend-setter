# Sprint 25 — Fill identity collision fix + ledger repair (bugfix)

- **Roadmap sprint:** Post-roadmap bugfix found by investigating the live paper ledger (operator-reported position/cash puzzle, 2026-12-13): the Dec 2 sell filled and credited cash, but the position never zeroed — equity has double-counted since.
- **Status:** Done
- **Date:** 2026-12-13

## Root cause

Each app session constructs a fresh `FakeExchangeAdapter` whose deterministic IDs restart at `fake-000001` / `trade-1`. Fill identity is `exchange_order_id:trade_id` (unique). The Dec 2 sell (new session) collided with the Nov 22 buy (prior session): `apply_fill_idempotent` correctly deduped it, but `PaperTradingEngine._fill_exit` ignored the False return and credited sale proceeds anyway — cash restored, position still long, equity double-counted by one position value since. (Sprint 21 fixed the same class *within* a session via one shared adapter; this is the *across-restart* half.)

## Goal

Make paper fill identities unique across restarts, guarantee cash only moves when a fill actually applies, and repair the operator DB's phantom BTC position.

## Scope

Files to create or change:

- `engine/src/trendbot/exchange/fake.py` — unique exchange/trade IDs (uuid4) in `create_order`/`simulate_fill` instead of per-instance counters.
- `engine/src/trendbot/paper/engine.py` — `_fill_entry`, `_fill_entry_limit`, `_fill_exit`: check `apply_fill_idempotent` result; on duplicate, move no cash, cancel the intent (cancel_pending→canceled), record `last_fill_error` detail and count a rejection.
- `engine/tests/test_paper_engine.py` — cross-restart regression: buy in session 1, sell in session 2 (fresh adapter) zeroes the position and credits cash exactly once.
- `engine/tests/test_exchange.py` — distinct IDs across fresh adapter instances.
- Operator DB repair (script, backup first): compensating sell fill (unique repair identity, derived Dec 2 exit price ≈ $59,480) applied via `PositionRepository.apply_fill` zeroes the BTC position; cash untouched (already credited Dec 2). Pending Dec 12 ATR-sell intent is left for `recover()` to cancel on next launch.
- `docs/sprints/sprint-25-fill-identity.md` — this doc.
- Desktop rebuild/repackage at sprint end.

Out of scope: live adapter fill IDs (real exchange IDs are unique by construction), snapshot-series history correction (historical double-counted equity snapshots remain as recorded; go-forward marks are correct once flat).

## Acceptance criteria

- [x] Two fresh fake adapters never mint colliding order/trade IDs; both fills apply across sessions (position zeroes, cash moves once).
- [x] A duplicate fill reaching the paper engine moves no cash and leaves a visible `last_fill_error`.
- [x] User DB repaired: BTC position flat, cash unchanged ($979.02), repair fill recorded; backup verified present.
- [x] Full suite green; exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-13):

- pytest engine -q: 499 passed (496 + 3 new). Pins: fresh adapters mint distinct order/trade IDs; cross-restart sell zeroes the position and credits cash exactly once (the Dec 2026 phantom-position regression); duplicate fill rejected by the guard with last_fill_error and no cash movement.
- ruff clean; mypy clean (77 files); repo_checks OK.
- Operator DB repaired (backup engine.db.pre-sprint25.bak): compensating sell fill repair-sprint25/repair-1 at derived exit price 59477.89 applied via apply_fill_idempotent; BTC position flat (0), cash unchanged at 979.022371858041413. Pre-repair equity snapshots (Dec 2-13) overstate by the phantom position value and are left as immutable history.
- Desktop rebuilt/repackaged post-commit; launch smoke verified.

## Deviations & follow-ups

- Historical equity snapshots between Dec 2 and the repair overstate equity by the phantom position value; they are left as-is (immutable ledger history) — go-forward values are correct.
