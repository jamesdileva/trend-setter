"""Trade-history FIFO pairing tests (Sprint 28)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trendbot.application.paper_trades import build_trade_history
from trendbot.database import Database, upgrade_to_head
from trendbot.database.repositories import (
    ExchangeOrderRepository,
    FillRepository,
    OrderIntentRepository,
)
from trendbot.exchange.types import Fill, OrderSide

START = datetime(2026, 1, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture()
def db(tmp_path):
    database = Database(tmp_path / "trades.db")
    upgrade_to_head(database)
    return database


def seed_fill(
    db,
    *,
    tag: str,
    kind: str,
    side: str,
    price: str,
    size: str,
    fee: str,
    when: datetime,
    product: str = "BTC-USD",
) -> None:
    OrderIntentRepository(db).create(
        client_order_id=f"intent-{tag}",
        product_id=product,
        side=side,
        account_kind=kind,
    )
    ExchangeOrderRepository(db).record(
        client_order_id=f"intent-{tag}",
        exchange_order_id=f"ex-{tag}",
        product_id=product,
        side=side,
        status="OPEN",
    )
    recorded = FillRepository(db).record_fill(
        Fill(
            exchange_order_id=f"ex-{tag}",
            trade_id=f"t-{tag}",
            product_id=product,
            side=OrderSide(side),
            price=Decimal(price),
            size=Decimal(size),
            commission=Decimal(fee),
            trade_time=when,
        )
    )
    assert recorded


class TestPairing:
    def test_full_round_trip_pnl_and_return(self, db):
        seed_fill(
            db, tag="b1", kind="paper", side="buy", price="100", size="2", fee="1", when=START
        )
        seed_fill(
            db,
            tag="s1",
            kind="paper",
            side="sell",
            price="110",
            size="2",
            fee="1.1",
            when=START + HOUR,
        )
        history = build_trade_history(db, "paper")
        assert history["trade_count"] == 1
        trip = history["trades"][0]
        assert trip["entry_price"] == "100"
        assert trip["exit_price"] == "110"
        # pnl = 2*(110-100) - 1 - 1.1 = 17.9 ; return 17.9/200 = 8.95%
        assert Decimal(trip["realized_pnl"]) == Decimal("17.9")
        assert Decimal(trip["return_pct"]) == pytest.approx(Decimal("8.95"))
        assert Decimal(history["realized_pnl_total"]) == Decimal("17.9")
        assert history["open_lots"] == []

    def test_partial_closes_fifo_with_fee_allocation(self, db):
        seed_fill(
            db, tag="b1", kind="paper", side="buy", price="100", size="2", fee="2", when=START
        )
        seed_fill(
            db,
            tag="b2",
            kind="paper",
            side="buy",
            price="120",
            size="1",
            fee="1",
            when=START + HOUR,
        )
        seed_fill(
            db,
            tag="s1",
            kind="paper",
            side="sell",
            price="150",
            size="2.5",
            fee="2.5",
            when=START + 2 * HOUR,
        )
        history = build_trade_history(db, "paper")
        assert history["trade_count"] == 2
        # Newest first: partial lot2 close (0.5 @120→150), then lot1 (2 @100→150).
        newest, oldest = history["trades"]
        assert Decimal(newest["size"]) == Decimal("0.5")
        assert Decimal(newest["realized_pnl"]) == Decimal("14")  # 15 - 0.5 fee - 0.5 fee
        assert Decimal(oldest["size"]) == Decimal("2")
        assert Decimal(oldest["realized_pnl"]) == Decimal("96")  # 100 - 2 - 2
        assert len(history["open_lots"]) == 1
        assert Decimal(history["open_lots"][0]["size"]) == Decimal("0.5")
        assert history["open_lots"][0]["entry_price"] == "120"

    def test_account_attribution_isolates_history(self, db):
        seed_fill(
            db, tag="d1", kind="donchian", side="buy", price="50", size="1", fee="0.5", when=START
        )
        seed_fill(
            db, tag="p1", kind="paper", side="buy", price="100", size="1", fee="1", when=START
        )
        seed_fill(
            db,
            tag="p2",
            kind="paper",
            side="sell",
            price="90",
            size="1",
            fee="0.9",
            when=START + HOUR,
        )
        paper = build_trade_history(db, "paper")
        donchian = build_trade_history(db, "donchian")
        assert paper["trade_count"] == 1
        assert Decimal(paper["realized_pnl_total"]) == Decimal("-11.9")
        assert paper["open_lots"] == []
        assert donchian["trade_count"] == 0
        assert len(donchian["open_lots"]) == 1

    def test_unknown_account_rejected(self, db):
        with pytest.raises(ValueError, match="Unknown paper account"):
            build_trade_history(db, "margin")
