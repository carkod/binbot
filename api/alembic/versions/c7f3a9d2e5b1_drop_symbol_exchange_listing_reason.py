"""Move exchange listing state back to the symbol and drop the link column.

`symbol.active` and `blacklist_reason` hold the listing state again, shared by
all exchanges. Each link reason moves to its symbol, unless the symbol is
already inactive with a reason: the first reason wins. KuCoin reasons go
first, because KuCoin is the exchange that binbot trades.

Revision ID: c7f3a9d2e5b1
Revises: a4c8e2f61b9d
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "c7f3a9d2e5b1"
down_revision: Union[str, Sequence[str], None] = "a4c8e2f61b9d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not (inspector.has_table("symbol_exchange") and inspector.has_table("symbol")):
        return
    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    if "listing_reason" not in columns:
        return

    restricted = bind.execute(
        sa.text(
            "SELECT symbol_id, listing_reason FROM symbol_exchange "
            "WHERE listing_reason <> '' "
            "ORDER BY CASE WHEN CAST(exchange_id AS TEXT) = 'KUCOIN' THEN 0 ELSE 1 END, "
            "id"
        )
    ).all()
    for symbol_id, reason in restricted:
        bind.execute(
            sa.text(
                "UPDATE symbol SET active = :inactive, blacklist_reason = :reason "
                "WHERE id = :symbol_id "
                "AND (active = :active OR blacklist_reason = '')"
            ),
            {
                "inactive": False,
                "active": True,
                "reason": reason,
                "symbol_id": symbol_id,
            },
        )
    op.drop_column("symbol_exchange", "listing_reason")


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("symbol_exchange"):
        return
    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    if "listing_reason" not in columns:
        # Reasons stay on the symbol, which the previous release also reads.
        op.add_column(
            "symbol_exchange",
            sa.Column("listing_reason", sa.String(), nullable=False, server_default=""),
        )
