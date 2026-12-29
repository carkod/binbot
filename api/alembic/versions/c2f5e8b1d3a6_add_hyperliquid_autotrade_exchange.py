"""Let the autotrade settings store Hyperliquid as the exchange.

autotrade_settings.exchange_id uses the PostgreSQL enum exchangeid, which has
only KUCOIN and BINANCE. The other exchange columns use exchange_id_enum, which
already has HYPERLIQUID. ADD VALUE IF NOT EXISTS makes a replay change nothing.

The label is committed at once: PostgreSQL does not let a transaction use an
enum label that it added, and one upgrade run puts all revisions in one
transaction. A later revision in the same run stores the label.

Revision ID: c2f5e8b1d3a6
Revises: b1e4d7a9c2f5
"""

from typing import Sequence, Union

from alembic import op


revision: str = "c2f5e8b1d3a6"
down_revision: Union[str, Sequence[str], None] = "b1e4d7a9c2f5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE exchangeid ADD VALUE IF NOT EXISTS 'HYPERLIQUID'")


def downgrade() -> None:
    """PostgreSQL cannot drop an enum label; the unused label is harmless."""
