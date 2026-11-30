import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from api.alembic.versions import c6e2f8a9d410_drop_web3_candidates as migration


@pytest.mark.parametrize("state", ["populated", "partial_indexes", "already_dropped"])
def test_drop_web3_migration_replays_without_changing_other_data_or_revision_heads(
    monkeypatch, state
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE signals (id INTEGER PRIMARY KEY, symbol TEXT)")
        )
        connection.execute(text("INSERT INTO signals VALUES (1, 'XBTUSDTM')"))
        connection.execute(
            text("CREATE TABLE alembic_version (version_num TEXT PRIMARY KEY)")
        )
        connection.execute(
            text("INSERT INTO alembic_version VALUES ('branch_a'), ('branch_b')")
        )
        if state != "already_dropped":
            connection.execute(
                text("""
                CREATE TABLE web3_candidates (
                    id INTEGER PRIMARY KEY, source TEXT, project_name TEXT,
                    symbol TEXT, chain TEXT, status TEXT
                )
            """)
            )
            connection.execute(
                text("""
                INSERT INTO web3_candidates
                VALUES (1, 'kucoin_announcement', 'Retired project', 'OLD', NULL, 'discovered')
            """)
            )
            columns = (
                ("source", "symbol", "chain", "status")
                if state == "populated"
                else ("source",)
            )
            for column in columns:
                connection.execute(
                    text(
                        f"CREATE INDEX ix_web3_candidates_{column} ON web3_candidates ({column})"
                    )
                )

        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()
        migration.upgrade()

        assert set(inspect(connection).get_table_names()) == {
            "signals",
            "alembic_version",
        }
        assert connection.execute(text("SELECT * FROM signals")).all() == [
            (1, "XBTUSDTM")
        ]
        assert connection.execute(
            text("SELECT version_num FROM alembic_version ORDER BY version_num")
        ).scalars().all() == ["branch_a", "branch_b"]


def test_downgrade_restores_empty_schema_and_repairs_partial_indexes_on_replay(
    monkeypatch,
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.downgrade()
        migration.downgrade()
        assert (
            connection.execute(
                text("SELECT count(*) FROM web3_candidates")
            ).scalar_one()
            == 0
        )
        connection.execute(
            text("""
            INSERT INTO web3_candidates (id, source, project_name)
            VALUES (1, 'manual', 'New project')
        """)
        )
        connection.execute(text("DROP INDEX ix_web3_candidates_chain"))

        migration.downgrade()
        migration.downgrade()
        assert {
            index["name"] for index in inspect(connection).get_indexes(migration.TABLE)
        } == {
            f"ix_web3_candidates_{column}"
            for column in ("source", "symbol", "chain", "status")
        }
        row = connection.execute(
            text("""
            SELECT source, project_name, status, created_at, updated_at FROM web3_candidates
        """)
        ).one()
        assert row[:3] == ("manual", "New project", "discovered")
        assert row.created_at is not None
        assert row.updated_at is not None

        migration.upgrade()
        migration.downgrade()
        assert (
            connection.execute(
                text("SELECT count(*) FROM web3_candidates")
            ).scalar_one()
            == 0
        )
