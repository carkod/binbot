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
# Open interest now, 15m, 30m, 1h and 2h before.
OPEN_INTEREST_LAGS = (0, 1, 2, 4, 8)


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
) -> dict[str, float] | None:
    """Open-interest growth over 15m and 1h, minus the growth over the equal
    window before it, in percentage points."""
    values = [
        value
        for lag in OPEN_INTEREST_LAGS
        if (value := open_interest.get(latest - lag * INTERVAL)) is not None
    ]
    if len(values) != len(OPEN_INTEREST_LAGS) or min(values) <= 0:
        return None
    current, previous_15m, before_15m, previous_1h, before_1h = values
    growth_15m = (current / previous_15m - 1) * 100
    growth_1h = (current / previous_1h - 1) * 100
    return {
        "open_interest": current,
        "oi_growth_15m": growth_15m,
        "oi_acceleration_15m": growth_15m - (previous_15m / before_15m - 1) * 100,
        "oi_growth_1h": growth_1h,
        "oi_acceleration_1h": growth_1h - (previous_1h / before_1h - 1) * 100,
    }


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
        if turnover is None and interest is None:
            continue
        symbols.append(
            {
                "symbol": symbol,
                "candle_price_change": price_changes.get(symbol, {}).get(latest),
                **(turnover or {}),
                **(interest or {}),
            }
        )
    return {"as_of": latest, "symbols": symbols}
