import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import (
    c7f3a9d2e5b1_drop_symbol_exchange_listing_reason as migration,
)

SCHEDULED = "KuCoin futures delisting scheduled for 2026-12-07 07:00 UTC"
DELISTED = "Delisted from KuCoin futures"
NOT_ON_OKX = "Not trading on OKX futures"

# The state every schema reaches: reasons on the symbol, first reason wins.
EXPECTED = {
    "SNXXUSDTM": (False, SCHEDULED),
    "SOLUSDTM": (False, NOT_ON_OKX),
    "BOTHUSDTM": (False, DELISTED),
    "MANUALUSDTM": (False, "Manual blacklist"),
    "QUIETUSDTM": (False, DELISTED),
    "LIVEUSDTM": (True, ""),
}


def _columns(connection) -> set[str]:
    return {
        column["name"] for column in inspect(connection).get_columns("symbol_exchange")
    }


def _symbols(connection) -> dict[str, tuple[bool, str]]:
    rows = connection.execute(
        text("SELECT id, active, blacklist_reason FROM symbol")
    ).all()
    return {row.id: (bool(row.active), row.blacklist_reason) for row in rows}


def _create_schema(connection, migrated: bool) -> None:
    connection.execute(
        text(
            "CREATE TABLE symbol (id VARCHAR PRIMARY KEY, active BOOLEAN, "
            "blacklist_reason VARCHAR)"
        )
    )
    column = "" if migrated else ", listing_reason VARCHAR NOT NULL DEFAULT ''"
    connection.execute(
        text(
            "CREATE TABLE symbol_exchange (id INTEGER PRIMARY KEY, symbol_id VARCHAR, "
            f"exchange_id VARCHAR{column})"
        )
    )
    if migrated:
        symbols = EXPECTED
    else:
        symbols = {symbol: (True, "") for symbol in EXPECTED}
        symbols["MANUALUSDTM"] = (False, "Manual blacklist")
        symbols["QUIETUSDTM"] = (False, "")
    for symbol, (active, reason) in symbols.items():
        connection.execute(
            text("INSERT INTO symbol VALUES (:id, :active, :reason)"),
            {"id": symbol, "active": active, "reason": reason},
        )
    links = [
        ("SNXXUSDTM", "OKX", ""),
        ("SNXXUSDTM", "KUCOIN", SCHEDULED),
        ("SOLUSDTM", "KUCOIN", ""),
        ("SOLUSDTM", "OKX", NOT_ON_OKX),
        # OKX's row comes first; the KuCoin reason still wins.
        ("BOTHUSDTM", "OKX", NOT_ON_OKX),
        ("BOTHUSDTM", "KUCOIN", DELISTED),
        ("MANUALUSDTM", "KUCOIN", DELISTED),
        ("QUIETUSDTM", "KUCOIN", DELISTED),
        ("LIVEUSDTM", "KUCOIN", ""),
    ]
    for index, (symbol, exchange, reason) in enumerate(links):
        if migrated:
            connection.execute(
                text("INSERT INTO symbol_exchange VALUES (:id, :symbol, :exchange)"),
                {"id": index, "symbol": symbol, "exchange": exchange},
            )
        else:
            connection.execute(
                text(
                    "INSERT INTO symbol_exchange "
                    "VALUES (:id, :symbol, :exchange, :reason)"
                ),
                {"id": index, "symbol": symbol, "exchange": exchange, "reason": reason},
            )


@pytest.mark.parametrize("migrated", [False, True])
def test_link_reasons_move_to_the_symbol_and_the_first_reason_wins(
    monkeypatch, migrated
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_schema(connection, migrated)
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.upgrade()

        assert "listing_reason" not in _columns(connection)
        assert _symbols(connection) == EXPECTED


def test_downgrade_restores_the_column_and_keeps_symbol_reasons(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_schema(connection, migrated=True)
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.downgrade()
        migration.downgrade()

        assert "listing_reason" in _columns(connection)
        assert _symbols(connection) == EXPECTED


def test_listing_reason_drop_skips_missing_tables(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.downgrade()

        assert not inspect(connection).has_table("symbol_exchange")
