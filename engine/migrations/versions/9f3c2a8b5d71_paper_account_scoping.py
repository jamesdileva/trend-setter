"""paper account scoping for positions and daily accounting

Revision ID: 9f3c2a8b5d71
Revises: ce38830a9933
Create Date: 2026-12-13

Sprint 27: the Donchian strategy gets its own simulated paper account
side-by-side with the EMA account. Positions and daily drawdown
accounting gain an ``account_kind`` scope ('paper' for the existing EMA
account, 'donchian' for the new one); uniqueness becomes composite
(product_id, account_kind) / (day, account_kind). Existing rows backfill
to 'paper'. SQLite cannot drop the unnamed single-column uniques, so
both tables are recreated-and-copied (same approach as the signals
migration, done with explicit SQL for determinism).
"""
from alembic import op

revision: str | None = '9f3c2a8b5d71'
down_revision: str | None = 'ce38830a9933'
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE positions_new (
            id INTEGER NOT NULL,
            product_id VARCHAR NOT NULL,
            account_kind VARCHAR NOT NULL DEFAULT 'paper',
            side VARCHAR,
            size VARCHAR NOT NULL,
            average_entry_price VARCHAR,
            updated_at DATETIME NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_position_product_account UNIQUE (product_id, account_kind)
        )
        """
    )
    op.execute(
        """
        INSERT INTO positions_new
            (id, product_id, account_kind, side, size, average_entry_price, updated_at)
        SELECT id, product_id, 'paper', side, size, average_entry_price, updated_at
        FROM positions
        """
    )
    op.execute("DROP TABLE positions")
    op.execute("ALTER TABLE positions_new RENAME TO positions")

    op.execute(
        """
        CREATE TABLE daily_accounting_new (
            id INTEGER NOT NULL,
            day VARCHAR NOT NULL,
            account_kind VARCHAR NOT NULL DEFAULT 'paper',
            baseline_equity VARCHAR,
            realized_pnl VARCHAR NOT NULL,
            unrealized_pnl VARCHAR NOT NULL,
            fees_paid VARCHAR NOT NULL,
            external_flows VARCHAR NOT NULL,
            drawdown_percent VARCHAR,
            flagged BOOLEAN NOT NULL,
            updated_at DATETIME NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_daily_day_account UNIQUE (day, account_kind)
        )
        """
    )
    op.execute(
        """
        INSERT INTO daily_accounting_new
            (id, day, account_kind, baseline_equity, realized_pnl, unrealized_pnl,
             fees_paid, external_flows, drawdown_percent, flagged, updated_at)
        SELECT id, day, 'paper', baseline_equity, realized_pnl, unrealized_pnl,
               fees_paid, external_flows, drawdown_percent, flagged, updated_at
        FROM daily_accounting
        """
    )
    op.execute("DROP TABLE daily_accounting")
    op.execute("ALTER TABLE daily_accounting_new RENAME TO daily_accounting")


def downgrade() -> None:
    # Keeps only 'paper' rows; donchian-scoped rows are dropped (downgrade
    # to the single-account schema cannot represent them).
    op.execute(
        """
        CREATE TABLE positions_old (
            id INTEGER NOT NULL,
            product_id VARCHAR NOT NULL,
            side VARCHAR,
            size VARCHAR NOT NULL,
            average_entry_price VARCHAR,
            updated_at DATETIME NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (product_id)
        )
        """
    )
    op.execute(
        """
        INSERT INTO positions_old
            (id, product_id, side, size, average_entry_price, updated_at)
        SELECT id, product_id, side, size, average_entry_price, updated_at
        FROM positions WHERE account_kind = 'paper'
        """
    )
    op.execute("DROP TABLE positions")
    op.execute("ALTER TABLE positions_old RENAME TO positions")

    op.execute(
        """
        CREATE TABLE daily_accounting_old (
            id INTEGER NOT NULL,
            day VARCHAR NOT NULL,
            baseline_equity VARCHAR,
            realized_pnl VARCHAR NOT NULL,
            unrealized_pnl VARCHAR NOT NULL,
            fees_paid VARCHAR NOT NULL,
            external_flows VARCHAR NOT NULL,
            drawdown_percent VARCHAR,
            flagged BOOLEAN NOT NULL,
            updated_at DATETIME NOT NULL,
            PRIMARY KEY (id),
            UNIQUE (day)
        )
        """
    )
    op.execute(
        """
        INSERT INTO daily_accounting_old
            (id, day, baseline_equity, realized_pnl, unrealized_pnl,
             fees_paid, external_flows, drawdown_percent, flagged, updated_at)
        SELECT id, day, baseline_equity, realized_pnl, unrealized_pnl,
               fees_paid, external_flows, drawdown_percent, flagged, updated_at
        FROM daily_accounting WHERE account_kind = 'paper'
        """
    )
    op.execute("DROP TABLE daily_accounting")
    op.execute("ALTER TABLE daily_accounting_old RENAME TO daily_accounting")
