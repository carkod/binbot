import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from api.alembic.versions import d5f1a7b3c9e2_add_paper_exchange_order as migration
from api.databases.tables.paper_exchange_order_table import PaperExchangeOrderTable


def test_paper_exchange_order_migration_replays_and_repairs_indexes(monkeypatch):
    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.upgrade()
        connection.execute(sa.text("DROP INDEX ix_paper_exchange_order_order_id"))
        migration.upgrade()

        inspector = sa.inspect(connection)
        table = PaperExchangeOrderTable.__tablename__
        assert {column["name"] for column in inspector.get_columns(table)} == set(
            PaperExchangeOrderTable.model_fields
        )
        assert {index["name"] for index in inspector.get_indexes(table)} == set(
            migration.INDEXES
        )
        migration.downgrade()
        migration.downgrade()
        assert not sa.inspect(connection).has_table(table)
