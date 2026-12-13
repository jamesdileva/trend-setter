# Sprint 22 — ETH parameter study (Sprint 21 follow-up)

- **Roadmap sprint:** Post-roadmap follow-up to Sprint 21 (multi-product paper). The saved BTC config's settings are untested on ETH (audit caveat); this sprint asks the data before enabling an ETH config.
- **Status:** Done
- **Date:** 2026-12-13

## Goal

Find the best EMA/RSI + ATR-stop settings for ETH/USD paper trading with the fixed engine, judged walk-forward, and save an ETH config only if the evidence supports one.

## Scope

Experiment only (no engine code changes, no rebuild):

- Data: Bitstamp ETH/USD hourly candles 2019-01-01 → 2026-12-13 via the public OHLC API (69,604 rows; 68 missing hours forward-filled flat and disclosed — 0.1% synthetic). Resampled to 4h/1d.
- Engine: repo `BacktestEngine` current semantics (warmup 250, recent-cross window 4, percent sizing, maker limit-touch entries expiry 3, default costs 1% taker / 0.5% maker).
- Candidate matrix (small, pre-registered):
  - 1d EMA 20/50: ceiling 99 + ATR stop 2.0 (BTC-saved analog), ceiling 99 no stop, ceiling 70 + stop 2.0; market-fill variant of the analog.
  - 1d neighbourhood (ceiling 99, stop 2.0): EMA 10/30, 20/100, 50/200.
  - 4h EMA 20/50: ceiling 99 stop 2.0, ceiling 99 no stop, ceiling 70 no stop.
  - 1h EMA 20/50 ceiling 99 no stop (sanity row).
- Walk-forward: in-sample 2019-2022 selects among candidates; out-of-sample 2023-2026 judges the selection against the BTC-analog config.
- **Adoption rule (pre-registered):** save an ETH-specific config only if the IS-selected candidate beats or matches the BTC-analog on OOS **and** its OOS net is positive. If no candidate qualifies, either mirror the BTC-analog settings (if its own OOS is positive) or leave ETH unconfigured and say so.
- If adopted: import history for the chosen timeframe into the user DB (backup first), save the ETH config via `StrategyEngine` (per-product row from Sprint 21), verify counts + active row.
- `docs/sprints/sprint-22-eth-parameters.md` — this doc (verdict recorded).

Out of scope: ETH Donchian paper (E-3), per-product sizing fractions, engine changes of any kind.

## Acceptance criteria

- [x] ETH matrix executed with the fixed engine; IS/OOS table recorded.
- [x] Verdict follows the pre-registered rule and is stated in Deviations.
- [x] If adopted: ETH config row active in the user DB with the winning parameters and ≥250 candles of the chosen timeframe available; BTC config untouched.
- [x] No engine code changed (docs-only commit if nothing adopted).

## Verification (fill in before closing)

Commands run and their results (2026-12-13):

- ETH matrix (fixed engine, maker entries, Bitstamp ETH 2019-2026):
  - 1d analog (ceil99 stop2): IS +231.2%/DD47.5 (11tr) | OOS +1.5%/DD41.0 (11tr)
  - 1d ceil99 NO stop: IS +393.2%/DD50.9 (11tr) | OOS +36.6%/DD32.9 (11tr)  <- IS-best and OOS-best
  - 1d ceil70 stop2: IS +236.3% | OOS +8.6%; 1d analog MARKET fills: IS +220.9% | OOS -1.8%
  - 1d neighbourhood (stop2): 10/30 IS +219.4% OOS +29.4% (23/21tr); 20/100 IS +308.4% OOS -3.9%; 50/200 IS +354.5% (2tr!) OOS +4.7% (4tr)
  - 4h (all variants): IS +153..+186% but OOS -29..-45% (regime flip, rejected)
  - 1h ceil99 nostop full: -96.7%/DD97.8 (643 trades)
- Verdict (pre-registered rule): IS-selected candidate (1d ceil99 no-stop) beats the BTC-analog on OOS (+36.6% vs +1.5%) and is OOS-positive -> ADOPTED for ETH. Notably the ATR stop helps BTC daily (Sprint 19) but hurts ETH daily - per-product settings earn their keep. ETH sample remains tiny (11+11 trades).
- Applied to user DB (backup engine.db.pre-sprint22.bak): imported 400 ETH ONE_DAY candles; saved ETH config v7 (1d, EMA20/50, RSI14, ceiling99, window4, ATR stop OFF). BTC config v6 verified unchanged and still primary. ETH paper trading now active alongside BTC.
- No engine code changed -> no rebuild needed (Sprint 21 exe is current).

## Deviations & follow-ups

- 68 missing hourly candles forward-filled flat (disclosed synthetic data, 0.1%); BTC audit series had none.
- Bitstamp (not Coinbase) ETH data, same caveat as the BTC audit; ETH daily trade counts will be small (~10-25) — magnitudes are indicative, not proof.
