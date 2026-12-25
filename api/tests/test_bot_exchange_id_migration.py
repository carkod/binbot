import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import b1e4d7a9c2f5_add_bot_exchange_id as migration


@pytest.mark.parametrize("existing_column", [False, True])
def test_bot_exchange_migration_fills_old_bots_as_kucoin_and_replays(
    monkeypatch, existing_column
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE bot (id TEXT PRIMARY KEY, pair TEXT)"))
        connection.execute(
            text("INSERT INTO bot VALUES ('old', 'XBTUSDTM'), ('older', 'ETHUSDTM')")
        )
        if existing_column:
            # A column that exists without its revision marker keeps the
            # exchange already chosen for a bot.
            connection.execute(text("ALTER TABLE bot ADD COLUMN exchange_id VARCHAR"))
            connection.execute(
                text("UPDATE bot SET exchange_id = 'HYPERLIQUID' WHERE id = 'old'")
            )

        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        migration.upgrade()

        assert connection.execute(
            text("SELECT id, exchange_id FROM bot ORDER BY id")
        ).all() == [
            ("old", "HYPERLIQUID" if existing_column else "KUCOIN"),
            ("older", "KUCOIN"),
        ]
        columns = {
            column["name"]: column for column in inspect(connection).get_columns("bot")
        }
        assert columns["exchange_id"]["nullable"] is False
        connection.execute(text("INSERT INTO bot (id) VALUES ('new')"))
        assert (
            connection.execute(
                text("SELECT exchange_id FROM bot WHERE id = 'new'")
            ).scalar_one()
            == "KUCOIN"
        )

        migration.downgrade()
        migration.downgrade()
        assert "exchange_id" not in {
            column["name"] for column in inspect(connection).get_columns("bot")
        }
