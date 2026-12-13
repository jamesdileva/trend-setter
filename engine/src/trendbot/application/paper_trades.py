"""Paper trade history: FIFO round trips reconstructed from fills (Sprint 28).

Fills are attributed to a paper account via their fulfillment chain
(fill.exchange_order_id -> exchange_orders.client_order_id ->
order_intents.account_kind; pre-Sprint-28 intents default to 'paper',
the EMA account). Buys open lots; sells close the oldest lots first
(splitting partial closes). Fees are allocated pro-rata so partial
closes carry their share of entry/exit commission. Orphan sells (no
open lot) are ignored — they cannot form a round trip.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal

from trendbot.database.repositories import (
    ExchangeOrderRepository,
    FillRepository,
    OrderIntentRepository,
)
from trendbot.database.session import Database

PAPER_ACCOUNT_KINDS = ("paper", "donchian")


@dataclass
class _Lot:
    entry_time: object  # datetime from FillRecord.trade_time
    entry_price: Decimal
    remaining: Decimal
    fee_per_unit: Decimal


def _attribute_kind(
    database: Database, exchange_order_id: str, cache: dict[str, str]
) -> str:
    cached = cache.get(exchange_order_id)
    if cached is not None:
        return cached
    kind = "paper"
    exchange_order = ExchangeOrderRepository(database).by_exchange_id(exchange_order_id)
    if exchange_order is not None:
        intent = OrderIntentRepository(database).get(exchange_order.client_order_id)
        if intent is not None and intent.account_kind in PAPER_ACCOUNT_KINDS:
            kind = intent.account_kind
    cache[exchange_order_id] = kind
    return kind


def build_trade_history(
    database: Database,
    account_kind: str = "paper",
    product_id: str | None = None,
    limit: int = 100,
) -> dict[str, object]:
    """Closed round trips (newest first) and open lots for one account."""
    if account_kind not in PAPER_ACCOUNT_KINDS:
        raise ValueError(
            f"Unknown paper account {account_kind!r}. "
            f"Choose one of: {', '.join(PAPER_ACCOUNT_KINDS)}."
        )
    fills = FillRepository(database).list_ordered(product_id)
    attribution_cache: dict[str, str] = {}
    lots: dict[tuple[str, str], deque[_Lot]] = {}
    closed: list[dict[str, object]] = []

    for fill in fills:
        kind = _attribute_kind(database, fill.exchange_order_id, attribution_cache)
        key = (fill.product_id, kind)
        queue = lots.setdefault(key, deque())
        if fill.side == "buy":
            fee_per_unit = fill.commission / fill.size if fill.size else Decimal(0)
            queue.append(
                _Lot(
                    entry_time=fill.trade_time,
                    entry_price=fill.price,
                    remaining=fill.size,
                    fee_per_unit=fee_per_unit,
                )
            )
            continue
        # Sell: consume oldest lots first.
        sell_remaining = fill.size
        exit_fee_per_unit = fill.commission / fill.size if fill.size else Decimal(0)
        while sell_remaining > 0 and queue:
            lot = queue[0]
            matched = min(lot.remaining, sell_remaining)
            entry_fee = lot.fee_per_unit * matched
            exit_fee = exit_fee_per_unit * matched
            pnl = matched * (fill.price - lot.entry_price) - entry_fee - exit_fee
            notional = matched * lot.entry_price
            if kind == account_kind:
                closed.append(
                    {
                        "product_id": fill.product_id,
                        "entry_time": lot.entry_time.isoformat(),  # type: ignore[attr-defined]
                        "entry_price": str(lot.entry_price),
                        "exit_time": fill.trade_time.isoformat(),
                        "exit_price": str(fill.price),
                        "size": str(matched),
                        "entry_fee": str(entry_fee),
                        "exit_fee": str(exit_fee),
                        "realized_pnl": str(pnl),
                        "return_pct": str(pnl / notional * 100) if notional else "0",
                    }
                )
            lot.remaining -= matched
            sell_remaining -= matched
            if lot.remaining <= 0:
                queue.popleft()

    open_lots = [
        {
            "product_id": product,
            "entry_time": lot.entry_time.isoformat(),  # type: ignore[attr-defined]
            "entry_price": str(lot.entry_price),
            "size": str(lot.remaining),
        }
        for (product, kind), queue in sorted(lots.items())
        if kind == account_kind
        for lot in queue
        if lot.remaining > 0
    ]
    closed_newest_first = list(reversed(closed))[:limit]
    realized_total = sum(
        (Decimal(str(trip["realized_pnl"])) for trip in closed), start=Decimal(0)
    )
    return {
        "account_kind": account_kind,
        "product_id": product_id,
        "trade_count": len(closed),
        "realized_pnl_total": str(realized_total),
        "trades": closed_newest_first,
        "open_lots": open_lots,
    }
