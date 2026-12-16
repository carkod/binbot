from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import (
    b1bb0c7329b1_add_futures_price_sample_turnover_oi as migration,
)

TABLE = "futures_price_sample"


def _create_sample_table(connection, extra_columns: str = "") -> None:
    connection.execute(
        text(f"""
        CREATE TABLE {TABLE} (
            id INTEGER PRIMARY KEY, source VARCHAR(32), recorded_at DATETIME,
            symbol VARCHAR(64), last_price FLOAT, price_change_percent FLOAT,
            turnover_24h FLOAT{extra_columns}
        )
    """)
    )
    connection.execute(
        text(f"""
        INSERT INTO {TABLE}
            (source, recorded_at, symbol, last_price, price_change_percent, turnover_24h)
        VALUES ('kucoin_futures', '2026-12-16 10:00:00', 'XBTUSDTM', 43000, 1.5, 9e8)
    """)
    )


def _sample_columns(connection) -> set[str]:
    return {column["name"] for column in inspect(connection).get_columns(TABLE)}


def test_migration_adds_nullable_candle_and_open_interest_columns_and_replays(
    monkeypatch,
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_sample_table(connection)
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        migration.upgrade()

        assert set(migration.COLUMNS) <= _sample_columns(connection)
        # Existing samples have no 15m candle or open interest values yet.
        assert connection.execute(
            text(
                f"SELECT turnover_15m, candle_price_change, open_interest FROM {TABLE}"
            )
        ).one() == (None, None, None)


def test_migration_tolerates_partially_migrated_table(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_sample_table(connection, ", turnover_15m FLOAT")
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        migration.upgrade()

        assert set(migration.COLUMNS) <= _sample_columns(connection)


def test_downgrade_drops_columns_and_replays(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        _create_sample_table(connection)
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        migration.downgrade()
        migration.downgrade()

        assert not set(migration.COLUMNS) & _sample_columns(connection)
        assert "turnover_24h" in _sample_columns(connection)
