import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import f3a91c7d2e64_hyperliquid_symbol_exchange as migration


def build(conn, *, migrated: bool) -> None:
    conn.execute(
        text(
            "CREATE TABLE symbol (id VARCHAR PRIMARY KEY, "
            "base_asset VARCHAR, quote_asset VARCHAR)"
        )
    )
    extra = (
        ", price_significant_figures INTEGER, max_leverage INTEGER" if migrated else ""
    )
    conn.execute(
        text(
            "CREATE TABLE symbol_exchange (id INTEGER PRIMARY KEY, symbol_id VARCHAR, "
            f"exchange_id VARCHAR, instrument_id VARCHAR{extra})"
        )
    )
    conn.execute(
        text(
            "INSERT INTO symbol VALUES ('XBTUSDTM', 'XBT', 'USDT'), "
            "('BTCUSDT', 'BTC', 'USDT'), ('NOASSETUSDT', '', 'USDT')"
        )
    )
    conn.execute(
        text(
            "INSERT INTO symbol_exchange (id, symbol_id, exchange_id, instrument_id) "
            "VALUES (1, 'XBTUSDTM', 'KUCOIN', NULL), (2, 'BTCUSDT', 'KUCOIN', NULL), "
            "(3, 'BTCUSDT', 'BINANCE', NULL), (4, 'NOASSETUSDT', 'KUCOIN', NULL), "
            "(5, 'XBTUSDTM', 'OKX', 'BTC-USDT-SWAP')"
        )
    )


@pytest.mark.parametrize("migrated", [False, True])
def test_upgrade_adds_columns_and_fills_each_exchange_symbol(monkeypatch, migrated):
    """Runs twice on a fresh and on an already-migrated schema."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        build(conn, migrated=migrated)
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(conn))
        )

        migration.upgrade()
        migration.upgrade()

        columns = {c["name"] for c in inspect(conn).get_columns("symbol_exchange")}
        assert {"price_significant_figures", "max_leverage"} <= columns
        rows: dict[int, str | None] = {
            row_id: instrument_id
            for row_id, instrument_id in conn.execute(
                text("SELECT id, instrument_id FROM symbol_exchange ORDER BY id")
            ).tuples()
        }
        assert rows == {
            1: "XBTUSDTM",  # KuCoin futures use the symbol id
            2: "BTC-USDT",  # KuCoin spot uses BASE-QUOTE
            3: "BTCUSDT",  # Binance uses the symbol id
            4: None,  # no assets to build a KuCoin spot name from
            5: "BTC-USDT-SWAP",  # set values are kept
        }


@pytest.mark.parametrize("migrated", [True, False])
def test_downgrade_removes_hyperliquid_links_and_the_new_columns(monkeypatch, migrated):
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        build(conn, migrated=migrated)
        conn.execute(
            text(
                "INSERT INTO symbol_exchange (id, symbol_id, exchange_id) "
                "VALUES (6, 'XBTUSDTM', 'HYPERLIQUID')"
            )
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(conn))
        )

        migration.downgrade()
        migration.downgrade()

        columns = {c["name"] for c in inspect(conn).get_columns("symbol_exchange")}
        assert not {"price_significant_figures", "max_leverage"} & columns
        exchanges = conn.execute(
            text("SELECT DISTINCT exchange_id FROM symbol_exchange")
        ).scalars()
        assert "HYPERLIQUID" not in set(exchanges)
