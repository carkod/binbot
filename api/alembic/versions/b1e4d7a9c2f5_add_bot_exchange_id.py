"""Record the exchange each bot trades on.

Adds bot.exchange_id, using the exchange_id_enum type that symbol_exchange
already has (it includes HYPERLIQUID). Every bot that exists today ran on
KuCoin, so existing rows are backfilled as KUCOIN. New bots take the exchange
from the autotrade settings when they are created.

The upgrade can replay against a schema that already has the column, with or
without its Alembic revision marker: it adds the column only when missing,
and fills only the rows that are still empty.

Revision ID: b1e4d7a9c2f5
Revises: f3a91c7d2e64
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "b1e4d7a9c2f5"
down_revision: Union[str, Sequence[str], None] = "f3a91c7d2e64"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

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
    if not inspector.has_table("bot"):
        return
    columns = {column["name"] for column in inspector.get_columns("bot")}
    if COLUMN not in columns:
        # Nullable until the rows are filled below.
        op.add_column("bot", sa.Column(COLUMN, EXCHANGE_TYPE, nullable=True))

    bot = sa.table("bot", sa.column(COLUMN, EXCHANGE_TYPE))
    bind.execute(bot.update().where(bot.c[COLUMN].is_(None)).values({COLUMN: "KUCOIN"}))
    with op.batch_alter_table("bot") as batch:
        batch.alter_column(
            COLUMN,
            existing_type=EXCHANGE_TYPE,
            nullable=False,
            server_default="KUCOIN",
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("bot"):
        return
    if COLUMN in {column["name"] for column in inspector.get_columns("bot")}:
        with op.batch_alter_table("bot") as batch:
            batch.drop_column(COLUMN)
