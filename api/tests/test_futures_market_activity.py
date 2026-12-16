from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pybinbot import OpenInterestHistoryPoint
from requests import HTTPError, Response
from sqlmodel import Session, delete

from api.databases.crud.futures_market_activity_crud import (
    query_futures_market_activity,
)
from api.databases.tables.futures_price_sample_table import FuturesPriceSampleTable
from api.exchange_apis.kucoin.futures import market_activity
from tests import conftest

INTERVAL = timedelta(minutes=15)
BOUNDARY = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
BOUNDARY_MS = int(BOUNDARY.timestamp() * 1000)
CANDLE_OPEN_MS = BOUNDARY_MS - 15 * 60_000


def _rate_limit() -> HTTPError:
    response = Response()
    response.status_code = 429
    return HTTPError(response=response)


@pytest.fixture
def kucoin(monkeypatch):
    """Fake KuCoin: the candle that closed at the boundary and the OI there."""
    calls: list[tuple[str, str]] = []
    candle_errors: dict[str, Exception] = {}
    oi_errors: dict[str, Exception] = {}

    def candles(symbol, minutes, count, now_ms):
        calls.append(("candle", symbol))
        if symbol in candle_errors:
            raise candle_errors[symbol]
        # One closed 15m candle, read as of the boundary.
        assert (minutes, count, now_ms) == (15, 1, BOUNDARY_MS)
        return [[CANDLE_OPEN_MS, 100.0, 103.0, 99.0, 102.0, 10, 5000.0]]

    def open_interest(symbol, interval, page_size, start_at, end_at):
        calls.append(("oi", symbol))
        if symbol in oi_errors:
            raise oi_errors[symbol]
        assert (interval, start_at, end_at) == ("15min", BOUNDARY_MS, BOUNDARY_MS)
        return [OpenInterestHistoryPoint(timestamp=BOUNDARY_MS, open_interest=7000)]

    monkeypatch.setattr(market_activity, "sleep", lambda seconds: None)
    api = SimpleNamespace(
        get_completed_klines=candles, get_open_interest_history=open_interest
    )
    return SimpleNamespace(
        api=api, calls=calls, candle_errors=candle_errors, oi_errors=oi_errors
    )


def test_scan_stores_the_candle_that_closed_at_the_boundary_and_oi_there(kucoin):
    activity = market_activity.closed_candle_activity(
        kucoin.api, ["XBTUSDTM"], BOUNDARY_MS
    )

    assert activity == {
        "XBTUSDTM": {
            "turnover_15m": 5000.0,
            "candle_price_change": pytest.approx(2.0),
            "open_interest": 7000.0,
        }
    }


def test_scan_keeps_open_interest_when_the_candle_request_fails(kucoin):
    kucoin.candle_errors["XBTUSDTM"] = ValueError("KuCoin rejected")

    activity = market_activity.closed_candle_activity(
        kucoin.api, ["XBTUSDTM", "ETHUSDTM"], BOUNDARY_MS
    )

    assert activity["XBTUSDTM"] == {"open_interest": 7000.0}
    assert activity["ETHUSDTM"]["turnover_15m"] == 5000.0


def test_scan_stops_at_a_rate_limit_and_keeps_what_was_read(kucoin):
    kucoin.oi_errors["ETHUSDTM"] = _rate_limit()

    activity = market_activity.closed_candle_activity(
        kucoin.api, ["XBTUSDTM", "ETHUSDTM", "SOLUSDTM"], BOUNDARY_MS
    )

    assert set(activity) == {"XBTUSDTM", "ETHUSDTM"}
    assert "open_interest" not in activity["ETHUSDTM"]
    assert ("candle", "SOLUSDTM") not in kucoin.calls


def _session() -> Session:
    assert conftest._test_engine is not None
    return Session(conftest._test_engine, expire_on_commit=False)


@pytest.fixture
def samples():
    with _session() as session:
        session.execute(delete(FuturesPriceSampleTable))
        session.commit()
        yield session
        session.execute(delete(FuturesPriceSampleTable))
        session.commit()


def _sample(symbol: str, lag: int, **activity) -> FuturesPriceSampleTable:
    """A breadth cron row, written one minute after the boundary `lag` buckets back."""
    return FuturesPriceSampleTable(
        source="kucoin_futures",
        recorded_at=BOUNDARY - lag * INTERVAL + timedelta(minutes=1),
        symbol=symbol,
        last_price=1.0,
        price_change_percent=0.0,
        turnover_24h=1.0,
        **activity,
    )


