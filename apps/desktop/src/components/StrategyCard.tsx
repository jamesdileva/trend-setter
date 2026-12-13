import { useCallback, useEffect, useRef, useState } from "react";
import type {
  PaperLoopStatus,
  StrategyConfigView,
  StrategyDecisionView,
} from "../types/electron";
import { getDesktopApi } from "../services/desktopApi";

const SIGNAL_LABELS: Record<string, string> = {
  buy: "BUY signal",
  sell: "SELL signal",
  hold: "HOLD — no action",
};

const SIGNAL_CLASSES: Record<string, string> = {
  buy: "state-running",
  sell: "state-crashed",
  hold: "state-stopped",
};

interface Draft {
  fast: string;
  slow: string;
  rsi: string;
  ceiling: string;
}

const DEFAULT_DRAFT: Draft = { fast: "20", slow: "50", rsi: "14", ceiling: "70" };

export function StrategyCard({
  productId,
  timeframe,
}: {
  productId: string;
  timeframe: string;
}) {
  const api = getDesktopApi();
  const [config, setConfig] = useState<StrategyConfigView | null>(null);
  const [loop, setLoop] = useState<PaperLoopStatus | null>(null);
  const [draft, setDraft] = useState<Draft>(DEFAULT_DRAFT);
  const [donchianDraft, setDonchianDraft] = useState({ entry: "20", exit: "10" });
  const [strategyName, setStrategyName] = useState<string>("ema_rsi_baseline");
  const isDonchian = strategyName === "donchian_breakout";
  // Strategy+product the draft was initialized from; switching re-seeds it.
  const draftLoadedFor = useRef<string | null>(null);
  const draftKey = `${strategyName}:${productId}`;
  const [decision, setDecision] = useState<StrategyDecisionView | null>(null);
  const [notice, setNotice] = useState<{ kind: "ok" | "error"; text: string } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!api) {
      return;
    }
    let cancelled = false;
    // The active config rarely changes, but recent_signals (the automated
    // decision history) grows every candle — poll so the history stays live.
    if (draftLoadedFor.current !== draftKey) {
      draftLoadedFor.current = null;
      setDecision(null);
    }
    const refresh = (): void => {
      void api
        .getStrategyCurrent(productId, strategyName)
        .then((response) => {
          if (cancelled || !response || typeof response.body !== "object" || response.body === null) {
            return;
          }
          const view = response.body as StrategyConfigView;
          setConfig(view);
          if (view.config && draftLoadedFor.current !== draftKey) {
            // Initialize the editable fields once per strategy+product;
            // the poll must not clobber values the user is typing.
            draftLoadedFor.current = draftKey;
            if (isDonchian) {
              setDonchianDraft({
                entry: String(view.config.entry_lookback ?? 20),
                exit: String(view.config.exit_lookback ?? 10),
              });
            } else {
              setDraft({
                fast: String(view.config.fast_ema_period ?? 20),
                slow: String(view.config.slow_ema_period ?? 50),
                rsi: String(view.config.rsi_period ?? 14),
                ceiling: String(view.config.rsi_entry_ceiling ?? 70),
              });
            }
          }
        })
        .catch(() => undefined);
    };
    refresh();
    const timer = setInterval(refresh, 60_000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [api, productId, strategyName, draftKey, isDonchian]);

  // The automated loop's liveness: last decision, last evaluated candle.
  useEffect(() => {
    if (!api) {
      return;
    }
    const refresh = (): void => {
      void api
        .getPaperStatus()
        .then((response) => {
          if (response && typeof response.body === "object" && response.body !== null) {
            setLoop(response.body as PaperLoopStatus);
          }
        })
        .catch(() => undefined);
    };
    refresh();
    const timer = setInterval(refresh, 10000);
    return () => clearInterval(timer);
  }, [api]);

  const handleSave = useCallback(async () => {
    if (!api) {
      return;
    }
    setBusy(true);
    setNotice(null);
    try {
      const response = await api.saveStrategyConfig(
        isDonchian
          ? {
              strategy_name: strategyName,
              product_id: productId,
              timeframe,
              entry_lookback: Number(donchianDraft.entry),
              exit_lookback: Number(donchianDraft.exit),
            }
          : {
              strategy_name: strategyName,
              product_id: productId,
              timeframe,
              fast_ema_period: Number(draft.fast),
              slow_ema_period: Number(draft.slow),
              rsi_period: Number(draft.rsi),
              rsi_entry_ceiling: Number(draft.ceiling),
            },
      );
      const body = (response?.body ?? {}) as { status?: string; message?: string; version?: number };
      if (response?.status === 200) {
        setNotice({ kind: "ok", text: `Saved. The new settings apply from the next completed candle (version ${body.version ?? 1}).` });
        const refreshed = await api.getStrategyCurrent(productId, strategyName);
        if (refreshed && typeof refreshed.body === "object" && refreshed.body !== null) {
          setConfig(refreshed.body as StrategyConfigView);
        }
      } else {
        setNotice({ kind: "error", text: body.message ?? "The settings were rejected. Check the values." });
      }
    } catch {
      setNotice({ kind: "error", text: "The engine is not reachable yet. Wait for it to start and try again." });
    } finally {
      setBusy(false);
    }
  }, [api, draft, donchianDraft, isDonchian, productId, strategyName, timeframe]);

  const handleEvaluate = useCallback(async () => {
    if (!api) {
      return;
    }
    setBusy(true);
    setNotice(null);
    try {
      const response = await api.evaluateStrategy({ product_id: productId, timeframe });
      const body = (response?.body ?? {}) as StrategyDecisionView;
      setDecision(body);
    } catch {
      setNotice({ kind: "error", text: "The engine is not reachable yet. Wait for it to start and try again." });
    } finally {
      setBusy(false);
    }
  }, [api, productId, timeframe]);

  const configured = config?.configured === true;

  return (
    <section className="card" aria-live="polite">
      <h2>Strategy (paper evaluation only — no orders)</h2>
      <p className="meta">
        The strategy watches for a moment when the short-term price trend crosses the long-term
        trend, and checks that the market isn't overheated before suggesting a buy.
      </p>
      <details className="strategy-help">
        <summary>What do these terms mean?</summary>
        <p>
          <b>Fast EMA</b> tracks the recent price trend over a small number of candles (default
          20). Think of it as a "quick reaction" line.
        </p>
        <p>
          <b>Slow EMA</b> tracks the longer-term trend over more candles (default 50). It reacts
          more slowly but is steadier.
        </p>
        <p>
          When the fast line <b>crosses above</b> the slow line, that suggests upward momentum —
          a possible buy. When it crosses below, that suggests downward momentum — a possible sell.
        </p>
        <p>
          <b>RSI</b> (Relative Strength Index) is a 0–100 score of whether the market is
          overheated. The entry ceiling (default 70) means "don't buy unless RSI is below this
          number" — a check that the market isn't in a buying frenzy.
        </p>
        <p>
          These are starting values, not recommendations. You can adjust them and see how the
          strategy responds.
        </p>
      </details>

      <div className="current-run">
        <h3>What's running right now</h3>
        {config?.configured && config.config ? (
          <>
            <p className="meta">
              Watching <b>{config.config.product_id}</b> on{" "}
              <b>{config.config.timeframe === "1h" ? "hourly" : config.config.timeframe}</b>{" "}
              candles — the engine checks the strategy automatically every time a candle
              completes.
            </p>
            {isDonchian ? (
              <p className="meta">
                Donchian breakout: buys above the highest high of the last{" "}
                {config.config.entry_lookback} candles; exits below the lowest low of
                the last {config.config.exit_lookback}.
              </p>
            ) : (
              <p className="meta">
                Fast EMA {config.config.fast_ema_period} · slow EMA {config.config.slow_ema_period} ·
                RSI {config.config.rsi_period}, buys only when RSI is below{" "}
                {config.config.rsi_entry_ceiling}.
              </p>
            )}
            <p className="meta">
              Automated checking:{" "}
              <b className={loop?.running ? "state-running" : "state-stopped"}>
                {loop?.running ? "active" : "waiting for candles"}
              </b>
              {loop?.last_processed_candle &&
                ` · last checked candle ${loop.last_processed_candle.replace("T", " ").slice(0, 16)} UTC`}
            </p>
            {loop?.last_decision && (
              <p className="meta">
                Last automated decision:{" "}
                <b>{SIGNAL_LABELS[loop.last_decision] ?? loop.last_decision}</b>
                {loop.last_decision_reason && ` (${loop.last_decision_reason.replace(/_/g, " ")})`}
                {loop.details?.last_error ? ` — problem: ${String(loop.details.last_error)}` : ""}
              </p>
            )}
            {config.recent_signals && config.recent_signals.length > 0 && (
              <details className="strategy-help">
                <summary>Recent automated decisions ({config.recent_signals.length})</summary>
                {config.recent_signals.slice(0, 8).map((signal) => (
                  <p className="meta" key={`${signal.candle_time}-${signal.decision}`}>
                    <b>{signal.decision.toUpperCase()}</b> on candle{" "}
                    {signal.candle_time.replace("T", " ").slice(0, 16)} UTC — {signal.explanation}
                  </p>
                ))}
              </details>
            )}
            {(config.recent_signals?.length ?? 0) === 0 && (
              <p className="meta">
                No automated decisions recorded yet — the engine records one every time a
                candle closes.
              </p>
            )}
          </>
        ) : (
          <p className="meta">
            No strategy is saved for {productId} yet — save settings below to create one
            (it starts evaluating on the next completed {timeframe} candle).
          </p>
        )}
      </div>

      <div className="market-picker">
        <label>
          Strategy
          <select
            value={strategyName}
            onChange={(event) => setStrategyName(event.target.value)}
          >
            <option value="ema_rsi_baseline">EMA crossover + RSI (EMA account)</option>
            <option value="donchian_breakout">Donchian breakout (separate account)</option>
          </select>
        </label>
      </div>
      {isDonchian ? (
        <div className="strategy-fields">
          <label>
            Entry lookback (candles)
            <input
              type="number"
              value={donchianDraft.entry}
              onChange={(event) =>
                setDonchianDraft({ ...donchianDraft, entry: event.target.value })
              }
              min={5}
            />
          </label>
          <label>
            Exit lookback (candles)
            <input
              type="number"
              value={donchianDraft.exit}
              onChange={(event) =>
                setDonchianDraft({ ...donchianDraft, exit: event.target.value })
              }
              min={2}
            />
          </label>
        </div>
      ) : (
      <div className="strategy-fields">
        <label>
          Fast EMA period
          <input
            type="number"
            value={draft.fast}
            onChange={(event) => setDraft({ ...draft, fast: event.target.value })}
            min={2}
          />
        </label>
        <label>
          Slow EMA period
          <input
            type="number"
            value={draft.slow}
            onChange={(event) => setDraft({ ...draft, slow: event.target.value })}
            min={3}
          />
        </label>
        <label>
          RSI period
          <input
            type="number"
            value={draft.rsi}
            onChange={(event) => setDraft({ ...draft, rsi: event.target.value })}
            min={2}
          />
        </label>
        <label>
          RSI entry ceiling (0–100)
          <input
            type="number"
            value={draft.ceiling}
            onChange={(event) => setDraft({ ...draft, ceiling: event.target.value })}
          />
        </label>
      </div>
      )}

      <div className="controls">
        <button type="button" onClick={() => void handleSave()} disabled={busy}>
          Save &amp; apply
        </button>
        <button
          type="button"
          onClick={() => void handleEvaluate()}
          disabled={busy || !configured || isDonchian}
          title={isDonchian ? "Manual evaluate uses the EMA baseline; Donchian trades automatically once saved" : undefined}
        >
          Evaluate now
        </button>
      </div>
      {isDonchian && (
        <p className="meta">
          Donchian trades automatically in its own paper account once saved — manual
          evaluate above applies to the EMA baseline.
        </p>
      )}
      {!configured && (
        <p className="meta">Save a configuration first — evaluation needs one.</p>
      )}

      {decision && (
        <div className="decision">
          <p className={`state ${SIGNAL_CLASSES[decision.signal] ?? ""}`}>
            {SIGNAL_LABELS[decision.signal] ?? decision.signal}
          </p>
          <p className="meta">
            {decision.product_id} @ {decision.timeframe}
            {decision.candle_time ? ` · candle ${decision.candle_time.replace("T", " ").slice(0, 16)} UTC` : ""}
          </p>
          <p className="meta">{decision.explanation}</p>
          {decision.indicator_values && Object.keys(decision.indicator_values).length > 0 && (
            <p className="meta">
              Evidence:{" "}
              {Object.entries(decision.indicator_values)
                .map(([name, value]) => `${name}=${value}`)
                .join(", ")}
            </p>
          )}
        </div>
      )}

      {notice && (
        <p className={notice.kind === "ok" ? "meta" : "error"} role={notice.kind === "error" ? "alert" : undefined}>
          {notice.text}
        </p>
      )}
    </section>
  );
}
