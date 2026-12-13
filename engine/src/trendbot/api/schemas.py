"""Request schemas for the local API."""

from __future__ import annotations

from pydantic import BaseModel, Field


class CredentialRequest(BaseModel):
    """A Coinbase credential as submitted by the connection wizard."""

    key_name: str = Field(
        min_length=1,
        max_length=256,
        description="The CDP key name, e.g. organizations/{org_id}/apiKeys/{key_id}",
    )
    private_key_pem: str = Field(
        min_length=1,
        max_length=20000,
        description="ECDSA (ES256) private key PEM. Never stored outside the OS secret store.",
    )


class StrategyConfigRequest(BaseModel):
    """Strategy parameters (baseline defaults; not recommendations).

    ``strategy_name`` selects baseline (ema_rsi_baseline, default) or the
    Donchian breakout (donchian_breakout, Sprint 27); irrelevant fields
    for the chosen strategy are ignored.
    """

    product_id: str = Field(description="Product the strategy instance evaluates, e.g. BTC-USD")
    timeframe: str = Field(description="Decision timeframe, e.g. 1h")
    strategy_name: str = Field(default="ema_rsi_baseline")
    entry_lookback: int = Field(default=20, ge=5, le=200)
    exit_lookback: int = Field(default=10, ge=2, le=100)
    fast_ema_period: int = Field(default=20, ge=2, le=400)
    slow_ema_period: int = Field(default=50, ge=2, le=400)
    rsi_period: int = Field(default=14, ge=2, le=200)
    rsi_entry_ceiling: float = Field(default=70.0, gt=0, lt=100)
    rsi_exit_floor: float | None = Field(default=None, gt=0, lt=100)
    entry_window_candles: int = Field(default=4, ge=1, le=20)
    atr_period: int = Field(default=14, ge=2, le=200)
    stop_atr_multiple: float | None = Field(default=None, gt=0, le=20)


class StrategyEvaluateRequest(BaseModel):
    """Evaluate the active config against stored candles (overrides optional)."""

    product_id: str | None = None
    timeframe: str | None = None


class BacktestRunRequest(BaseModel):
    """A labeled historical simulation request (never a live order path)."""

    product_id: str = Field(description="Product to simulate, e.g. BTC-USD")
    timeframe: str = Field(description="Candle timeframe, e.g. 1h")
    start: str | None = Field(default=None, description="ISO start date (UTC)")
    end: str | None = Field(default=None, description="ISO end date (UTC)")
    fast_ema_period: int = Field(default=20, ge=2, le=400)
    slow_ema_period: int = Field(default=50, ge=2, le=400)
    rsi_period: int = Field(default=14, ge=2, le=200)
    rsi_entry_ceiling: float = Field(default=70.0, gt=0, lt=100)
    rsi_exit_floor: float | None = Field(default=None, gt=0, lt=100)
    entry_window_candles: int = Field(default=4, ge=1, le=20)
    atr_period: int = Field(default=14, ge=2, le=200)
    stop_atr_multiple: float | None = Field(default=None, gt=0, le=20)
    initial_quote: float = Field(default=1000.0, gt=0)
    position_size_quote: float = Field(default=500.0, gt=0)
    fee_bps: float = Field(default=100.0, ge=0, description="Placeholder per-side fee")
    slippage_bps: float = Field(default=10.0, ge=0, description="Placeholder per-side slippage")
    fill_model: str = Field(default="market", description="market | limit_touch (Sprint 20)")
    maker_fee_bps: float = Field(default=50.0, ge=0, description="Placeholder maker per-side fee")
    limit_expiry_candles: int = Field(default=3, ge=1, le=60)
    in_sample_fraction: float = Field(default=0.7, gt=0, lt=1)


class PaperResetRequest(BaseModel):
    """Resetting a paper account wipes simulated history — confirm required.

    ``account_kind`` selects the account ("paper" EMA default, or
    "donchian" Sprint 27); the other account is untouched.
    """

    account_kind: str = Field(default="paper")

    confirm: bool = Field(default=False, description="Must be true to actually reset.")


class BacktestCompareRequest(BaseModel):
    """Strategy comparison request (small grids, out-of-sample ranking)."""

    product_id: str = Field(description="Product to compare on, e.g. BTC-USD")
    timeframe: str = Field(description="Candle timeframe, e.g. 1h")
    start: str | None = Field(default=None, description="ISO start date (UTC)")
    end: str | None = Field(default=None, description="ISO end date (UTC)")


class EmailSettingsRequest(BaseModel):
    """Email notification settings. The password is write-only: it is stored
    in the OS credential store and never returned by any endpoint."""

    enabled: bool = Field(default=False)
    smtp_host: str = Field(default="", max_length=253)
    smtp_port: int = Field(default=465, ge=1, le=65535)
    security: str = Field(default="ssl", description="Either 'ssl' (port 465) or 'starttls' (587).")
    username: str = Field(default="", max_length=320)
    recipient: str = Field(default="", max_length=320)
    password: str | None = Field(
        default=None,
        max_length=512,
        description="App-password. Omit/empty to keep the stored one.",
    )
