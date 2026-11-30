"""Drop the retired Web3 candidates table and its stored data.

Revision ID: c6e2f8a9d410
Revises: a9d38e21c6f4
Create Date: 2026-11-30 19:30:31.728168

"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = "c6e2f8a9d410"
down_revision = "a9d38e21c6f4"
branch_labels = None
depends_on = None

TABLE = "web3_candidates"


def upgrade() -> None:
    """Drop all Web3 rows along with the table's indexes and owned sequence."""
    if sa.inspect(op.get_bind()).has_table(TABLE):
        op.drop_table(TABLE)


def downgrade() -> None:
    """Restore the empty legacy schema; deleted rows cannot be restored."""
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column(
                "id",
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                autoincrement=True,
                primary_key=True,
            ),
            sa.Column("source", sa.String(length=50), nullable=False),
            sa.Column("project_name", sa.Text(), nullable=False),
            sa.Column("symbol", sa.String(length=32), nullable=True),
            sa.Column("announcement_url", sa.Text(), nullable=True),
            sa.Column("announcement_title", sa.Text(), nullable=True),
            sa.Column("announced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("event_start_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("event_end_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expected_listing_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("chain", sa.String(length=50), nullable=True),
            sa.Column("contract_address", sa.Text(), nullable=True),
            sa.Column(
                "status",
                sa.String(length=32),
                server_default="discovered",
                nullable=False,
            ),
            sa.Column(
                "raw_payload",
                postgresql.JSONB(astext_type=sa.Text()).with_variant(
                    sa.JSON(), "sqlite"
                ),
                nullable=True,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
        )

    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns(TABLE)}
    indexes = {index["name"] for index in inspector.get_indexes(TABLE)}
    for column in ("source", "symbol", "chain", "status"):
        name = f"ix_{TABLE}_{column}"
        if name not in indexes and column in columns:
            op.create_index(name, TABLE, [column], unique=False)
