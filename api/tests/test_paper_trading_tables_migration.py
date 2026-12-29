"""The paper trading migration replays on any partly migrated schema, never
touches live rows, and builds the tables that the models describe."""

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import (
    CheckConstraint,
    Column,
    Float,
    ForeignKeyConstraint,
    create_engine,
    inspect,
    text,
)
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

import api.databases.tables  # noqa: F401
from api.alembic.versions import c2ee8ad05a34_add_paper_trading_tables as migration

PAPER_TABLES = ("paper_deal", "paper_bot", "paper_order", "paper_autotrade")


def live_schema(connection, *, settings: bool) -> None:
    connection.execute(text("CREATE TABLE deal (id TEXT PRIMARY KEY)"))
    connection.execute(
        text("CREATE TABLE bot (id TEXT PRIMARY KEY, deal_id TEXT REFERENCES deal(id))")
    )
    connection.execute(
        text(
            "CREATE TABLE autotrade (id VARCHAR PRIMARY KEY, autotrade BOOLEAN, "
            "base_order_size FLOAT, max_active_autotrade_bots INTEGER, "
            "stop_loss FLOAT, fiat VARCHAR, exchange_id VARCHAR, "
            "candlestick_interval VARCHAR)"
        )
    )
    connection.execute(text("INSERT INTO deal VALUES ('live-deal')"))
    connection.execute(text("INSERT INTO bot VALUES ('live-bot', 'live-deal')"))
    if settings:
        connection.execute(
            text(
                "INSERT INTO autotrade VALUES ('autotrade_settings', 1, 50, 4, 3.5, "
                "'USDT', 'KUCOIN', 'fifteen_minutes')"
            )
        )


def bind(connection, monkeypatch) -> None:
    monkeypatch.setattr(
        migration, "op", Operations(MigrationContext.configure(connection))
    )


def paper_settings(connection) -> dict:
    row = connection.execute(
        text(
            "SELECT id, autotrade, base_order_size, max_active_autotrade_bots, "
            "stop_loss, fiat, exchange_id, enable_grid_ladders "
            "FROM paper_autotrade"
        )
    ).one()
    return dict(row._mapping)


