"""Add the taker fee rate to symbol_exchange.

Existing rows stay NULL until the next symbol ingestion.

Revision ID: a4c8e2f6b1d9
Revises: f1a9c4d7b2e8
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a4c8e2f6b1d9"
down_revision: Union[str, Sequence[str], None] = "f1a9c4d7b2e8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "symbol_exchange"
COLUMN = "taker_fee_rate"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    if COLUMN not in {column["name"] for column in inspector.get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column(COLUMN, sa.Float(), nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    if COLUMN in {column["name"] for column in inspector.get_columns(TABLE)}:
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)
