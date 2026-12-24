import os
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import d71e4bc3a905_add_okx_symbol_exchange as migration


@pytest.mark.parametrize("already_downgraded", [False, True])
def test_okx_downgrade_removes_links_the_previous_release_cannot_decode(
    monkeypatch, already_downgraded
):
    """A shared symbol keeps its KuCoin link; its OKX link is removed."""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        extra = "" if already_downgraded else ", instrument_id VARCHAR, min_size FLOAT"
        conn.execute(
            text(
                "CREATE TABLE symbol_exchange (id INTEGER PRIMARY KEY, "
                f"symbol_id VARCHAR, exchange_id VARCHAR{extra})"
            )
        )
        conn.execute(
            text(
                "INSERT INTO symbol_exchange (id, symbol_id, exchange_id) VALUES "
                "(1, 'SOLUSDT', 'KUCOIN'), (2, 'SOLUSDT', 'OKX')"
            )
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(conn))
        )

        migration.downgrade()
        migration.downgrade()

        assert {
            col["name"] for col in inspect(conn).get_columns("symbol_exchange")
        } == {"id", "symbol_id", "exchange_id"}
        assert conn.execute(
            text("SELECT symbol_id, exchange_id FROM symbol_exchange")
        ).all() == [("SOLUSDT", "KUCOIN")]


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


def test_okx_downgrade_runs_on_postgres_without_the_okx_label(monkeypatch):
    """A partly migrated schema has a new column but no OKX enum label."""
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
                conn.execute(
                    text("CREATE TYPE exchange_id_enum AS ENUM ('KUCOIN', 'BINANCE')")
                )
                conn.execute(
                    text(
                        "CREATE TABLE symbol_exchange "
                        "(exchange_id exchange_id_enum, instrument_id VARCHAR)"
                    )
                )
                conn.execute(
                    text("INSERT INTO symbol_exchange VALUES ('KUCOIN', 'SOL-USDT')")
                )
                monkeypatch.setattr(
                    migration, "op", Operations(MigrationContext.configure(conn))
                )

                migration.downgrade()
                migration.downgrade()

                assert {
                    col["name"] for col in inspect(conn).get_columns("symbol_exchange")
                } == {"exchange_id"}
                assert conn.execute(
                    text("SELECT exchange_id::text FROM symbol_exchange")
                ).scalars().all() == ["KUCOIN"]
            finally:
                conn.execute(text("SET search_path TO public"))
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        engine.dispose()