def _full_day(symbol: str, latest_turnover: float) -> list[FuturesPriceSampleTable]:
    return [
        _sample(
            symbol,
            lag,
            turnover_15m=latest_turnover if lag == 0 else 100.0,
            candle_price_change=-1.5 if lag == 0 else 0.0,
        )
        for lag in range(97)
    ]


def test_relative_turnover_divides_the_latest_candle_by_the_24h_baseline(samples):
    samples.add_all(_full_day("XBTUSDTM", latest_turnover=300.0))
    # A top-gainers row at the boundary has no candle values and is ignored.
    samples.add(
        FuturesPriceSampleTable(
            source="kucoin_futures",
            recorded_at=BOUNDARY,
            symbol="XBTUSDTM",
            last_price=1.0,
            price_change_percent=0.0,
            turnover_24h=1.0,
        )
    )
    samples.commit()

    result = query_futures_market_activity(samples)

    assert result["as_of"] == BOUNDARY
    [entry] = result["symbols"]
    assert entry["symbol"] == "XBTUSDTM"
    assert entry["turnover_15m"] == 300.0
    assert entry["turnover_baseline"] == pytest.approx(100.0)
    assert entry["relative_turnover"] == pytest.approx(3.0)
    assert entry["candle_price_change"] == -1.5
    assert "oi_acceleration_15m" not in entry


def test_relative_turnover_needs_every_candle_of_the_baseline(samples):
    day = _full_day("XBTUSDTM", latest_turnover=300.0)
    samples.add_all(day[:50] + day[51:])
    samples.commit()

    assert query_futures_market_activity(samples)["symbols"] == []


def test_open_interest_acceleration_compares_equal_consecutive_windows(samples):
    # OI at the boundary and 15m, 30m, 1h and 2h before.
    for lag, interest in ((0, 1100.0), (1, 1000.0), (2, 980.0), (4, 900.0), (8, 880.0)):
        samples.add(_sample("ETHUSDTM", lag, open_interest=interest))
    samples.commit()

    [entry] = query_futures_market_activity(samples)["symbols"]

    assert entry["open_interest"] == 1100.0
    assert entry["oi_growth_15m"] == pytest.approx(10.0)
    assert entry["oi_acceleration_15m"] == pytest.approx(10.0 - (1000 / 980 - 1) * 100)
    assert entry["oi_growth_1h"] == pytest.approx((1100 / 900 - 1) * 100)
    assert entry["oi_acceleration_1h"] == pytest.approx(
        (1100 / 900 - 1) * 100 - (900 / 880 - 1) * 100
    )
    assert "relative_turnover" not in entry


def test_a_gap_in_the_hourly_history_keeps_the_15m_open_interest_metrics(samples):
    # Devin's example: 1,210 now, 1,100 15m ago, 1,000 30m ago; no 2h sample.
    for lag, interest in ((0, 1210.0), (1, 1100.0), (2, 1000.0), (4, 1100.0)):
        samples.add(_sample("ETHUSDTM", lag, open_interest=interest))
    samples.commit()

    [entry] = query_futures_market_activity(samples)["symbols"]

    assert entry["open_interest"] == 1210.0
    assert entry["oi_growth_15m"] == pytest.approx(10.0)
    assert entry["oi_acceleration_15m"] == pytest.approx(0.0)
    assert "oi_growth_1h" not in entry
    assert "oi_acceleration_1h" not in entry


def test_current_open_interest_alone_is_not_listed(samples):
    samples.add(_sample("ETHUSDTM", 0, open_interest=1210.0))
    samples.commit()

    assert query_futures_market_activity(samples)["symbols"] == []


def test_futures_market_activity_endpoint(client, samples):
    samples.add_all(_full_day("XBTUSDTM", latest_turnover=250.0))
    samples.commit()

    response = client.get("/charts/futures-market-activity")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["as_of"].startswith("2026-12-16T10:00:00")
    [entry] = data["symbols"]
    assert entry["relative_turnover"] == pytest.approx(2.5)
    assert entry["oi_acceleration_15m"] is None


def test_futures_market_activity_endpoint_is_empty_without_samples(client, samples):
    response = client.get("/charts/futures-market-activity")

    assert response.status_code == 200
    assert response.json()["data"] == {"as_of": None, "symbols": []}
