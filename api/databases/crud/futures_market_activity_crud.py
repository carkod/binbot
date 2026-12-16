"""Relative turnover and open-interest acceleration from stored 15m samples."""

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import or_, select as sa_select
from sqlmodel import Session, col, func, select

from api.databases.tables.futures_price_sample_table import FuturesPriceSampleTable

SOURCE = "kucoin_futures"
INTERVAL = timedelta(minutes=15)
# Compare the latest closed candle with the mean of the 96 before it (24h).
TURNOVER_BASELINE_BUCKETS = 96
# Each OI window compares now with one window before, and that window with
# the one before it: 15m uses now, 15m and 30m ago; 1h uses now, 1h and 2h ago.
OPEN_INTEREST_WINDOWS = {"15m": 1, "1h": 4}


def boundary(recorded_at: datetime) -> datetime:
    """The 15m boundary at or before a sample; the sample describes the candle
    that closed there."""
    utc = (
        recorded_at.replace(tzinfo=timezone.utc)
        if recorded_at.tzinfo is None
        else recorded_at.astimezone(timezone.utc)
    )
    seconds = int(INTERVAL.total_seconds())
    return datetime.fromtimestamp(
        int(utc.timestamp()) // seconds * seconds, tz=timezone.utc
    )


def relative_turnover(
    turnovers: dict[datetime, float], latest: datetime
) -> dict[str, float] | None:
    """Latest candle turnover against its own 24h baseline. Every candle in the
    window must be stored, so a gap or a new listing gives no value."""
    window = [
        value
        for lag in range(TURNOVER_BASELINE_BUCKETS + 1)
        if (value := turnovers.get(latest - lag * INTERVAL)) is not None
    ]
    if len(window) != TURNOVER_BASELINE_BUCKETS + 1 or min(window) < 0:
        return None
    current, *previous = window
    baseline = sum(previous) / TURNOVER_BASELINE_BUCKETS
    if baseline <= 0:
        return None
    return {
        "turnover_15m": current,
        "turnover_baseline": baseline,
        "relative_turnover": current / baseline,
    }


def open_interest_acceleration(
    open_interest: dict[datetime, float], latest: datetime
) -> dict[str, float]:
    """
    Open-interest growth over 15m and 1h, minus the growth over the equal
    window before it, in percentage points. Each window needs only its own
    three samples, so a gap in the 1h history does not hide the 15m metrics.
    """
    result: dict[str, float] = {}
    current = open_interest.get(latest)
    if current is None or current <= 0:
        return result
    result["open_interest"] = current
    for window, buckets in OPEN_INTEREST_WINDOWS.items():
        previous = open_interest.get(latest - buckets * INTERVAL)
        before = open_interest.get(latest - 2 * buckets * INTERVAL)
        if previous is None or before is None or previous <= 0 or before <= 0:
            continue
        growth = (current / previous - 1) * 100
        result[f"oi_growth_{window}"] = growth
        result[f"oi_acceleration_{window}"] = growth - (previous / before - 1) * 100
    return result


def query_futures_market_activity(session: Session) -> dict[str, Any]:
    """
    Per-contract activity at the latest stored 15m boundary. A metric is null
    when its window has a gap.
    """
    has_activity = or_(
        col(FuturesPriceSampleTable.turnover_15m).is_not(None),
        col(FuturesPriceSampleTable.open_interest).is_not(None),
    )
    latest_recorded_at = session.exec(
        select(func.max(FuturesPriceSampleTable.recorded_at)).where(
            FuturesPriceSampleTable.source == SOURCE, has_activity
        )
    ).one()
    if latest_recorded_at is None:
        return {"as_of": None, "symbols": []}

    latest = boundary(latest_recorded_at)
    rows = session.execute(
        sa_select(
            col(FuturesPriceSampleTable.symbol),
            col(FuturesPriceSampleTable.recorded_at),
            col(FuturesPriceSampleTable.turnover_15m),
            col(FuturesPriceSampleTable.candle_price_change),
            col(FuturesPriceSampleTable.open_interest),
        )
        .where(
            col(FuturesPriceSampleTable.source) == SOURCE,
            has_activity,
            col(FuturesPriceSampleTable.recorded_at)
            >= latest - TURNOVER_BASELINE_BUCKETS * INTERVAL,
        )
        # A later sample in the same bucket replaces an earlier one.
        .order_by(col(FuturesPriceSampleTable.recorded_at))
    ).all()

    turnovers: dict[str, dict[datetime, float]] = {}
    price_changes: dict[str, dict[datetime, float]] = {}
    open_interest: dict[str, dict[datetime, float]] = {}
    for symbol, recorded_at, turnover, price_change, interest in rows:
        bucket = boundary(recorded_at)
        if turnover is not None:
            turnovers.setdefault(symbol, {})[bucket] = turnover
        if price_change is not None:
            price_changes.setdefault(symbol, {})[bucket] = price_change
        if interest is not None:
            open_interest.setdefault(symbol, {})[bucket] = interest

    symbols = []
    for symbol in sorted(turnovers.keys() | open_interest.keys()):
        turnover = relative_turnover(turnovers.get(symbol, {}), latest)
        interest = open_interest_acceleration(open_interest.get(symbol, {}), latest)
        # Current open interest alone ranks nothing.
        if turnover is None and set(interest) <= {"open_interest"}:
            continue
        symbols.append(
            {
                "symbol": symbol,
                "candle_price_change": price_changes.get(symbol, {}).get(latest),
                **(turnover or {}),
                **interest,
            }
        )
    return {"as_of": latest, "symbols": symbols}