def test_upgrade_copies_live_settings_onto_hyperliquid_and_replays(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        live_schema(connection, settings=True)

        bind(connection, monkeypatch)
        migration.upgrade()
        migration.upgrade()

        assert paper_settings(connection) == {
            "id": "autotrade_settings",
            "autotrade": False,
            "base_order_size": 50.0,
            "max_active_autotrade_bots": 4,
            "stop_loss": 3.5,
            "fiat": "USDC",
            "exchange_id": "HYPERLIQUID",
            "enable_grid_ladders": False,
        }
        # The live rows are left as they were.
        assert connection.execute(text("SELECT * FROM bot")).all() == [
            ("live-bot", "live-deal")
        ]
        assert connection.execute(
            text("SELECT fiat, exchange_id, autotrade FROM autotrade")
        ).one() == ("USDT", "KUCOIN", 1)


def test_upgrade_on_a_fresh_database_seeds_default_paper_settings(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        bind(connection, monkeypatch)
        migration.upgrade()

        settings = paper_settings(connection)
        assert settings["exchange_id"] == "HYPERLIQUID"
        assert settings["fiat"] == "USDC"
        assert settings["base_order_size"] == 15
        assert settings["max_active_autotrade_bots"] == 1
        assert settings["autotrade"] == 0


def test_partially_migrated_schema_gets_only_what_is_missing(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        live_schema(connection, settings=True)
        bind(connection, monkeypatch)
        # A schema that has paper_deal and paper_autotrade, with an edited
        # settings row, but no paper_bot, paper_order or indexes.
        migration.op.create_table("paper_deal", *migration.paper_deal_table())
        migration.op.create_table("paper_autotrade", *migration.paper_autotrade_table())
        migration.seed_paper_settings(connection)
        connection.execute(
            text("UPDATE paper_autotrade SET max_active_autotrade_bots = 9")
        )

        migration.upgrade()
        migration.upgrade()

        assert all(inspect(connection).has_table(table) for table in PAPER_TABLES)
        assert paper_settings(connection)["max_active_autotrade_bots"] == 9
        assert connection.execute(
            text("SELECT count(*) FROM paper_autotrade")
        ).one() == (1,)
        indexes = {
            index["name"]
            for table in PAPER_TABLES
            for index in inspect(connection).get_indexes(table)
        }
        assert indexes == {name for name, *_ in migration.INDEXES}


def assert_paper_tables_complete(connection) -> None:
    inspector = inspect(connection)
    for table in PAPER_TABLES:
        model = SQLModel.metadata.tables[table]
        assert {
            column["name"]: column["nullable"]
            for column in inspector.get_columns(table)
        } == {column.name: column.nullable for column in model.columns}, table
        assert {
            (key["constrained_columns"][0], key["referred_table"])
            for key in inspector.get_foreign_keys(table)
        } == {(key.parent.name, key.column.table.name) for key in model.foreign_keys}, (
            table
        )


def incomplete(items, *, without: str | None = None) -> list:
    """A table declaration without its foreign keys and one column."""
    return [
        item
        for item in items
        if not isinstance(item, ForeignKeyConstraint)
        and not (isinstance(item, Column) and item.name == without)
    ]


@pytest.mark.parametrize("funding", ["missing", "nullable"])
def test_incomplete_paper_tables_are_repaired_and_keep_their_rows(monkeypatch, funding):
    with create_engine("sqlite://").begin() as connection:
        bind(connection, monkeypatch)
        deal = incomplete(migration.paper_deal_table(), without="total_funding")
        if funding == "nullable":
            deal.append(Column("total_funding", Float(), nullable=True))
        migration.op.create_table("paper_deal", *deal)
        migration.op.create_table(
            "paper_bot", *incomplete(migration.paper_bot_table(), without="deal_id")
        )
        migration.op.create_table(
            "paper_order", *incomplete(migration.paper_order_table())
        )
        migration.op.create_table(
            "paper_autotrade",
            *incomplete(migration.paper_autotrade_table(), without="autoswitch"),
        )
        connection.execute(
            text(
                "INSERT INTO paper_deal (id, recovery_cancelled, current_price, "
                "take_profit_price, trailing_profit_price, stop_loss_price, "
                "opening_price, opening_qty, closing_price, closing_qty) "
                "VALUES ('kept', 0, 0, 0, 0, 0, 7, 1, 0, 0)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO paper_autotrade (id, autotrade, updated_at, "
                "base_order_size, trailing, trailing_deviation, trailing_profit, "
                "stop_loss, take_profit, fiat, max_request, telegram_signals, "
                "max_active_autotrade_bots, grid_allocation_pct, "
                "grid_cash_reserve_pct, grid_total_margin, grid_level_count, "
                "grid_max_active_ladders, max_margin_per_ladder_pct, "
                "enable_grid_ladders, exchange_id) VALUES ('autotrade_settings', 0, "
                "0, 40, 0, 0, 0, 0, 0, 'USDC', 1, 0, 9, 0, 0, 0, 1, 1, 0, 0, "
                "'HYPERLIQUID')"
            )
        )

        migration.upgrade()
        migration.upgrade()

        assert_paper_tables_complete(connection)
        assert connection.execute(
            text("SELECT id, opening_price, total_funding FROM paper_deal")
        ).all() == [("kept", 7, 0)]
        assert connection.execute(
            text(
                "SELECT base_order_size, max_active_autotrade_bots, autoswitch "
                "FROM paper_autotrade"
            )
        ).all() == [(40, 9, 1)]


def test_paper_bot_without_its_leverage_check_gets_it(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        bind(connection, monkeypatch)
        migration.op.create_table("paper_deal", *migration.paper_deal_table())
        migration.op.create_table(
            "paper_bot",
            *(
                item
                for item in migration.paper_bot_table()
                if not isinstance(item, CheckConstraint)
            ),
        )
        connection.execute(
            text(
                "INSERT INTO paper_bot (id, futures_leverage, "
                "pair, exchange_id, fiat, quote_asset, fiat_order_size, cooldown, "
                "created_at, updated_at, entry_mode, entry_expires_at, mode, name, "
                "stop_loss, take_profit, trailing, trailing_deviation, trailing_profit) "
                "VALUES ('kept', 3, 'BTC', 'HYPERLIQUID', 'USDC', 'USDC', 10, 0, 0, 0, "
                "'immediate', 0, 'manual', 'paper', 0, 0, 0, 0, 0)"
            )
        )

        migration.upgrade()
        migration.upgrade()

        checks = inspect(connection).get_check_constraints("paper_bot")
        assert [check["name"] for check in checks] == [migration.LEVERAGE_CONSTRAINT]
        assert connection.execute(
            text("SELECT id, futures_leverage FROM paper_bot")
        ).all() == [("kept", 3)]
        with pytest.raises(IntegrityError):
            connection.execute(text("UPDATE paper_bot SET futures_leverage = 6"))


def test_migrated_tables_match_the_models(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        bind(connection, monkeypatch)
        migration.upgrade()

        for table in PAPER_TABLES:
            model = SQLModel.metadata.tables[table]
            migrated = {
                column["name"]: column["nullable"]
                for column in inspect(connection).get_columns(table)
            }
            assert migrated == {
                column.name: column.nullable for column in model.columns
            }, table
            migrated_indexes = {
                (index["name"], bool(index["unique"]))
                for index in inspect(connection).get_indexes(table)
            }
            assert migrated_indexes == {
                (index.name, bool(index.unique)) for index in model.indexes
            }, table


def test_downgrade_drops_only_the_paper_tables_and_replays(monkeypatch):
    with create_engine("sqlite://").begin() as connection:
        live_schema(connection, settings=True)
        bind(connection, monkeypatch)
        migration.upgrade()

        migration.downgrade()
        migration.downgrade()

        assert not any(inspect(connection).has_table(table) for table in PAPER_TABLES)
        assert connection.execute(text("SELECT id FROM bot")).all() == [("live-bot",)]


@pytest.mark.parametrize("already_migrated", [False, True])
def test_paper_tables_reuse_the_live_enum_types_on_postgres(
    monkeypatch, already_migrated
):
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set TEST_POSTGRES_URL to run PostgreSQL enum migration tests")
    engine = create_engine(url)
    schema = f"paper_tables_{uuid4().hex}"
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            try:
                conn.execute(text(f'SET search_path TO "{schema}"'))
                # The live tables made these types already.
                conn.execute(
                    text(
                        "CREATE TYPE exchange_id_enum AS ENUM "
                        "('KUCOIN', 'BINANCE', 'OKX', 'HYPERLIQUID')"
                    )
                )
                conn.execute(
                    text(
                        "CREATE TYPE status AS ENUM ('all', 'inactive', 'pending', "
                        "'active', 'completed', 'error', 'closed')"
                    )
                )
                bind(conn, monkeypatch)
                migration.upgrade()
                if already_migrated:
                    migration.upgrade()

                types = (
                    conn.execute(
                        text(
                            "SELECT t.typname FROM pg_type t JOIN pg_namespace n "
                            "ON n.oid = t.typnamespace WHERE n.nspname = :schema "
                            "AND t.typtype = 'e' ORDER BY t.typname"
                        ),
                        {"schema": schema},
                    )
                    .scalars()
                    .all()
                )
                assert types == sorted(
                    str(enum_type.name) for enum_type in migration.ENUM_TYPES
                )
                assert conn.execute(
                    text("SELECT exchange_id::text, fiat FROM paper_autotrade")
                ).one() == ("HYPERLIQUID", "USDC")
            finally:
                conn.execute(text("SET search_path TO public"))
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        engine.dispose()


def alembic(env: dict[str, str], *command: str) -> None:
    """Run the Alembic command line, so env.py runs the revisions."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *command],
        cwd=Path(__file__).parents[2],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-3000:]


def test_one_upgrade_run_adds_hyperliquid_and_seeds_paper_settings_on_postgres():
    """The runner puts the revisions in one transaction, and PostgreSQL rejects
    an enum label that is not committed yet."""
    url = os.getenv("TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set TEST_POSTGRES_URL to run PostgreSQL enum migration tests")
    server = create_engine(url, isolation_level="AUTOCOMMIT")
    database = f"paper_upgrade_{uuid4().hex}"
    with server.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database}"'))
    target = make_url(url).set(database=database)
    env = {
        **os.environ,
        "POSTGRES_USER": target.username or "postgres",
        "POSTGRES_PASSWORD": target.password or "postgres",
        "POSTGRES_HOSTNAME": target.host or "localhost",
        "POSTGRES_PORT": str(target.port or 5432),
        "POSTGRES_DB": database,
    }
    engine = create_engine(target)
    try:
        # The revision before the exchangeid enum gets HYPERLIQUID.
        alembic(env, "upgrade", "b1e4d7a9c2f5")
        alembic(env, "upgrade", "head")
        with engine.begin() as connection:
            assert connection.execute(
                text("SELECT exchange_id::text FROM paper_autotrade")
            ).one() == ("HYPERLIQUID",)

            # A replay over an incomplete table, through the same runner.
            connection.execute(text("ALTER TABLE paper_deal DROP total_funding"))
            # Neither parent keeps a unique id for its foreign key.
            for statement in (
                "ALTER TABLE paper_order DROP CONSTRAINT paper_order_bot_id_fkey",
                "ALTER TABLE paper_bot DROP CONSTRAINT paper_bot_deal_id_fkey",
                "DROP INDEX ix_paper_deal_id",
                "ALTER TABLE paper_deal DROP CONSTRAINT paper_deal_pkey",
                "DROP INDEX ix_paper_bot_id",
                "ALTER TABLE paper_bot DROP CONSTRAINT paper_bot_pkey",
            ):
                connection.execute(text(statement))
        alembic(env, "stamp", "a4c8e2f6b1d9")
        alembic(env, "upgrade", "head")
        with engine.connect() as connection:
            assert_paper_tables_complete(connection)
    finally:
        engine.dispose()
        with server.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database}" WITH (FORCE)'))
        server.dispose()
