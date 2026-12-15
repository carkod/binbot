import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import (
    b8c5d2e7f1a3_remove_dynamic_position_sizing as migration,
)


@pytest.mark.parametrize("state", ["not_migrated", "already_migrated"])
def test_migration_drops_sizing_columns_and_replays(monkeypatch, state):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        sizing_bot = (
            ", dynamic_position_sizing BOOLEAN" if state == "not_migrated" else ""
        )
        sizing_deal = (
            ", position_size_order JSON, position_size_pct FLOAT, position_size_reference_price FLOAT"
            if state == "not_migrated"
            else ""
        )
        connection.execute(
            text(
                f"CREATE TABLE bot (id INTEGER PRIMARY KEY, name TEXT, status TEXT, deal_id INTEGER{sizing_bot})"
            )
        )
        connection.execute(
            text(f"CREATE TABLE paper_trading (id INTEGER PRIMARY KEY{sizing_bot})")
        )
        connection.execute(
            text(
                f"CREATE TABLE deal (id INTEGER PRIMARY KEY, base_order_size FLOAT{sizing_deal})"
            )
        )
        connection.execute(
            text("INSERT INTO bot (id, name, status) VALUES (1, 'kept', 'active')")
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.upgrade()

        inspector = inspect(connection)
        assert {c["name"] for c in inspector.get_columns("bot")} == {
            "id",
            "name",
            "status",
            "deal_id",
        }
        assert "dynamic_position_sizing" not in {
            c["name"] for c in inspector.get_columns("paper_trading")
        }
        assert {c["name"] for c in inspector.get_columns("deal")} == {
            "id",
            "base_order_size",
        }
        assert connection.execute(text("SELECT name FROM bot")).scalar() == "kept"


@pytest.mark.parametrize(
    ("status", "order", "blocked"),
    [
        ("active", '\'{"client_oid": "x", "submission_phase": "submitting"}\'', True),
        ("pending", '\'{"client_oid": "x"}\'', True),
        ("active", "'null'", False),
        ("active", "NULL", False),
        ("completed", '\'{"client_oid": "x"}\'', False),
        ("closed", '\'{"client_oid": "x"}\'', False),
    ],
)
def test_migration_blocks_only_on_a_live_bots_real_sizing_order(
    monkeypatch, status, order, blocked
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE bot (id TEXT PRIMARY KEY, status TEXT, deal_id TEXT, "
                "dynamic_position_sizing BOOLEAN)"
            )
        )
        connection.execute(
            text("CREATE TABLE deal (id TEXT PRIMARY KEY, position_size_order JSON)")
        )
        connection.execute(text("CREATE TABLE paper_trading (id INTEGER PRIMARY KEY)"))
        connection.execute(text(f"INSERT INTO deal VALUES ('d1', {order})"))
        connection.execute(
            text(f"INSERT INTO bot VALUES ('bot-1', '{status}', 'd1', 0)")
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        if blocked:
            with pytest.raises(RuntimeError, match="bot-1"):
                migration.upgrade()
            assert "position_size_order" in {
                c["name"] for c in inspect(connection).get_columns("deal")
            }
        else:
            migration.upgrade()
            assert "position_size_order" not in {
                c["name"] for c in inspect(connection).get_columns("deal")
            }
