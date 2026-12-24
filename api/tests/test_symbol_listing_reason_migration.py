import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import (
    a4c8e2f61b9d_symbol_exchange_listing_reason as migration,
)

AT_RISK = "At risk to be delisted soon"
SCHEDULED = "KuCoin futures delisting scheduled for 2026-12-07 07:00 UTC"


def _columns(connection) -> set[str]:
    return {
        column["name"] for column in inspect(connection).get_columns("symbol_exchange")
    }


def _create_schema(connection, state: str) -> None:
    """state: before (no column), column (added, not backfilled), migrated."""
    column = "" if state == "before" else ", listing_reason VARCHAR NOT NULL DEFAULT ''"
    connection.execute(
        text(
            "CREATE TABLE symbol (id VARCHAR PRIMARY KEY, active BOOLEAN, "
            "blacklist_reason VARCHAR)"
        )
    )
    connection.execute(
        text(
            "CREATE TABLE symbol_exchange (id INTEGER PRIMARY KEY, symbol_id VARCHAR, "
            f"exchange_id VARCHAR{column})"
        )
    )
    migrated = state == "migrated"
    connection.execute(
        text(
            "INSERT INTO symbol VALUES "
            "('YGGUSDT', :ygg_active, :ygg_reason), "
            "('SNXXUSDTM', :snxx_active, :snxx_reason), "
            "('MANUALUSDT', false, 'Manual blacklist'), "
            "('QUIETUSDT', false, ''), "
            "('ORPHANUSDT', false, :orphan_reason)"
        ),
        {
            "ygg_active": migrated,
            "ygg_reason": "" if migrated else AT_RISK,
            "snxx_active": migrated,
            "snxx_reason": "" if migrated else SCHEDULED,
            "orphan_reason": AT_RISK,
        },
    )
    connection.execute(
        text(
            "INSERT INTO symbol_exchange (id, symbol_id, exchange_id) VALUES "
            "(1, 'YGGUSDT', 'KUCOIN'), (2, 'YGGUSDT', 'BINANCE'), "
            "(3, 'SNXXUSDTM', 'KUCOIN'), (4, 'MANUALUSDT', 'KUCOIN'), "
            "(5, 'QUIETUSDT', 'KUCOIN'), (6, 'ORPHANUSDT', 'BINANCE')"
        )
    )
    if migrated:
        connection.execute(
            text("UPDATE symbol_exchange SET listing_reason = :r WHERE id = 1"),
            {"r": AT_RISK},
        )
        connection.execute(
            text("UPDATE symbol_exchange SET listing_reason = :r WHERE id = 3"),
            {"r": SCHEDULED},
        )


def _symbols(connection) -> dict[str, tuple[bool, str]]:
    rows = connection.execute(
        text("SELECT id, active, blacklist_reason FROM symbol")
    ).all()
    return {row.id: (bool(row.active), row.blacklist_reason) for row in rows}


def _links(connection) -> dict[tuple[str, str], str]:
    rows = connection.execute(
        text("SELECT symbol_id, exchange_id, listing_reason FROM symbol_exchange")
    ).all()
    return {(row.symbol_id, row.exchange_id): row.listing_reason for row in rows}


@pytest.mark.parametrize("state", ["before", "column", "migrated"])
def test_kucoin_listing_reasons_move_to_the_kucoin_link_on_any_schema(
    monkeypatch, state
):
    """A KuCoin restriction no longer blocks the pair's Binance link."""
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_schema(connection, state)
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.upgrade()

        assert "listing_reason" in _columns(connection)
        assert _symbols(connection) == {
            "YGGUSDT": (True, ""),
            "SNXXUSDTM": (True, ""),
            "MANUALUSDT": (False, "Manual blacklist"),
            "QUIETUSDT": (False, ""),
            # No KuCoin link to carry the reason: the symbol keeps it.
            "ORPHANUSDT": (False, AT_RISK),
        }
        assert _links(connection) == {
            ("YGGUSDT", "KUCOIN"): AT_RISK,
            ("YGGUSDT", "BINANCE"): "",
            ("SNXXUSDTM", "KUCOIN"): SCHEDULED,
            ("MANUALUSDT", "KUCOIN"): "",
            ("QUIETUSDT", "KUCOIN"): "",
            ("ORPHANUSDT", "BINANCE"): "",
        }


def test_downgrade_restores_kucoin_listing_state_on_the_symbol(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_schema(connection, "migrated")
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.downgrade()
        migration.downgrade()

        assert "listing_reason" not in _columns(connection)
        symbols = _symbols(connection)
        assert symbols["YGGUSDT"] == (False, AT_RISK)
        assert symbols["SNXXUSDTM"] == (False, SCHEDULED)
        assert symbols["MANUALUSDT"] == (False, "Manual blacklist")


def test_listing_reason_migration_skips_missing_tables(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.downgrade()

        assert not inspect(connection).has_table("symbol_exchange")
