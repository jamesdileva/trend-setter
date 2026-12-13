"""Simulation assumptions (architecture.md §11).

Fee and slippage defaults are deliberately conservative **placeholders**:
real Coinbase fee tiers are account-dependent and may change (architecture
§10 forbids hardcoding example rates as facts). Every run records its
assumptions so results are never mistaken for exchange-accurate fills.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import ROUND_FLOOR, Decimal

# Deliberately conservative placeholder assumptions (not exchange facts).
DEFAULT_FEE_BPS = 100  # 1% per side (taker-style placeholder)
DEFAULT_SLIPPAGE_BPS = 10  # 0.1% per side, against the position direction
DEFAULT_BASE_INCREMENT = Decimal("0.00000001")
DEFAULT_MAKER_FEE_BPS = 50  # 0.5% per side placeholder (Sprint 20)
DEFAULT_LIMIT_EXPIRY_CANDLES = 3

FILL_MODEL_MARKET = "market"
FILL_MODEL_LIMIT_TOUCH = "limit_touch"
FILL_MODELS = (FILL_MODEL_MARKET, FILL_MODEL_LIMIT_TOUCH)


@dataclass(frozen=True)
class FeeAssumptions:
    """Per-side fee/slippage assumptions and the size rounding increment.

    ``fill_model="limit_touch"`` (Sprint 20 experiment): entries rest as
    limit orders at the decision candle's close and fill at that price
    only when a later candle trades *through* the limit (conservative
    candle-level proxy — exact touches do not fill), paying
    ``maker_fee_bps``; unfilled orders expire after
    ``limit_expiry_candles``. Exits always fill as market orders at
    ``fee_bps``. Default `"market"` preserves historical behavior.
    """

    fee_bps: float = DEFAULT_FEE_BPS
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS
    base_increment: Decimal = DEFAULT_BASE_INCREMENT
    fill_model: str = FILL_MODEL_MARKET
    maker_fee_bps: float = DEFAULT_MAKER_FEE_BPS
    limit_expiry_candles: int = DEFAULT_LIMIT_EXPIRY_CANDLES

    def __post_init__(self) -> None:
        if self.fill_model not in FILL_MODELS:
            raise ValueError(
                f"Unknown fill model {self.fill_model!r}. "
                f"Supported: {', '.join(FILL_MODELS)}."
            )
        if (
            not isinstance(self.limit_expiry_candles, int)
            or isinstance(self.limit_expiry_candles, bool)
            or self.limit_expiry_candles < 1
        ):
            raise ValueError("Limit expiry must be a whole number of candles, at least 1.")

    @property
    def fee_rate(self) -> Decimal:
        return Decimal(str(self.fee_bps)) / Decimal(10000)

    @property
    def maker_fee_rate(self) -> Decimal:
        return Decimal(str(self.maker_fee_bps)) / Decimal(10000)

    @property
    def slippage_rate(self) -> Decimal:
        return Decimal(str(self.slippage_bps)) / Decimal(10000)

    def entry_fill(self, open_price: Decimal) -> Decimal:
        """Buy fills pay the ask side of the assumed slippage."""
        return open_price * (Decimal(1) + self.slippage_rate)

    def exit_fill(self, open_price: Decimal) -> Decimal:
        """Sell fills receive the bid side of the assumed slippage."""
        return open_price * (Decimal(1) - self.slippage_rate)

    def round_base_down(self, size: Decimal) -> Decimal:
        """Round a base size down to the product increment (architecture.md §9)."""
        increment = self.base_increment
        if increment <= 0:
            return size
        steps = (size / increment).to_integral_value(rounding=ROUND_FLOOR)
        return steps * increment

    def as_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["base_increment"] = str(self.base_increment)
        return data
