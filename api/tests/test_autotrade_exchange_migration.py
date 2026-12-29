import importlib
import os
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

migration = importlib.import_module(
    "api.alembic.versions.c2f5e8b1d3a6_add_hyperliquid_autotrade_exchange"
)


def test_the_migration_changes_nothing_outside_postgres(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        migration.downgrade()


@pytest.mark.parametrize("already_migrated", [False, True])
def test_settings_can_store_hyperliquid_on_postgres(monkeypatch, already_migrated):
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set TEST_POSTGRES_URL to run PostgreSQL enum migration tests")
    schema = f"autotrade_exchange_{uuid4().hex}"
    engine = create_engine(url)
    with engine.connect() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            conn.execute(text(f'SET search_path TO "{schema}"'))
            values = "'KUCOIN', 'BINANCE'"
            if already_migrated:
                values += ", 'HYPERLIQUID'"
            conn.execute(text(f"CREATE TYPE exchangeid AS ENUM ({values})"))
            conn.execute(text("CREATE TABLE settings (exchange_id exchangeid)"))
            conn.execute(text("INSERT INTO settings VALUES ('KUCOIN')"))
            conn.commit()
            # As the runner does it: Alembic owns the transaction.
            context = MigrationContext.configure(conn)
            monkeypatch.setattr(migration, "op", Operations(context))
            with context.begin_transaction():
                migration.upgrade()
                migration.upgrade()
                conn.execute(text("UPDATE settings SET exchange_id = 'HYPERLIQUID'"))
            stored = conn.execute(text("SELECT exchange_id::text FROM settings"))
            assert stored.scalar_one() == "HYPERLIQUID"
        finally:
            conn.rollback()
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            conn.commit()
    engine.dispose()
