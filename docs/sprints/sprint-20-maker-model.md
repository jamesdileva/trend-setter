# Sprint 20 — Maker-order modelling experiment (audit §5e step 5)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 19, driven by `claude-audit.md` §5e step 5: model maker (limit) fills honestly — fee saving is worthless if the order never fills. Experiment-first, like the Sprint 19 ATR walk-forward.
- **Status:** Done
- **Date:** 2026-12-12

## Goal

Add an opt-in limit-touch entry model to the backtester (maker fee on filled entries, conservative traded-through fills, expiry) and measure it against the market model on 1d/4h audit data before deciding whether paper should simulate resting limit orders.

## Scope

Files to create or change:

- `engine/src/trendbot/backtesting/assumptions.py` — `fill_model` (`"market"` default | `"limit_touch"`), `maker_fee_bps` (50), `limit_expiry_candles` (3); `maker_fee_rate`; validation.
- `engine/src/trendbot/backtesting/engine.py` — resting limit entries: fill at limit price only when a later candle trades through (`low < limit` for buys), maker fee on entry, taker fee on market exits; expiry + opposite-signal cancel; `maker_fills`/`limit_expiries` metrics. Market model byte-identical when toggle is off.
- `engine/src/trendbot/api/schemas.py`, `engine/src/trendbot/api/app.py` — backtest request fields for the toggle (defaults preserve current behavior).
- `engine/tests/test_backtest_engine.py` — limit-touch fill / exact-touch no-fill / expiry / invalid-model pins.
- Walk-forward experiment on audit data (script kept outside the repo; verdict recorded here): 1d IS 2019-2022 selects expiry, OOS 2023-2026 judges; 4h spot check. Adoption rule (pre-registered): adopt into paper only if 1d OOS net >= market net **and** IS net >= market net; otherwise the toggle stays default-off and paper is unchanged.
- Conditional, only on adoption: `engine/src/trendbot/paper/engine.py` + `exchange/fake.py` resting-limit simulation (touch fill, expiry abort, maker commission on entries).
- `docs/sprints/sprint-20-maker-model.md` — this doc.
- Desktop rebuild at sprint end (engine changed either way).

Out of scope: live post-only order placement (separate readiness work; note Sprint 14 A-3: live adapter currently sends `post_only=False`), queue-position modelling beyond traded-through, partial fills, maker exits (exits stay market/taker in this experiment).

## Acceptance criteria

- [x] Market model unchanged when toggle is off (existing hand-math tests pass untouched).
- [x] Limit-touch: entry fills at limit price with maker fee only on traded-through candles; exact touches do not fill; unfilled orders expire after `limit_expiry_candles` and are counted.
- [x] Experiment verdict recorded for 1d (IS/OOS) and 4h; paper wiring follows the pre-registered rule and the verdict is stated in Deviations.
- [x] Full suite green (`pytest`, `ruff`, `mypy`, `repo_checks`); exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-12, Windows venv):

- pytest engine -q: 477 passed (470 + 7 new: limit-touch fill at maker fee, exact-touch no-fill, expiry, invalid model, paper maker fill/expiry, runner default). Ruff clean, mypy clean (77 files), repo_checks OK.
- Experiment (repo engine, Bitstamp audit data, ceiling99):
  - 1D with ATR stop k=2: market IS +319.5%/DD31.5 (10 trades) OOS +55.6%/DD25.0 (11); limit-touch (expiry 1/3/5 identical - every entry traded through on the next daily candle, 0 expiries) IS +331.3%/DD30.4, OOS +60.7%/DD24.3.
  - 4h no stop, full period: market -15.5%/DD62.4 (159 trades); limit expiry3 +32.5%/DD49.6 (159 fills, 3 expiries).
- Adoption rule (pre-registered) MET on 1d (IS and OOS both >= market): paper entries now rest as maker limits by default in PaperLoopRunner (maker 50bps, expiry 3, entries only; exits stay market/taker). Backtest default remains market unless the toggle is requested.
- Desktop rebuilt/repackaged post-commit; launch smoke verified.

## Deviations & follow-ups

- Candle data cannot model queue position or intrabar sequence; traded-through (low < limit) is the conservative candle-level proxy and still flatters adverse selection somewhat — a paper-live discrepancy source to remember if adopted.
- Expected value framing: ~1%/round-trip fee saving compounds (~3 daily trades/year ≈ +3%/yr avoided drag before missed-fill effects); the experiment measures whether missed fills eat it.
