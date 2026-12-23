import os
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import d71e4bc3a905_add_okx_symbol_exchange as migration


@pytest.mark.parametrize("already_migrated", [False, True])
def test_okx_symbol_migration_replays_on_postgres(monkeypatch, already_migrated):
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set TEST_POSTGRES_URL to test the symbol exchange enum migration")
    engine = create_engine(url)
    schema = f"okx_symbols_{uuid4().hex}"
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            try:
                conn.execute(text(f'SET search_path TO "{schema}"'))
                labels = "'KUCOIN', 'BINANCE'"
                columns = "exchange_id exchange_id_enum"
                if already_migrated:
                    labels += ", 'OKX'"
                    columns += ", instrument_id VARCHAR, min_size FLOAT"
                conn.execute(text(f"CREATE TYPE exchange_id_enum AS ENUM ({labels})"))
                conn.execute(text(f"CREATE TABLE symbol_exchange ({columns})"))
                conn.execute(
                    text("INSERT INTO symbol_exchange (exchange_id) VALUES ('KUCOIN')")
                )
                monkeypatch.setattr(
                    migration, "op", Operations(MigrationContext.configure(conn))
                )

                migration.upgrade()
                migration.upgrade()

                assert {
                    col["name"] for col in inspect(conn).get_columns("symbol_exchange")
                } == {"exchange_id", "instrument_id", "min_size"}
                conn.execute(
                    text("INSERT INTO symbol_exchange VALUES ('OKX', 'SOL-USDT', 0.1)")
                )
                assert conn.execute(
                    text(
                        "SELECT exchange_id::text FROM symbol_exchange ORDER BY exchange_id"
                    )
                ).scalars().all() == ["KUCOIN", "OKX"]
            finally:
                conn.execute(text("SET search_path TO public"))
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        engine.dispose()
