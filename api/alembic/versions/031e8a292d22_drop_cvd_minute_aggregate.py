"""Drop the market-wide CVD rollup; keep per-contract CVD self-contained.

`cvd_bucket` takes over the two fields the symbol series used to join from
`cvd_minute`: `finalized` and `updated_at`. Existing rows copy them from
`cvd_minute` while that table still exists. Rows without a rollup row keep the
epoch `updated_at`, so readers treat them as stale instead of fresh.

Revision ID: 031e8a292d22
Revises: e4a7c2d9f816
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "031e8a292d22"
down_revision: Union[str, Sequence[str], None] = "e4a7c2d9f816"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BUCKET = "cvd_bucket"
ROLLUP = "cvd_minute"
EPOCH = "1970-01-01 00:00:00+00:00"


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(BUCKET):
        return
    existing = {c["name"] for c in sa.inspect(bind).get_columns(BUCKET)}
    if "finalized" not in existing:
        op.add_column(
            BUCKET,
            sa.Column(
                "finalized", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
        )
    if "updated_at" not in existing:
        op.add_column(
            BUCKET,
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=EPOCH,
            ),
        )
    if sa.inspect(bind).has_table(ROLLUP):
        # Correlated subqueries keep this portable and replay-safe.
        for column in ("finalized", "updated_at"):
            op.execute(
                f"""
                UPDATE {BUCKET} SET {column} = COALESCE(
                    (
                        SELECT {ROLLUP}.{column} FROM {ROLLUP}
                        WHERE {ROLLUP}.source = {BUCKET}.source
                        AND {ROLLUP}.minute = {BUCKET}.minute
                    ),
                    {BUCKET}.{column}
                )
                """
            )
        op.drop_table(ROLLUP)


def downgrade() -> None:
    """Restore the empty rollup schema; dropped rollup rows cannot be restored."""
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(ROLLUP):
        op.create_table(
            ROLLUP,
            sa.Column("source", sa.String(32), primary_key=True),
            sa.Column("minute", sa.BigInteger(), primary_key=True),
            sa.Column("buy", sa.Float(), nullable=False, server_default="0"),
            sa.Column("sell", sa.Float(), nullable=False, server_default="0"),
            sa.Column(
                "expected_symbols", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "covered_symbols", sa.Integer(), nullable=False, server_default="0"
            ),
            sa.Column(
                "universe", sa.String(64), nullable=False, server_default="unknown"
            ),
            sa.Column(
                "finalized", sa.Boolean(), nullable=False, server_default=sa.false()
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
        op.create_index(f"ix_{ROLLUP}_minute", ROLLUP, ["minute"])
    if not sa.inspect(bind).has_table(BUCKET):
        return
    existing = {c["name"] for c in sa.inspect(bind).get_columns(BUCKET)}
    with op.batch_alter_table(BUCKET) as batch:
        for column in ("finalized", "updated_at"):
            if column in existing:
                batch.drop_column(column)
