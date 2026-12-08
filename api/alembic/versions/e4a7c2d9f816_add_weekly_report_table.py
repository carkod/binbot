"""Add weekly_report_table for the weekly KuCoin futures research report.

One row per report date. Nested report sections are stored as JSON. The
migration is idempotent: it creates the table when missing, otherwise adds any
missing columns and the unique report-date index.

Revision ID: e4a7c2d9f816
Revises: b7d1e9f3a2c4
"""

from typing import Any, Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "e4a7c2d9f816"
down_revision: Union[str, Sequence[str], None] = "b7d1e9f3a2c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "weekly_report_table"
REPORT_DATE_INDEX = "ix_weekly_report_table_report_date"


def upgrade() -> None:
    # Keep migration schema independent of future application model changes.
    columns: list[sa.Column[Any]] = [
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("report_date", sa.Date(), nullable=False),
        sa.Column("exchange", sa.String(64), nullable=False, server_default=""),
        sa.Column("contract_type", sa.String(64), nullable=False, server_default=""),
        sa.Column("currency", sa.String(16), nullable=False, server_default=""),
        sa.Column(
            "minimum_24h_turnover_usd",
            sa.Float(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("notes", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("assets", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("week_over_week", sa.JSON(), nullable=True),
        sa.Column(
            "concentration_flags", sa.JSON(), nullable=False, server_default="[]"
        ),
        sa.Column("valuation_context", sa.JSON(), nullable=True),
        sa.Column("data_limitations", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    ]
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(TABLE):
        op.create_table(TABLE, *columns)
    else:
        existing = {column["name"] for column in sa.inspect(bind).get_columns(TABLE)}
        for column in columns:
            if column.name not in existing:
                op.add_column(TABLE, column)

    indexes = {index["name"] for index in sa.inspect(bind).get_indexes(TABLE)}
    if REPORT_DATE_INDEX not in indexes:
        op.create_index(REPORT_DATE_INDEX, TABLE, ["report_date"], unique=True)


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        op.drop_table(TABLE)
