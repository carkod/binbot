"""Add OKX symbol exchange links and native instrument metadata."""

import sqlalchemy as sa
from alembic import op


revision = "d71e4bc3a905"
down_revision = "b1bb0c7329b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("symbol_exchange"):
        return
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TYPE exchange_id_enum ADD VALUE IF NOT EXISTS 'OKX'")

    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    if "instrument_id" not in columns:
        op.add_column(
            "symbol_exchange", sa.Column("instrument_id", sa.String(), nullable=True)
        )
    if "min_size" not in columns:
        op.add_column(
            "symbol_exchange", sa.Column("min_size", sa.Float(), nullable=True)
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("symbol_exchange"):
        return
    # The previous release cannot decode OKX links, and symbol loading reads
    # every link of a matched symbol. Remove them so it can start. Compare as
    # text: a partly migrated PostgreSQL enum may not have the OKX label.
    op.execute("DELETE FROM symbol_exchange WHERE CAST(exchange_id AS TEXT) = 'OKX'")
    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    if "min_size" in columns:
        op.drop_column("symbol_exchange", "min_size")
    if "instrument_id" in columns:
        op.drop_column("symbol_exchange", "instrument_id")
    # PostgreSQL cannot drop an enum label in place. The unused label is harmless.
