import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import b7d1e9f3a2c4_add_symbol_tick_and_lot_size as migration


def _columns(connection) -> set[str]:
    return {
        column["name"] for column in inspect(connection).get_columns("symbol_exchange")
    }


@pytest.mark.parametrize("existing", [(), ("tick_size",), ("tick_size", "lot_size")])
def test_tick_and_lot_size_migration_replays_on_any_partial_schema(
    monkeypatch, existing
):
    """Pre-migration, partly migrated and fully migrated schemas all upgrade."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        extra = "".join(f", {name} FLOAT" for name in existing)
        connection.execute(
            text(
                "CREATE TABLE symbol_exchange (id INTEGER PRIMARY KEY, "
                f"symbol_id TEXT, price_precision INTEGER{extra})"
            )
        )
        connection.execute(
            text(
                "INSERT INTO symbol_exchange (id, symbol_id, price_precision) "
                "VALUES (1, 'SOLUSDTM', 3)"
            )
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.upgrade()

        assert {"tick_size", "lot_size"} <= _columns(connection)
        # Existing rows keep their data; the increments arrive at re-ingestion.
        row = connection.execute(
            text("SELECT price_precision, tick_size, lot_size FROM symbol_exchange")
        ).one()
        assert tuple(row) == (3, None, None)


def test_tick_and_lot_size_migration_downgrades_and_replays(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE symbol_exchange (id INTEGER PRIMARY KEY)")
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.downgrade()
        migration.downgrade()

        assert not {"tick_size", "lot_size"} & _columns(connection)


def test_tick_and_lot_size_migration_skips_a_missing_table(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()

        assert not inspect(connection).has_table("symbol_exchange")
