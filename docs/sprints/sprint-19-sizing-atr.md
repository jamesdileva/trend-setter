# Sprint 19 — Percent-of-equity sizing + ATR stop (audit §5e step 4)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 18, driven by `claude-audit.md` §5e step 4 and the Sprint 18 re-baseline (fixed engine, Bitstamp data, default costs): 1h −100%, 4h ceiling-off +14.5% (DD 44%, 159 trades), **1d ceiling-off +290% (DD 23%, 22 trades)** — daily selected as the saved paper config (v5, 400 imported ONE_DAY candles).
- **Status:** Done
- **Date:** 2026-12-12

## Goal

Replace fixed-dollar sizing with percent-of-equity sizing in paper and backtester (parity), and add an optional ATR protective stop tested walk-forward before enabling it anywhere.

## Scope

Files to create or change:

- `engine/src/trendbot/paper/engine.py` — `position_fraction` (default 0.5); target = min(equity×fraction, explicit cap, risk per-order cap, affordable incl. fee). `position_size_quote` becomes an optional cap (default None).
- `engine/src/trendbot/backtesting/engine.py` — desired entry notional = cash × (position_size_quote/initial_quote) at entry (flat ⇒ equity == cash), capped by affordability; passes `entry_price` into the strategy position.
- `engine/src/trendbot/strategies/decisions.py` — `StrategyPosition.entry_price` (back-compatible default None).
- `engine/src/trendbot/strategies/indicators/atr.py` — Wilder ATR (new).
- `engine/src/trendbot/strategies/config.py` — `atr_period` (14), `stop_atr_multiple` (None = off), validated + hashed.
- `engine/src/trendbot/strategies/ema_rsi.py` — ATR stop exit (`atr_stop_exit`) when long with known entry price; `required_history` accounts for ATR warm-up when enabled.
- `engine/src/trendbot/paper/engine.py` — `_position()` supplies `average_entry_price`.
- `engine/src/trendbot/application/strategy_engine.py`, `engine/src/trendbot/api/schemas.py`, `engine/src/trendbot/api/app.py` — ATR fields round-trip (old stored rows default safely).
- `engine/tests/test_indicators.py`, `test_ema_rsi_strategy.py`, `test_backtest_engine.py`, `test_paper_engine.py`, `test_strategy_config.py` — pins.
- Walk-forward ATR experiment on audit data (script kept outside the repo; verdict recorded here).
- `docs/sprints/sprint-19-sizing-atr.md` — this doc.
- Desktop rebuild/repackage at sprint end (same pipeline as Sprint 18).

Out of scope: enabling the ATR stop by default or in the saved config without walk-forward evidence; Donchian stop; raising `RiskLimits` defaults; multi-product paper (P-1).

## Acceptance criteria

- [x] Paper entry size scales with equity (half-equity at $400 cash ⇒ half the $1000-cash size), never exceeds caps/affordability; existing fee/gate tests unchanged.
- [x] Backtester entry size scales with current cash at the same fraction (second-round pin); single-trade hand-math unchanged.
- [x] ATR stop: fires `atr_stop_exit` only when enabled + long + entry price known + close below entry − k×ATR; disabled by default in code (saved config v6 enables k=2.0 per walk-forward verdict).
- [x] Walk-forward verdict recorded (IS-selected k vs no-stop on OOS, daily + 4h); saved-config stop setting follows the verdict.
- [x] Full suite green (`pytest`, `ruff`, `mypy`, `repo_checks`); desktop exe rebuilt.

## Verification (fill in before closing)

Commands run and their results (2026-12-12, Windows venv):

- `python -m pytest engine -q` — **470 passed** (458 + 12 new). Pins:
  ATR hand-fixtures (constant range, gap TR, Wilder step); ATR stop
  fires only enabled+long+entry-known+below-level; percent sizing in
  backtester (round-2 notional = 50% of current cash) and paper
  ($400 cash → $200 entry; growth bounded by per-order cap); ATR config
  validation/hash. Three Sprint-17 expectations updated for percent
  sizing (cash-$503 fill now sizes at 50% of equity; gap-abort fixture
  uses a spike open; B-1 regression notionals rescaled).
- `python -m ruff check engine` — clean. `python -m mypy engine/src` —
  clean (77 files). `python scripts/repo_checks.py` — OK.
- **Walk-forward ATR experiment** (repo engine, Bitstamp data, ceiling
  99, ATR14; IS 2019-2022 selects k, OOS 2023-2026 judges):
  - Daily: no-stop IS +295.9%/DD35.3% → OOS +38.9%/DD29.3%;
    **k=2 IS +319.5%/DD31.5% → OOS +55.6%/DD25.0%** (selected, better on
    both periods); k=3 also ≥ no-stop both periods; k=4 ≈ no-stop.
  - 4h: all k ≈ neutral (OOS −24.5%…−25.9% vs −25.9% none).
  - Verdict: **enable k=2.0 on the saved daily config** (v6). Sample is
    tiny (11 OOS daily trades) — evidence is directional, not proof.
    Consequence at enable time: the carried 1h-era long (entry 60832)
    sits below its stop level ($53,647 at ATR14 3593, last close
    $47,567) and will ATR-exit on the next daily decision.
- Desktop rebuilt/repackaged post-commit (PyInstaller engine + npm run dist); launch smoke: app starts, bundled engine /health 200, clean shutdown. Smoke also recorded the first atr_stop_exit decision on the carried position (intent risk_approved; fills on a later daily cycle).

## Deviations & follow-ups

- Percent sizing is bounded above by the existing per-order risk cap ($500 default): in drawdowns bets shrink proportionally (the correctness-relevant direction); growth beyond the cap stays capped until limits are made operator-configurable.
- Re-baseline note (pre-sprint evidence): fixed-engine results at default costs, $500-of-$1000 sizing — 1d ceiling99 +290%/DD23%/22tr, 4h ceiling99 +15%/DD44%/159tr, 1h −100%. Daily sample remains tiny (22 trades); treat magnitudes cautiously.
