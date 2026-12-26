import importlib

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

migration = importlib.import_module(
    "api.alembic.versions.e7b3c9a1f5d2_drop_redundant_inquiry_id_index"
)


@pytest.mark.parametrize("has_extras", [True, False])
def test_only_the_primary_key_stays_on_the_inquiry_id(monkeypatch, has_extras):
    with create_engine("sqlite://").begin() as connection:
        unique = ", CONSTRAINT uq_inquirytable_id UNIQUE (id)" if has_extras else ""
        connection.execute(
            text(f"CREATE TABLE inquirytable (id TEXT PRIMARY KEY{unique})")
        )
        connection.execute(text("INSERT INTO inquirytable VALUES ('kept')"))
        if has_extras:
            connection.execute(
                text("CREATE INDEX ix_inquirytable_id ON inquirytable (id)")
            )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        migration.upgrade()
        migration.downgrade()

        inspector = inspect(connection)
        assert inspector.get_indexes("inquirytable") == []
        assert inspector.get_unique_constraints("inquirytable") == []
        assert inspector.get_pk_constraint("inquirytable")["constrained_columns"] == [
            "id"
        ]
        rows = connection.execute(text("SELECT id FROM inquirytable")).scalars()
        assert rows.all() == ["kept"]
