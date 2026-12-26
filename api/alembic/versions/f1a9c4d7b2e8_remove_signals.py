"""Remove the signals table and the signal ids of bots and grid ladders.

Nothing writes signals any more, and the deal code that read them served
strategies that no longer open bots. The stored signals are deleted: back up
the table first if their history is wanted.

To run an image that is older than this revision, downgrade first, with an
image that knows it. See the rollback input of prod-deploy.yml.

Revision ID: f1a9c4d7b2e8
Revises: e7b3c9a1f5d2
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "f1a9c4d7b2e8"
down_revision: Union[str, Sequence[str], None] = "e7b3c9a1f5d2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "signals"
COLUMN = "signal_id"
REFERRING_TABLES = ("bot", "grid_ladder")
SIGNAL_INDEXES: dict[str, list[str | sa.TextClause]] = {
    "ix_signals_algorithm_name_generated_at": [
        "algorithm_name",
        sa.text("generated_at DESC"),
    ],
    "ix_signals_symbol_generated_at": ["symbol", sa.text("generated_at DESC")],
    "ix_signals_current_regime": ["current_regime"],
    "ix_signals_generated_at": [sa.text("generated_at DESC")],
}
# The real values of a lost column are unknown; these mark them as such.
BACKFILL = {
    "algorithm_name": "",
    "symbol": "",
    "generated_at": "1970-01-01 00:00:00+00",
    "direction": "",
}


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in REFERRING_TABLES:
        if not inspector.has_table(table):
            continue
        if COLUMN not in {column["name"] for column in inspector.get_columns(table)}:
            continue
        index = f"ix_{table}_{COLUMN}"
        if any(row["name"] == index for row in inspector.get_indexes(table)):
            op.drop_index(index, table_name=table)
        # Dropping the column drops its foreign key. SQLite needs a rebuild.
        with op.batch_alter_table(table) as batch:
            batch.drop_column(COLUMN)
    if inspector.has_table(TABLE):
        op.drop_table(TABLE)


def signal_columns() -> list[sa.Column]:
    """The columns of signals, without its id, as the previous release has them."""
    payload = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    return [
        sa.Column("algorithm_name", sa.String(128), nullable=False),
        sa.Column("symbol", sa.String(64), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direction", sa.String(16), nullable=False),
        sa.Column("autotrade", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("current_regime", sa.String(32)),
        sa.Column("context", payload, nullable=False, server_default="{}"),
        sa.Column("bot_params", payload, nullable=False, server_default="{}"),
        sa.Column("indicators", payload, nullable=False, server_default="{}"),
        sa.Column("signal_kind", sa.String(32), nullable=False, server_default="bot"),
        sa.Column("grid_params", payload, nullable=False, server_default="{}"),
    ]


def restore_signals_table() -> None:
    """Create signals, or add the columns that an existing one does not have."""
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        op.create_table(
            TABLE, sa.Column("id", sa.Integer(), primary_key=True), *signal_columns()
        )
        return
    present = {column["name"] for column in inspector.get_columns(TABLE)}
    for column in signal_columns():
        if column.name in present:
            continue
        # A required column without a default needs a value for existing rows.
        backfill = BACKFILL.get(column.name)
        if backfill is not None:
            column.server_default = sa.DefaultClause(backfill)
        with op.batch_alter_table(TABLE) as batch:
            batch.add_column(column)
        if backfill is not None:
            with op.batch_alter_table(TABLE) as batch:
                batch.alter_column(column.name, server_default=None)


def downgrade() -> None:
    """Restore the empty table and columns under their original names.

    Older revisions drop these objects by name when they are downgraded.
    """
    restore_signals_table()
    inspector = sa.inspect(op.get_bind())
    for name, columns in SIGNAL_INDEXES.items():
        op.create_index(name, TABLE, columns, if_not_exists=True)
    op.create_index(
        "ix_signals_context_gin",
        TABLE,
        ["context"],
        if_not_exists=True,
        postgresql_using="gin",
        postgresql_ops={"context": "jsonb_path_ops"},
    )

    for table in REFERRING_TABLES:
        if not inspector.has_table(table):
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        has_foreign_key = any(
            key["constrained_columns"] == [COLUMN]
            for key in inspector.get_foreign_keys(table)
        )
        if COLUMN not in columns or not has_foreign_key:
            with op.batch_alter_table(table) as batch:
                if COLUMN not in columns:
                    batch.add_column(sa.Column(COLUMN, sa.Integer()))
                if not has_foreign_key:
                    batch.create_foreign_key(
                        f"fk_{table}_{COLUMN}_{TABLE}",
                        TABLE,
                        [COLUMN],
                        ["id"],
                        ondelete="SET NULL",
                    )
        op.create_index(f"ix_{table}_{COLUMN}", table, [COLUMN], if_not_exists=True)
