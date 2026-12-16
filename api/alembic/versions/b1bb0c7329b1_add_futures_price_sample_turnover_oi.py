"""Add 15m turnover, candle price change and open interest to futures price samples.

Revision ID: b1bb0c7329b1
Revises: b8c5d2e7f1a3
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b1bb0c7329b1"
down_revision: Union[str, Sequence[str], None] = "b8c5d2e7f1a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "futures_price_sample"
COLUMNS = ("turnover_15m", "candle_price_change", "open_interest")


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
            with op.batch_alter_table(TABLE) as batch:
                batch.drop_column(name)
