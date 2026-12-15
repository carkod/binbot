"""Remove dynamic position sizing columns, including deal sizing settings.

Revision ID: b8c5d2e7f1a3
Revises: 031e8a292d22
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b8c5d2e7f1a3"
down_revision: Union[str, Sequence[str], None] = "031e8a292d22"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = (
    ("bot", "dynamic_position_sizing", sa.Boolean(), sa.false()),
    ("paper_trading", "dynamic_position_sizing", sa.Boolean(), sa.false()),
    ("deal", "position_size_order", sa.JSON(), None),
    ("deal", "position_size_pct", sa.Float(), sa.text("25")),
    ("deal", "position_size_reference_price", sa.Float(), sa.text("0")),
)


def _columns(bind: sa.engine.Connection, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    if not inspector.has_table(table):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    for table, name, _, _ in COLUMNS:
        if name in _columns(bind, table):
            op.drop_column(table, name)


def downgrade() -> None:
    bind = op.get_bind()
    for table, name, column_type, default in COLUMNS:
        columns = _columns(bind, table)
        if columns and name not in columns:
            op.add_column(
                table,
                sa.Column(
                    name, column_type, nullable=default is None, server_default=default
                ),
            )
