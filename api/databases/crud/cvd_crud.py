from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Connection, Table, delete, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import RowMapping
from sqlmodel import Session

from api.databases.tables.cvd_table import CvdBucketTable, cvd_source

LOCK_ID = 731840217


def acquire_cvd_owner(connection: Connection) -> None:
    """Keep one collector per database on a dedicated physical connection."""
    if not connection.execute(
        text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}
    ).scalar_one():
        raise RuntimeError("Another CVD collector owns this database")
    connection.commit()


def load_cvd_checkpoint(
    connection: Connection, source: str, cutoff: int
) -> list[RowMapping]:
    buckets: Table = getattr(CvdBucketTable, "__table__")
    with connection.begin():
        return list(
            connection.execute(
                select(buckets).where(
                    buckets.c.source == source, buckets.c.minute >= cutoff
                )
            ).mappings()
        )


def save_cvd_checkpoint(
    connection: Connection, snapshot: list[dict], now: float
) -> None:
    """Replace totals atomically using the connection holding the ownership lock.

    Never reconnect an invalidated owner: restart collection and restore its
    saved totals instead. Absolute replacement makes ambiguous commits safe to
    retry without counting executions twice. Refresh the current minute's
    heartbeat on every checkpoint, but only rewrite older buckets when their
    values, coverage or finalization change.
    """
    if connection.invalidated:
        raise RuntimeError("CVD database owner connection lost")
    buckets: Table = getattr(CvdBucketTable, "__table__")
    keys = [column.name for column in buckets.primary_key]
    with connection.begin():
        for offset in range(0, len(snapshot), 500):
            statement = insert(buckets).values(snapshot[offset : offset + 500])
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=keys,
                    set_={
                        column.name: statement.excluded[column.name]
                        for column in buckets.columns
                        if column.name not in keys
                    },
                    where=or_(
                        buckets.c.minute == int(now) // 60 * 60,
                        *(
                            column.is_distinct_from(statement.excluded[column.name])
                            for column in buckets.columns
                            if column.name not in {*keys, "updated_at"}
                        ),
                    ),
                )
            )
        connection.execute(
            delete(buckets).where(buckets.c.minute < int(now) // 60 * 60 - 7 * 86400)
        )


def query_cvd_symbol(
    session: Session, symbol: str, limit: int, now: float
) -> dict[str, Any]:
    """One symbol's stored UTC minutes, independent of other markets' coverage."""
    source = cvd_source(symbol)
    buckets: Table = getattr(CvdBucketTable, "__table__")
    end = int(now) // 60 * 60
    start = end - (limit - 1) * 60
    statement = select(buckets).where(
        buckets.c.source == source, buckets.c.symbol == symbol
    )
    rows = {
        row["minute"]: row
        for row in session.execute(
            statement.where(buckets.c.minute >= start, buckets.c.minute <= end)
        )
        .mappings()
        .all()
    }
    latest = (
        session.execute(statement.order_by(buckets.c.minute.desc()).limit(1))
        .mappings()
        .first()
    )
    updated_at = latest["updated_at"] if latest else None
    if updated_at is not None and updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    points = []
    cumulative = 0.0
    previous_multiplier = None
    interrupted = False
    for timestamp in range(start, end + 1, 60):
        row = rows.get(timestamp)
        complete = bool(row and row["covered"] and row["finalized"])
        changed = bool(
            row
            and previous_multiplier is not None
            and previous_multiplier != row["multiplier"]
        )
        if row:
            previous_multiplier = row["multiplier"]
        buy, sell = (float(row["buy"]), float(row["sell"])) if row else (0.0, 0.0)
        cumulative += buy - sell
        interrupted = interrupted or not complete or changed
        points.append(
            {
                "timestamp": datetime.fromtimestamp(timestamp, timezone.utc),
                "buy": buy if row else None,
                "sell": sell if row else None,
                "cvd": cumulative if row else None,
                "expected_symbols": 1 if row else None,
                "covered_symbols": int(row["covered"]) if row else 0,
                "observed_minutes": 1 if row else 0,
                "complete": complete,
                "gap": not complete,
                "current": timestamp == end,
                "universe_changed": changed,
            }
        )
    return {
        "source": source,
        "symbol": symbol,
        "data": points if rows else [],
        "reset_at": datetime.fromtimestamp(start, timezone.utc),
        "updated_at": updated_at,
        "stale": updated_at is None or now - updated_at.timestamp() > 90,
        "partial": interrupted,
    }
