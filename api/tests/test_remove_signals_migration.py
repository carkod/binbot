import importlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

migration = importlib.import_module("api.alembic.versions.f1a9c4d7b2e8_remove_signals")


@pytest.mark.parametrize("already_migrated", [False, True])
def test_bots_and_ladders_survive_the_removal_of_signals(monkeypatch, already_migrated):
    with create_engine("sqlite://").begin() as connection:
        if not already_migrated:
            connection.execute(text("CREATE TABLE signals (id INTEGER PRIMARY KEY)"))
            connection.execute(text("INSERT INTO signals VALUES (1)"))
        for table in ("bot", "grid_ladder"):
            column = (
                ""
                if already_migrated
                else ", signal_id INTEGER REFERENCES signals (id)"
            )
            connection.execute(
                text(f"CREATE TABLE {table} (id TEXT PRIMARY KEY, pair TEXT{column})")
            )
            values = "'kept', 'XBTUSDCM'" + ("" if already_migrated else ", 1")
            connection.execute(text(f"INSERT INTO {table} VALUES ({values})"))
            if not already_migrated:
                connection.execute(
                    text(f"CREATE INDEX ix_{table}_signal_id ON {table} (signal_id)")
                )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        def columns(table: str) -> set[str]:
            return {column["name"] for column in inspect(connection).get_columns(table)}

        migration.upgrade()
        migration.upgrade()

        assert not inspect(connection).has_table("signals")
        for table in ("bot", "grid_ladder"):
            assert columns(table) == {"id", "pair"}
            rows = connection.execute(text(f"SELECT id, pair FROM {table}")).all()
            assert rows == [("kept", "XBTUSDCM")]

        migration.downgrade()
        migration.downgrade()

        assert inspect(connection).has_table("signals")
        for table in ("bot", "grid_ladder"):
            assert "signal_id" in columns(table)
            # Older revisions drop these by name.
            keys = inspect(connection).get_foreign_keys(table)
            assert [key["name"] for key in keys] == [f"fk_{table}_signal_id_signals"]
            indexes = inspect(connection).get_indexes(table)
            assert [index["name"] for index in indexes] == [f"ix_{table}_signal_id"]


def test_downgrade_completes_a_partially_restored_signals_table(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        connection.execute(
            text("CREATE TABLE signals (id INTEGER PRIMARY KEY, symbol TEXT)")
        )
        connection.execute(text("INSERT INTO signals VALUES (1, 'XBTUSDCM')"))
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.downgrade()
        migration.downgrade()

        columns = {
            column["name"]: column
            for column in inspect(connection).get_columns("signals")
        }
        expected = {column.name for column in migration.signal_columns()}
        assert set(columns) == {"id", *expected}
        for name in ("algorithm_name", "generated_at", "direction"):
            assert not columns[name]["nullable"]
            assert columns[name]["default"] is None
        row = connection.execute(
            text("SELECT symbol, algorithm_name, context FROM signals")
        ).one()
        assert tuple(row) == ("XBTUSDCM", "", "{}")
