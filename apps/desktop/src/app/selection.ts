/** Shared market selection for the header picker (Sprint 24).

 * Products the engine can paper-trade per-config, and the timeframes
 * derivable live from the 5-minute feed (1m is backtest/import-only and
 * deliberately absent — saving it as an active config is rejected).
 */
export const PRODUCTS = ["BTC-USD", "ETH-USD"] as const;
export type ProductId = (typeof PRODUCTS)[number];

export const TIMEFRAMES = ["5m", "15m", "1h", "4h", "1d"] as const;
export type Timeframe = (typeof TIMEFRAMES)[number];

export const TIMEFRAME_LABELS: Record<Timeframe, string> = {
  "5m": "5 minutes",
  "15m": "15 minutes",
  "1h": "1 hour",
  "4h": "4 hours",
  "1d": "1 day",
};
