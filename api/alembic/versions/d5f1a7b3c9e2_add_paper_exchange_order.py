"""Add paper_exchange_order, the simulated exchange's order book.

Revision ID: d5f1a7b3c9e2
Revises: c2ee8ad05a34
Create Date: 2026-12-29

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d5f1a7b3c9e2"
down_revision: str | Sequence[str] | None = "c2ee8ad05a34"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "paper_exchange_order"
INDEXES = {
    "ix_paper_exchange_order_order_id": (["order_id"], True),
    "ix_paper_exchange_order_client_oid": (["client_oid"], False),
    "ix_paper_exchange_order_symbol": (["symbol"], False),
    "ix_paper_exchange_order_status": (["status"], False),
}


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("order_id", sa.String(), nullable=False),
            sa.Column("client_oid", sa.String(), nullable=True),
            sa.Column("symbol", sa.String(), nullable=False),
            sa.Column("side", sa.String(), nullable=False),
            sa.Column("order_type", sa.String(), nullable=False),
            sa.Column("time_in_force", sa.String(), nullable=False),
            sa.Column("size", sa.Float(), nullable=False),
            sa.Column("price", sa.Float(), nullable=False),
            sa.Column("trigger_price", sa.Float(), nullable=False),
            sa.Column("trigger_direction", sa.String(), nullable=True),
            sa.Column("triggered", sa.Boolean(), nullable=False),
            sa.Column("reduce_only", sa.Boolean(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("filled_size", sa.Float(), nullable=False),
            sa.Column("avg_price", sa.Float(), nullable=False),
            sa.Column("fee", sa.Float(), nullable=False),
            sa.Column("created_at", sa.BigInteger(), nullable=False),
            sa.Column("updated_at", sa.BigInteger(), nullable=False),
            sa.Column("checked_at", sa.BigInteger(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )

    existing = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(TABLE)}
    for name, (columns, unique) in INDEXES.items():
        if name not in existing:
            op.create_index(name, TABLE, columns, unique=unique)


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        op.drop_table(TABLE)
