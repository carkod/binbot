"""Drop the redundant index and unique rule on inquirytable.id.

The primary key already indexes the column and keeps it unique. A database
built by the migrations has neither extra; one built from the old model can.

Revision ID: e7b3c9a1f5d2
Revises: d8a1f4c6b2e9
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e7b3c9a1f5d2"
down_revision: Union[str, Sequence[str], None] = "d8a1f4c6b2e9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "inquirytable"
INDEX = "ix_inquirytable_id"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    if any(index["name"] == INDEX for index in inspector.get_indexes(TABLE)):
        op.drop_index(INDEX, table_name=TABLE)
    for constraint in inspector.get_unique_constraints(TABLE):
        name = constraint["name"]
        if constraint["column_names"] == ["id"] and name:
            # SQLite can only drop a constraint by rebuilding the table.
            with op.batch_alter_table(TABLE) as batch:
                batch.drop_constraint(name, type_="unique")


def downgrade() -> None:
    """The primary key covers the same queries: there is nothing to restore."""
