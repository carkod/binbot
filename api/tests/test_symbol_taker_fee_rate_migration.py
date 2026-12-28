import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import a4c8e2f6b1d9_add_symbol_taker_fee_rate as migration


def _columns(connection) -> set[str]:
    return {
        column["name"] for column in inspect(connection).get_columns("symbol_exchange")
    }


@pytest.mark.parametrize("existing", ["", ", taker_fee_rate FLOAT"])
def test_taker_fee_rate_migration_replays_and_downgrades(monkeypatch, existing):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(f"CREATE TABLE symbol_exchange (id INTEGER PRIMARY KEY{existing})")
        )
        connection.execute(text("INSERT INTO symbol_exchange (id) VALUES (1)"))
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.upgrade()

        row = connection.execute(
            text("SELECT id, taker_fee_rate FROM symbol_exchange")
        ).one()
        assert tuple(row) == (1, None)

        migration.downgrade()
        migration.downgrade()

        assert "taker_fee_rate" not in _columns(connection)


def test_taker_fee_rate_migration_skips_a_missing_table(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.downgrade()

        assert not inspect(connection).has_table("symbol_exchange")
