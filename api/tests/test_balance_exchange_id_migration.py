import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import (
    e7a1c4b9d2f6_add_balance_snapshot_exchange_id as migration,
)


@pytest.mark.parametrize("existing_column", [False, True])
def test_balance_exchange_migration_leaves_unknown_snapshots_unclassified(
    monkeypatch, existing_column
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE consolidated_balances (id INTEGER PRIMARY KEY)")
        )
        # One snapshot from Binance and one from KuCoin, both without a label.
        connection.execute(text("INSERT INTO consolidated_balances VALUES (1), (2)"))
        if existing_column:
            # A column that exists without its revision marker keeps the
            # exchange already recorded for a snapshot.
            connection.execute(
                text("ALTER TABLE consolidated_balances ADD COLUMN exchange_id VARCHAR")
            )
            connection.execute(
                text(
                    "UPDATE consolidated_balances SET exchange_id = 'BINANCE' "
                    "WHERE id = 1"
                )
            )

        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        migration.upgrade()

        assert connection.execute(
            text("SELECT id, exchange_id FROM consolidated_balances ORDER BY id")
        ).all() == [(1, "BINANCE" if existing_column else None), (2, None)]

        migration.downgrade()
        migration.downgrade()
        assert "exchange_id" not in {
            column["name"]
            for column in inspect(connection).get_columns("consolidated_balances")
        }
