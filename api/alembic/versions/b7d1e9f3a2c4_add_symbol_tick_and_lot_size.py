"""Add exchange tick and lot size to symbol_exchange.

Stores KuCoin's raw increments so prices and quantities can be snapped to the
exchange grid exactly, including ticks that are not a power of ten. The columns
are nullable: existing rows are filled by the next symbol re-ingestion.

Revision ID: b7d1e9f3a2c4
Revises: d3e4f5a6b7c8
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b7d1e9f3a2c4"
down_revision: Union[str, Sequence[str], None] = "d3e4f5a6b7c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "symbol_exchange"
COLUMNS = ("tick_size", "lot_size")


def _columns(bind: sa.engine.Connection) -> set[str]:
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE):
        return set()
    return {column["name"] for column in inspector.get_columns(TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(TABLE):
        return
    existing = _columns(bind)
    for name in COLUMNS:
        if name not in existing:
            op.add_column(TABLE, sa.Column(name, sa.Float(), nullable=True))


def downgrade() -> None:
    existing = _columns(op.get_bind())
    for name in COLUMNS:
        if name in existing:
            op.drop_column(TABLE, name)
