"""Keep one stop price: move armed trails into stop_loss_price.

Revision ID: d8a1f4c6b2e9
Revises: c2f5e8b1d3a6
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d8a1f4c6b2e9"
down_revision: Union[str, Sequence[str], None] = "c2f5e8b1d3a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _deal_columns() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("deal"):
        return set()
    return {column["name"] for column in inspector.get_columns("deal")}


def upgrade() -> None:
    if "trailing_stop_loss_price" not in _deal_columns():
        return
    # Copy each armed trail, unless stop_loss_price is already tighter.
    op.execute(
        sa.text(
            "UPDATE deal SET stop_loss_price = trailing_stop_loss_price "
            "WHERE trailing_stop_loss_price > 0 AND NOT ("
            "stop_loss_price > 0 AND EXISTS ("
            "SELECT 1 FROM bot WHERE bot.deal_id = deal.id AND ("
            "(CAST(bot.position AS TEXT) = 'short' "
            "AND deal.stop_loss_price < deal.trailing_stop_loss_price) OR "
            "(CAST(bot.position AS TEXT) <> 'short' "
            "AND deal.stop_loss_price > deal.trailing_stop_loss_price))))"
        )
    )
    op.drop_column("deal", "trailing_stop_loss_price")


def downgrade() -> None:
    columns = _deal_columns()
    if not columns:
        return
    if "trailing_stop_loss_price" not in columns:
        op.add_column(
            "deal",
            sa.Column(
                "trailing_stop_loss_price",
                sa.Float(),
                nullable=False,
                server_default="0",
            ),
        )
    # A stop past the fill on the profit side was an armed trail. Clear the
    # emergency stop it replaced: the previous code derives a zero price again
    # from the bot's stop_loss.
    op.execute(
        sa.text(
            "UPDATE deal SET trailing_stop_loss_price = stop_loss_price, "
            "stop_loss_price = 0 "
            "WHERE trailing_stop_loss_price = 0 "
            "AND opening_price > 0 AND stop_loss_price > 0 AND EXISTS ("
            "SELECT 1 FROM bot WHERE bot.deal_id = deal.id AND ("
            "(CAST(bot.position AS TEXT) = 'short' "
            "AND deal.stop_loss_price < deal.opening_price) OR "
            "(CAST(bot.position AS TEXT) <> 'short' "
            "AND deal.stop_loss_price > deal.opening_price)))"
        )
    )
