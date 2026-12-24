"""Add Hyperliquid symbol exchange links, price rules and max leverage.

- Adds the HYPERLIQUID label to exchange_id_enum (PostgreSQL).
- Adds symbol_exchange.price_significant_figures and max_leverage. Hyperliquid
  prices allow 5 significant figures on top of a decimal limit, and each
  market has its own maximum leverage.
- Fills symbol_exchange.instrument_id, the exchange's own name for the pair,
  where it is empty: KuCoin futures and Binance use the symbol id, and KuCoin
  spot uses BASE-QUOTE. Only empty values are written, so a replay changes
  nothing. A KuCoin spot row without both assets stays empty.

Revision ID: f3a91c7d2e64
Revises: c7f3a9d2e5b1
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "f3a91c7d2e64"
down_revision: Union[str, Sequence[str], None] = "c7f3a9d2e5b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_COLUMNS = ("price_significant_figures", "max_leverage")
KUCOIN = "CAST(exchange_id AS TEXT) = 'KUCOIN'"
BINANCE = "CAST(exchange_id AS TEXT) = 'BINANCE'"
KUCOIN_FUTURES = "symbol_id LIKE '%USDTM'"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("symbol_exchange"):
        return
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TYPE exchange_id_enum ADD VALUE IF NOT EXISTS 'HYPERLIQUID'")

    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    for name in NEW_COLUMNS:
        if name not in columns:
            op.add_column(
                "symbol_exchange", sa.Column(name, sa.Integer(), nullable=True)
            )
    if "instrument_id" not in columns:
        op.add_column(
            "symbol_exchange", sa.Column("instrument_id", sa.String(), nullable=True)
        )

    bind.execute(
        sa.text(
            "UPDATE symbol_exchange SET instrument_id = symbol_id "
            "WHERE instrument_id IS NULL "
            f"AND ({BINANCE} OR ({KUCOIN} AND {KUCOIN_FUTURES}))"
        )
    )
    if inspector.has_table("symbol"):
        bind.execute(
            sa.text(
                "UPDATE symbol_exchange SET instrument_id = ("
                "SELECT symbol.base_asset || '-' || symbol.quote_asset FROM symbol "
                "WHERE symbol.id = symbol_exchange.symbol_id) "
                f"WHERE instrument_id IS NULL AND {KUCOIN} AND NOT {KUCOIN_FUTURES} "
                "AND EXISTS (SELECT 1 FROM symbol "
                "WHERE symbol.id = symbol_exchange.symbol_id "
                "AND symbol.base_asset <> '' AND symbol.quote_asset <> '')"
            )
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("symbol_exchange"):
        return
    # The previous release cannot decode Hyperliquid links, and symbol loading
    # reads every link of a matched symbol. Remove them so it can start.
    op.execute(
        "DELETE FROM symbol_exchange WHERE CAST(exchange_id AS TEXT) = 'HYPERLIQUID'"
    )
    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    for name in NEW_COLUMNS:
        if name in columns:
            op.drop_column("symbol_exchange", name)
    # instrument_id values stay: the previous release reads it as optional
    # metadata. PostgreSQL cannot drop an enum label; the unused label is
    # harmless.
