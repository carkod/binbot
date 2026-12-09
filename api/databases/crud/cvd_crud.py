from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Table, select
from sqlmodel import Session

from api.databases.tables.cvd_table import SOURCE, CvdBucketTable


def query_cvd_symbol(
    session: Session, symbol: str, limit: int, now: float
) -> dict[str, Any]:
    """One symbol's stored UTC minutes, independent of other markets' coverage."""
    buckets: Table = getattr(CvdBucketTable, "__table__")
    end = int(now) // 60 * 60
    start = end - (limit - 1) * 60
    statement = select(buckets).where(
        buckets.c.source == SOURCE, buckets.c.symbol == symbol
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
        "source": SOURCE,
        "symbol": symbol,
        "data": points if rows else [],
        "reset_at": datetime.fromtimestamp(start, timezone.utc),
        "updated_at": updated_at,
        "stale": updated_at is None or now - updated_at.timestamp() > 90,
        "partial": interrupted,
    }
