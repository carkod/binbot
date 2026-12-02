"""Production market snapshots read by binquant's local entry and exit skills."""

from time import time
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pybinbot import FuturesMarketSnapshot, MarketObservation

from api.charts.routes import charts_blueprint
from api.exchange_apis.kucoin.futures import market_context as production_market


@pytest.fixture(autouse=True)
def empty_market_cache():
    production_market._sources.clear()
    yield
    production_market._sources.clear()


def test_market_sources_reuse_data_without_refreshing_its_observation_time(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(production_market, "time", lambda: clock[0])
    load = Mock(
        side_effect=lambda *_: MarketObservation(
            observed_at=clock[0], data={"price": 100}
        )
    )
    monkeypatch.setattr(production_market, "observe_market_source", load)
    first = production_market.cached_market_source("XBTUSDTM", "book", 1_000_000)
    first.data["price"] = 999
    clock[0] += 1
    reused = production_market.cached_market_source("XBTUSDTM", "book", 1_001_000)
    assert reused.data["price"] == 100
    assert reused.observed_at == 1000
    assert load.call_count == 1
    clock[0] += 1
    refreshed = production_market.cached_market_source("XBTUSDTM", "book", 1_002_000)
    assert refreshed.observed_at == 1002
    assert load.call_count == 2


def test_completed_candle_windows_refresh_at_the_next_boundary(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(production_market, "time", lambda: clock[0])
    load = Mock(side_effect=lambda *_: MarketObservation(observed_at=clock[0], data=[]))
    monkeypatch.setattr(production_market, "observe_market_source", load)
    production_market.cached_market_source("XBTUSDTM", "candles_15", 1_000_000)
    clock[0] = 1799
    assert (
        production_market.cached_market_source(
            "XBTUSDTM", "candles_15", 1_799_000
        ).observed_at
        == 1000
    )
    clock[0] = 1800
    assert (
        production_market.cached_market_source(
            "XBTUSDTM", "candles_15", 1_800_000
        ).observed_at
        == 1800
    )
    assert load.call_count == 2


def test_market_source_failures_are_retried_on_the_next_read(monkeypatch):
    load = Mock(
        side_effect=[
            MarketObservation(observed_at=time(), error="Timeout"),
            MarketObservation(observed_at=time(), data={}),
        ]
    )
    monkeypatch.setattr(production_market, "observe_market_source", load)
    now_ms = int(time() * 1000)
    assert (
        production_market.cached_market_source("XBTUSDTM", "contract", now_ms).error
        == "Timeout"
    )
    assert (
        production_market.cached_market_source("XBTUSDTM", "contract", now_ms).error
        is None
    )
    assert load.call_count == 2


def test_concurrent_requests_share_one_exchange_source_fetch(monkeypatch):
    started, release = Event(), Event()

    def load(*_args):
        started.set()
        assert release.wait(5)
        return MarketObservation(observed_at=time(), data={"price": 100})

    fetch = Mock(side_effect=load)
    monkeypatch.setattr(production_market, "observe_market_source", fetch)
    now_ms = int(time() * 1000)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            production_market.cached_market_source, "XBTUSDTM", "book", now_ms
        )
        assert started.wait(5)
        second = pool.submit(
            production_market.cached_market_source, "XBTUSDTM", "book", now_ms
        )
        release.set()
        assert first.result().observed_at == second.result().observed_at
    assert fetch.call_count == 1


def market_snapshot(now: float) -> FuturesMarketSnapshot:
    return FuturesMarketSnapshot(
        symbol="XBTUSDTM",
        captured_at=now,
        sources={
            "contract": MarketObservation(
                observed_at=now,
                data={"symbol": "XBTUSDTM", "multiplier": 0.01},
            ),
            "trades": MarketObservation(observed_at=now, error="Timeout"),
        },
    )


def test_production_candle_paging_keeps_latest_history_and_excludes_open_bars(
    monkeypatch,
):
    interval = 900_000
    now = 1000 * interval + 300_000
    requests = []

    def get(path, params):
        requests.append(params)
        return [
            [stamp, 100, 101, 99, 100, 1]
            for stamp in range(params["from"], params["to"] + 1, interval)
        ]

    monkeypatch.setattr(production_market, "public_market_data", get)
    result = production_market.completed_candles("XBTUSDTM", 15, 672, now)
    assert len(requests) == 4
    assert all(row["to"] - row["from"] <= 190 * interval for row in requests)
    assert len(result) == 672
    assert result[-1][0] == 999 * interval
    assert result[0][0] == (1000 - 672) * interval


def test_production_endpoint_requires_authentication():
    app = FastAPI()
    app.include_router(charts_blueprint, prefix="/charts")
    assert (
        TestClient(app).get("/charts/futures-market?symbol=XBTUSDTM").status_code == 401
    )


def test_authenticated_market_proxy_preserves_failures_and_disables_caching(
    client, monkeypatch
):
    fetch = Mock(return_value=market_snapshot(time()))
    monkeypatch.setattr("api.charts.routes.futures_market_snapshot", fetch)
    response = client.get("/charts/futures-market?symbol=xbtusdtm")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    fetch.assert_called_once_with("XBTUSDTM")
    assert response.json()["sources"]["trades"]["error"] == "Timeout"
    assert client.get("/charts/futures-market?symbol=../other").status_code == 422
