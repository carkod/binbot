import json
from copy import deepcopy
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from api.alembic.versions import e4a7c2d9f816_add_weekly_report_table as migration
from api.charts.routes import charts_blueprint
from api.databases.tables.weekly_report_table import WeeklyReportTable
from api.databases.utils import get_session

# The 6 December report from issue #1259, as the scheduled job posts it.
REPORT = json.loads((Path(__file__).parent / "fixtures/weekly_report.json").read_text())


@pytest.fixture
def client():
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    getattr(WeeklyReportTable, "__table__").create(engine)

    def session_override():
        with Session(engine) as session:
            yield session

    app = FastAPI()
    app.include_router(charts_blueprint, prefix="/charts")
    app.dependency_overrides[get_session] = session_override
    yield TestClient(app)
    engine.dispose()


def without_nulls(value):
    if isinstance(value, dict):
        return {k: without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [without_nulls(item) for item in value]
    return value


def report_for(report_date: str, **changes) -> dict:
    report = deepcopy(REPORT)
    report["report_date"] = report_date
    report.update(changes)
    return report


def test_posted_report_is_returned_unchanged_without_auth(client):
    created = client.post("/charts/weekly-report", json=REPORT)

    assert created.status_code == 200
    assert created.json()["error"] == 0
    response = client.get("/charts/weekly-report")
    assert response.status_code == 200
    data = response.json()["data"]
    assert {"id", "created_at", "updated_at"} <= data.keys()
    # Optional fields the report left out come back as null.
    assert data["assets"][1]["circulating_pct_of_max_supply"] is None
    stored = {
        key: value
        for key, value in without_nulls(data).items()
        if key not in {"id", "created_at", "updated_at"}
    }
    assert stored == REPORT


def test_get_without_date_returns_latest_report_and_with_date_that_report(client):
    client.post("/charts/weekly-report", json=report_for("2026-11-29"))
    client.post("/charts/weekly-report", json=report_for("2026-12-06"))

    latest = client.get("/charts/weekly-report").json()["data"]
    previous = client.get(
        "/charts/weekly-report", params={"report_date": "2026-11-29"}
    ).json()["data"]

    assert latest["report_date"] == "2026-12-06"
    assert previous["report_date"] == "2026-11-29"


def test_reposting_a_report_date_replaces_the_stored_report(client):
    client.post("/charts/weekly-report", json=REPORT)
    first = client.get("/charts/weekly-report").json()["data"]
    client.post(
        "/charts/weekly-report", json=report_for(REPORT["report_date"], notes=["v2"])
    )
    second = client.get("/charts/weekly-report").json()["data"]

    assert second["id"] == first["id"]
    assert second["created_at"] == first["created_at"]
    assert second["updated_at"] > first["updated_at"]
    assert second["notes"] == ["v2"]


def test_missing_report_returns_404(client):
    assert client.get("/charts/weekly-report").status_code == 404
    client.post("/charts/weekly-report", json=REPORT)
    response = client.get("/charts/weekly-report", params={"report_date": "2020-01-01"})
    assert response.status_code == 404


@pytest.mark.parametrize(
    "mutate",
    [
        lambda report: report.update(unexpected="field"),
        lambda report: report["assets"][0]["futures"].update(unexpected="field"),
        lambda report: report["assets"][0].pop("futures"),
        lambda report: report["assets"][0].update(holding_horizon_years=[3]),
        lambda report: report.update(report_date="6 December"),
    ],
    ids=["extra-field", "nested-extra-field", "missing-futures", "range", "date"],
)
def test_report_outside_the_agreed_shape_is_rejected(client, mutate):
    report = deepcopy(REPORT)
    mutate(report)

    assert client.post("/charts/weekly-report", json=report).status_code == 422
    assert client.get("/charts/weekly-report").status_code == 404


def columns(connection) -> set[str]:
    return {c["name"] for c in inspect(connection).get_columns(migration.TABLE)}


@pytest.mark.parametrize("partially_migrated", [False, True])
def test_weekly_report_migration_replays_on_new_and_partial_schemas(
    partially_migrated,
):
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        if partially_migrated:
            # SQLite cannot add a column whose default is now(), so the
            # partial schema already has the timestamps; Postgres can add them.
            connection.execute(
                text(
                    "CREATE TABLE weekly_report_table (id INTEGER PRIMARY KEY, "
                    "report_date DATE NOT NULL, created_at DATETIME NOT NULL, "
                    "updated_at DATETIME NOT NULL)"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO weekly_report_table VALUES "
                    "(1, '2026-11-29', '2026-11-29', '2026-11-29')"
                )
            )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()

            assert columns(connection) == set(
                getattr(WeeklyReportTable, "__table__").columns.keys()
            )
            assert any(
                index["name"] == migration.REPORT_DATE_INDEX and index["unique"]
                for index in inspect(connection).get_indexes(migration.TABLE)
            )
            if partially_migrated:
                assert connection.execute(
                    text("SELECT report_date, assets FROM weekly_report_table")
                ).one() == ("2026-11-29", "[]")

            migration.downgrade()
            migration.downgrade()
            assert not inspect(connection).has_table(migration.TABLE)
    engine.dispose()
