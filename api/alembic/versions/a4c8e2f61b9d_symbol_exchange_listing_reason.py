"""Store exchange listing state on each symbol exchange link.

KuCoin's listing sync wrote delisting, suspension and at-risk reasons on the
shared symbol row, so they also blocked trades on Binance and OKX links of the
same pair. The reason now lives on the exchange link. Symbols the sync made
inactive move their reason to the KuCoin link and become active again; operator
blacklists and symbols made inactive on purpose stay as they are.

Revision ID: a4c8e2f61b9d
Revises: d71e4bc3a905
"""

import re
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a4c8e2f61b9d"
down_revision: Union[str, Sequence[str], None] = "d71e4bc3a905"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The exact reasons the KuCoin listing sync generated before this revision.
GENERATED_REASONS = {
    "Delisted from KuCoin futures",
    "KuCoin futures pre-market",
    "Delisted from KuCoin spot",
    "KuCoin spot trading disabled",
    "At risk to be delisted soon",
}
GENERATED_PATTERNS = (
    re.compile(
        r"KuCoin futures delisting scheduled for \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC"
    ),
    re.compile(r"KuCoin futures status [A-Za-z]+"),
)


def is_generated_reason(reason: str) -> bool:
    return reason in GENERATED_REASONS or any(
        pattern.fullmatch(reason) for pattern in GENERATED_PATTERNS
    )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not (inspector.has_table("symbol_exchange") and inspector.has_table("symbol")):
        return
    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    if "listing_reason" not in columns:
        op.add_column(
            "symbol_exchange",
            sa.Column("listing_reason", sa.String(), nullable=False, server_default=""),
        )

    symbols = bind.execute(
        sa.text(
            "SELECT id, active, blacklist_reason FROM symbol WHERE blacklist_reason <> ''"
        )
    ).all()
    for symbol_id, active, reason in symbols:
        if not is_generated_reason(reason):
            continue
        kucoin_link = bind.execute(
            sa.text(
                "SELECT id, listing_reason FROM symbol_exchange "
                "WHERE symbol_id = :symbol_id AND exchange_id = 'KUCOIN'"
            ),
            {"symbol_id": symbol_id},
        ).first()
        if kucoin_link is None:
            # Without a KuCoin link there is nowhere to move the reason.
            continue
        if not active and kucoin_link.listing_reason == "":
            bind.execute(
                sa.text(
                    "UPDATE symbol_exchange SET listing_reason = :reason WHERE id = :id"
                ),
                {"reason": reason, "id": kucoin_link.id},
            )
        bind.execute(
            sa.text(
                "UPDATE symbol SET active = :active, blacklist_reason = '' "
                "WHERE id = :symbol_id"
            ),
            {"active": True, "symbol_id": symbol_id},
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not (inspector.has_table("symbol_exchange") and inspector.has_table("symbol")):
        return
    columns = {column["name"] for column in inspector.get_columns("symbol_exchange")}
    if "listing_reason" not in columns:
        return
    # The previous release reads KuCoin listing state from the symbol row.
    # Binance and OKX listing state has no place there and is dropped.
    restricted = bind.execute(
        sa.text(
            "SELECT symbol_exchange.symbol_id, symbol_exchange.listing_reason "
            "FROM symbol_exchange JOIN symbol ON symbol.id = symbol_exchange.symbol_id "
            "WHERE symbol_exchange.exchange_id = 'KUCOIN' "
            "AND symbol_exchange.listing_reason <> '' AND symbol.active = :active"
        ),
        {"active": True},
    ).all()
    for symbol_id, reason in restricted:
        bind.execute(
            sa.text(
                "UPDATE symbol SET active = :active, blacklist_reason = :reason "
                "WHERE id = :symbol_id"
            ),
            {"active": False, "reason": reason, "symbol_id": symbol_id},
        )
    op.drop_column("symbol_exchange", "listing_reason")
