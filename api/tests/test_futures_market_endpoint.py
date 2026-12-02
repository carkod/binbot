"""Production market snapshots read by binquant's local entry and exit skills."""

from time import time
from unittest.mock import Mock
from concurrent.futures import Future, ThreadPoolExecutor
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


@pytest.mark.parametrize("fails", [False, True])
def test_overlapping_slow_reads_share_one_result_including_failures(monkeypatch, fails):
    started, joined, release = Event(), Event(), Event()
    clock = [1000.0]
    failure = [fails]

    class JoinedFuture(Future[MarketObservation]):
        def result(self, timeout: float | None = None) -> MarketObservation:
            joined.set()
            return super().result(timeout=timeout if timeout is not None else 5)

    def load(*_args):
        started.set()
        assert release.wait(5)
        clock[0] = max(clock[0], 1003.0)
        return MarketObservation(
            observed_at=clock[0],
            error="Timeout" if failure[0] else None,
            data={"price": 100},
        )

    fetch = Mock(side_effect=load)
    monkeypatch.setattr(production_market, "Future", JoinedFuture)
    monkeypatch.setattr(production_market, "time", lambda: clock[0])
    monkeypatch.setattr(production_market, "observe_market_source", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            production_market.cached_market_source, "XBTUSDTM", "book", 1_000_000
        )
        assert started.wait(5)
        second = pool.submit(
            production_market.cached_market_source, "XBTUSDTM", "book", 1_000_000
        )
        try:
            assert joined.wait(5)
        finally:
            release.set()
        first_result, second_result = first.result(), second.result()
    assert first_result == second_result
    assert first_result.error == ("Timeout" if fails else None)
    assert fetch.call_count == 1

    failure[0] = False
    clock[0] = 1004
    assert (
        production_market.cached_market_source("XBTUSDTM", "book", 1_004_000).error
        is None
    )
    assert fetch.call_count == (2 if fails else 1)
    if not fails:
        clock[0] = 1005
        assert (
            production_market.cached_market_source(
                "XBTUSDTM", "book", 1_005_000
            ).observed_at
            == 1005
        )
        assert fetch.call_count == 2


def test_new_candle_window_does_not_join_an_old_window_fetch(monkeypatch):
    old_started, new_started, release_old = Event(), Event(), Event()
    clock = [1799.0]

    def load(_symbol, _source, now_ms):
        if now_ms < 1_800_000:
            old_started.set()
            assert release_old.wait(5)
        else:
            new_started.set()
        return MarketObservation(observed_at=clock[0], data=[now_ms])

    fetch = Mock(side_effect=load)
    monkeypatch.setattr(production_market, "time", lambda: clock[0])
    monkeypatch.setattr(production_market, "observe_market_source", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(
            production_market.cached_market_source, "XBTUSDTM", "candles_15", 1_799_000
        )
        assert old_started.wait(5)
        clock[0] = 1800
        new = pool.submit(
            production_market.cached_market_source, "XBTUSDTM", "candles_15", 1_800_000
        )
        try:
            assert new_started.wait(5)
            assert new.result().data == [1_800_000]
        finally:
            release_old.set()
        assert old.result().data == [1_799_000]
    assert production_market.cached_market_source(
        "XBTUSDTM", "candles_15", 1_800_000
    ).data == [1_800_000]
    assert fetch.call_count == 2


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
