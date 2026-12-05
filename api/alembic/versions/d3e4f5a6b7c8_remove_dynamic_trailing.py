"""Remove dynamic trailing configuration.

Revision ID: d3e4f5a6b7c8
Revises: c6e2f8a9d410
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d3e4f5a6b7c8"
down_revision: Union[str, Sequence[str], None] = "c6e2f8a9d410"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("bot", "paper_trading", "autotrade", "test_autotrade")


def _columns(bind: sa.engine.Connection, table: str) -> set[str]:
    inspector = sa.inspect(bind)
    if not inspector.has_table(table):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def _enum_labels(bind: sa.engine.Connection) -> dict[str, list[str]]:
    rows = bind.execute(
        sa.text(
            "SELECT t.typname, e.enumlabel "
            "FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid "
            "JOIN pg_namespace n ON n.oid = t.typnamespace "
            "WHERE t.typname IN ('closeconditions', 'closeconditions_old') "
            "AND n.nspname = current_schema() "
            "ORDER BY t.typname, e.enumsortorder"
        )
    )
    enums: dict[str, list[str]] = {}
    for name, label in rows:
        enums.setdefault(name, []).append(label)
    return enums


def _replace_close_condition_enum(bind: sa.engine.Connection) -> None:
    if bind.dialect.name != "postgresql":
        return

    enums = _enum_labels(bind)
    current_labels = enums.get("closeconditions", [])
    old_labels = enums.get("closeconditions_old", [])
    removed_labels = {"dynamic_trailing", "dynamic_trailling"}
    if not (removed_labels & set(current_labels)) and not old_labels:
        return

    for table in TABLES:
        if "close_condition" in _columns(bind, table):
            op.execute(
                sa.text(
                    f"UPDATE {table} SET close_condition = 'timestamp' "
                    "WHERE close_condition::text IN "
                    "('dynamic_trailing', 'dynamic_trailling')"
                )
            )

    if "closeconditions" in enums and removed_labels & set(current_labels):
        if "closeconditions_old" not in enums:
            op.execute("ALTER TYPE closeconditions RENAME TO closeconditions_old")
        op.execute(
            "CREATE TYPE closeconditions AS ENUM ('timestamp', 'market_reversal')"
        )
    elif "closeconditions" not in enums and "closeconditions_old" in enums:
        op.execute(
            "CREATE TYPE closeconditions AS ENUM ('timestamp', 'market_reversal')"
        )

    if "closeconditions_old" in enums:
        for table in TABLES:
            if "close_condition" in _columns(bind, table):
                op.execute(
                    f"ALTER TABLE {table} ALTER COLUMN close_condition "
                    "TYPE closeconditions USING close_condition::text::closeconditions"
                )
        op.execute("DROP TYPE closeconditions_old")


def upgrade() -> None:
    bind = op.get_bind()
    for table in TABLES:
        columns = _columns(bind, table)
        if "close_condition" in columns:
            op.execute(
                sa.text(
                    f"UPDATE {table} SET close_condition = 'timestamp' "
                    "WHERE CAST(close_condition AS TEXT) "
                    "IN ('dynamic_trailing', 'dynamic_trailling')"
                )
            )
        for name in ("dynamic_trailing", "dynamic_trailling"):
            if name in columns:
                op.drop_column(table, name)

    _replace_close_condition_enum(bind)


def downgrade() -> None:
    bind = op.get_bind()
    for table in TABLES:
        columns = _columns(bind, table)
        if "dynamic_trailing" not in columns and table == "bot":
            op.add_column(
                table,
                sa.Column(
                    "dynamic_trailing",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )

    if bind.dialect.name == "postgresql":
        enums = _enum_labels(bind)
        if "dynamic_trailing" not in enums.get("closeconditions", []):
            op.execute("ALTER TYPE closeconditions ADD VALUE 'dynamic_trailing'")
