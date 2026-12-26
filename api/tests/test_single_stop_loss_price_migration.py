import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

from api.alembic.versions import d8a1f4c6b2e9_single_stop_loss_price as migration


@pytest.mark.parametrize("has_column", [False, True])
def test_single_stop_migration_keeps_armed_trails_and_replays(monkeypatch, has_column):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        column = ", trailing_stop_loss_price FLOAT NOT NULL" if has_column else ""
        connection.execute(
            text(
                "CREATE TABLE deal (id INTEGER PRIMARY KEY, opening_price FLOAT, "
                f"stop_loss_price FLOAT{column})"
            )
        )
        connection.execute(
            text("CREATE TABLE bot (deal_id INTEGER, position TEXT NOT NULL)")
        )
        # An armed long, an armed short, an unarmed long, then a long and a
        # short whose stop_loss_price is already tighter than the old trail.
        rows = [
            (1, 100, 98, 104),
            (2, 100, 103, 96),
            (3, 100, 98, 0),
            (4, 100, 106, 104),
            (5, 100, 94, 96),
        ]
        for deal_id, opening, stop, trail in rows:
            values = {"id": deal_id, "opening": opening, "stop": stop, "trail": trail}
            if not has_column:
                values["stop"] = trail or stop
            connection.execute(
                text(
                    "INSERT INTO deal VALUES (:id, :opening, :stop"
                    + (", :trail)" if has_column else ")")
                ),
                values,
            )
        connection.execute(
            text(
                "INSERT INTO bot VALUES (1, 'long'), (2, 'short'), (3, 'long'), "
                "(4, 'long'), (5, 'short')"
            )
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        stops = text("SELECT stop_loss_price FROM deal ORDER BY id")

        migration.upgrade()
        migration.upgrade()

        expected = [104, 96, 98, 106, 94]
        if not has_column:
            # Already migrated: the seeded values are the unified stops.
            expected = [104, 96, 98, 104, 96]
        assert connection.execute(stops).scalars().all() == expected
        # A new deal no longer has to supply the retired NOT NULL column.
        connection.execute(
            text(
                "INSERT INTO deal (id, opening_price, stop_loss_price) VALUES (6, 0, 0)"
            )
        )

        migration.downgrade()
        migration.downgrade()

        # The trail moves back and the emergency stop is left to be derived.
        restored = connection.execute(
            text(
                "SELECT stop_loss_price, trailing_stop_loss_price FROM deal ORDER BY id"
            )
        )
        assert [tuple(row) for row in restored] == [
            (0, 104),
            (0, 96),
            (98, 0),
            (0, expected[3]),
            (0, expected[4]),
            (0, 0),
        ]


def test_single_stop_downgrade_finishes_a_partial_backfill(monkeypatch):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        for statement in (
            "CREATE TABLE deal (id INTEGER PRIMARY KEY, opening_price FLOAT, "
            "stop_loss_price FLOAT, trailing_stop_loss_price FLOAT DEFAULT 0)",
            "CREATE TABLE bot (deal_id INTEGER, position TEXT NOT NULL)",
            # The column exists: 1 is restored, 2 and 3 still have the default.
            "INSERT INTO deal VALUES (1, 100, 98, 105), (2, 100, 104, 0), "
            "(3, 100, 96, 0)",
            "INSERT INTO bot VALUES (1, 'long'), (2, 'long'), (3, 'short')",
        ):
            connection.execute(text(statement))
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )

        migration.downgrade()

        rows = connection.execute(
            text(
                "SELECT stop_loss_price, trailing_stop_loss_price FROM deal ORDER BY id"
            )
        )
        assert [tuple(row) for row in rows] == [(98, 105), (0, 104), (0, 96)]
