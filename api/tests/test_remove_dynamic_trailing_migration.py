import os
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import d3e4f5a6b7c8_remove_dynamic_trailing as migration


@pytest.mark.parametrize("has_column", [False, True])
def test_dynamic_trailing_migration_is_idempotent_on_sqlite(monkeypatch, has_column):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        column = ", dynamic_trailing BOOLEAN NOT NULL DEFAULT 0" if has_column else ""
        connection.execute(
            text(
                "CREATE TABLE bot (id INTEGER PRIMARY KEY, close_condition TEXT"
                f"{column})"
            )
        )
        connection.execute(
            text("INSERT INTO bot (id, close_condition) VALUES (1, 'dynamic_trailing')")
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.upgrade()

        assert "dynamic_trailing" not in {
            column["name"] for column in inspect(connection).get_columns("bot")
        }
        assert (
            connection.execute(
                text("SELECT close_condition FROM bot WHERE id = 1")
            ).scalar_one()
            == "timestamp"
        )


def test_dynamic_trailing_enum_is_removed_and_migration_replays_on_postgres(
    monkeypatch,
):
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set TEST_POSTGRES_URL to run PostgreSQL enum migration tests")
    engine = create_engine(url)
    schema = f"remove_dynamic_trailing_{uuid4().hex}"
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            try:
                conn.execute(text(f'SET search_path TO "{schema}"'))
                conn.execute(
                    text(
                        "CREATE TYPE closeconditions AS ENUM "
                        "('dynamic_trailing', 'timestamp', 'market_reversal')"
                    )
                )
                conn.execute(
                    text(
                        "CREATE TABLE bot (id INTEGER PRIMARY KEY, "
                        "close_condition closeconditions, dynamic_trailing BOOLEAN)"
                    )
                )
                conn.execute(
                    text("INSERT INTO bot VALUES (1, 'dynamic_trailing', true)")
                )
                monkeypatch.setattr(
                    migration, "op", Operations(MigrationContext.configure(conn))
                )

                migration.upgrade()
                migration.upgrade()

                assert "dynamic_trailing" not in {
                    column["name"] for column in inspect(conn).get_columns("bot")
                }
                assert (
                    conn.execute(
                        text("SELECT close_condition::text FROM bot WHERE id = 1")
                    ).scalar_one()
                    == "timestamp"
                )
                assert conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "JOIN pg_type ON pg_enum.enumtypid = pg_type.oid "
                        "WHERE typname = 'closeconditions' ORDER BY enumsortorder"
                    )
                ).scalars().all() == [
                    "timestamp",
                    "market_reversal",
                ]
            finally:
                conn.execute(text("SET search_path TO public"))
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        engine.dispose()
