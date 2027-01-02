"""Record the exchange of each balance snapshot.

Adds consolidated_balances.exchange_id, so that the portfolio benchmark reads
the snapshots of one exchange only. It uses the exchange_id_enum type that
bot.exchange_id already has.

Nothing records which exchange wrote an older snapshot: Binance and KuCoin both
stored them without a label. Those rows stay NULL (unclassified), so they are
kept but are in no exchange's benchmark. Label them by hand only when their
source is known, for example:

    UPDATE consolidated_balances SET exchange_id = 'KUCOIN'
    WHERE exchange_id IS NULL AND id >= <first KuCoin snapshot, ms>;

The upgrade can replay against a schema that already has the column, with or
without its Alembic revision marker: it adds the column only when missing.

Revision ID: e7a1c4b9d2f6
Revises: d5f1a7b3c9e2
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "e7a1c4b9d2f6"
down_revision: Union[str, Sequence[str], None] = "d5f1a7b3c9e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "consolidated_balances"
COLUMN = "exchange_id"
EXCHANGE_TYPE = sa.Enum(
    "KUCOIN",
    "BINANCE",
    "OKX",
    "HYPERLIQUID",
    name="exchange_id_enum",
    # The type exists already: symbol_exchange created it.
    create_type=False,
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(TABLE):
        return
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    if COLUMN not in columns:
        op.add_column(TABLE, sa.Column(COLUMN, EXCHANGE_TYPE, nullable=True))


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    if COLUMN in {column["name"] for column in inspector.get_columns(TABLE)}:
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_column(COLUMN)
