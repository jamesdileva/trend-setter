"""intent account kind for trade-history attribution

Revision ID: b7e2c9a41f03
Revises: 9f3c2a8b5d71
Create Date: 2026-12-13

Sprint 28: paper engines stamp their account kind ('paper' EMA /
'donchian') on every intent they create, so fills can be attributed to
an account for trade-history reconstruction (fill -> exchange order ->
intent). All pre-existing intents are EMA-account, hence the 'paper'
default backfill.
"""
from alembic import op

revision: str | None = 'b7e2c9a41f03'
down_revision: str | None = '9f3c2a8b5d71'
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE order_intents "
        "ADD COLUMN account_kind VARCHAR NOT NULL DEFAULT 'paper'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE order_intents DROP COLUMN account_kind")
