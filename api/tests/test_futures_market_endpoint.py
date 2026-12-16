"""Production market snapshots read by binquant's local entry and exit skills."""

from time import time
from unittest.mock import Mock
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pybinbot import FuturesMarketSnapshot, MarketObservation

from api.charts.btc_chop import CANDLE_COUNT
from api.charts.routes import charts_blueprint
from api.exchange_apis.kucoin.futures import market_context as production_market


@pytest.fixture(autouse=True)
def empty_market_cache():
    production_market._sources.clear()
    production_market._candle_history.clear()
    yield
    production_market._sources.clear()
    production_market._candle_history.clear()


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


@pytest.mark.parametrize("minutes", [3, 5, 15])
def test_completed_candle_windows_refresh_at_the_next_boundary(monkeypatch, minutes):
    interval = minutes * 60
    clock = [float(interval * 2 + 1)]
    initial = clock[0]
    source = f"candles_{minutes}"
    monkeypatch.setattr(production_market, "time", lambda: clock[0])
    load = Mock(side_effect=lambda *_: MarketObservation(observed_at=clock[0], data=[]))
    monkeypatch.setattr(production_market, "observe_market_source", load)
    production_market.cached_market_source("XBTUSDTM", source, int(clock[0] * 1000))
    clock[0] = interval * 3 - 1
    assert (
        production_market.cached_market_source(
            "XBTUSDTM", source, int(clock[0] * 1000)
        ).observed_at
        == initial
    )
    clock[0] = interval * 3
    assert (
        production_market.cached_market_source(
            "XBTUSDTM", source, int(clock[0] * 1000)
        ).observed_at
        == clock[0]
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


@pytest.mark.parametrize("minutes,count", [(3, 120), (5, 120), (15, 672)])
def test_production_candle_paging_keeps_latest_history_and_excludes_open_bars(
    monkeypatch,
    minutes,
    count,
):
    interval = minutes * 60_000
    now = 1000 * interval + interval // 3
    requests = []

    def get(path, params):
        requests.append(params)
        return [
            [stamp, 100, 101, 99, 100, 1]
            for stamp in range(params["from"], params["to"] + 1, interval)
        ]

    monkeypatch.setattr(production_market, "public_market_data", get)
    result = production_market.completed_candles("XBTUSDTM", minutes, count, now)
    assert len(requests) == (count + 189) // 190
    assert all(row["granularity"] == minutes for row in requests)
    assert all(row["to"] - row["from"] <= 190 * interval for row in requests)
    assert len(result) == count
    assert result[-1][0] == 999 * interval
    assert result[0][0] == (1000 - count) * interval


def kline_pages(interval: int, requests: list):
    def get(_path, params):
        requests.append(params)
        return [
            [stamp, 100, 101, 99, 100, 1]
            for stamp in range(params["from"], params["to"] + 1, interval)
        ]

    return get


@pytest.mark.parametrize("minutes,count", [(3, 120), (15, 672), (60, 168)])
def test_next_candle_window_fetches_only_bars_closed_since_the_last_read(
    monkeypatch, minutes, count
):
    interval = minutes * 60_000
    requests: list = []
    monkeypatch.setattr(
        production_market, "public_market_data", kline_pages(interval, requests)
    )
    now = 1000 * interval + interval // 3
    production_market.completed_candles("XBTUSDTM", minutes, count, now)
    requests.clear()

    # One assessment per window: the next read needs one page, from the newest
    # kept bar to the bar that has just closed.
    result = production_market.completed_candles(
        "XBTUSDTM", minutes, count, now + interval
    )

    assert len(requests) == 1
    assert requests[0]["from"] == 999 * interval
    assert len(result) == count
    assert result[0][0] == (1001 - count) * interval
    assert result[-1][0] == 1000 * interval


def test_bar_corrected_after_its_first_read_is_replaced_on_the_next_read(
    monkeypatch,
):
    interval = 15 * 60_000
    closes = {"value": 100}

    def get(_path, params):
        return [
            [stamp, 100, 101, 99, closes["value"], 1]
            for stamp in range(params["from"], params["to"] + 1, interval)
        ]

    monkeypatch.setattr(production_market, "public_market_data", get)
    now = 1000 * interval + 1000
    first = production_market.completed_candles("XBTUSDTM", 15, 672, now)
    assert first[-1][4] == 100

    # KuCoin adds late trades to bar 999 after the first read.
    closes["value"] = 105
    result = production_market.completed_candles("XBTUSDTM", 15, 672, now + interval)

    assert result[-2][0] == 999 * interval
    assert result[-2][4] == 105


def test_candle_history_older_than_the_window_is_fetched_again_in_full(monkeypatch):
    interval = 15 * 60_000
    requests: list = []
    monkeypatch.setattr(
        production_market, "public_market_data", kline_pages(interval, requests)
    )
    now = 1000 * interval + interval // 3
    production_market.completed_candles("XBTUSDTM", 15, 672, now)
    requests.clear()

    later = now + 700 * interval
    result = production_market.completed_candles("XBTUSDTM", 15, 672, later)

    assert len(requests) == 4
    assert len(result) == 672
    assert result[-1][0] == 1699 * interval


def continuous(candles: list, interval: int) -> bool:
    return all(b[0] - a[0] == interval for a, b in zip(candles, candles[1:]))


def test_snapshot_window_does_not_starve_btc_chop_of_older_bars(monkeypatch):
    interval = 15 * 60_000
    monkeypatch.setattr(
        production_market, "public_market_data", kline_pages(interval, [])
    )
    now = 5000 * interval + interval // 3
    # A /charts/futures-market snapshot of BTC keeps 672 15m bars first.
    production_market.completed_candles("XBTUSDTM", 15, 672, now)

    result = production_market.completed_candles("XBTUSDTM", 15, CANDLE_COUNT, now)

    assert len(result) == CANDLE_COUNT
    assert continuous(result, interval)
    assert result[-1][0] == 4999 * interval


def test_bar_left_out_by_kucoin_is_filled_once_kucoin_returns_it(monkeypatch):
    interval = 15 * 60_000
    missing = {998 * interval}
    requests: list = []

    def get(_path, params):
        requests.append(params)
        return [
            [stamp, 100, 101, 99, 100, 1]
            for stamp in range(params["from"], params["to"] + 1, interval)
            if stamp not in missing
        ]

    monkeypatch.setattr(production_market, "public_market_data", get)
    now = 1000 * interval + interval // 3
    first = production_market.completed_candles("XBTUSDTM", 15, 672, now)
    assert 998 * interval not in {row[0] for row in first}

    missing.clear()
    requests.clear()
    result = production_market.completed_candles("XBTUSDTM", 15, 672, now + interval)

    assert requests[0]["from"] == 329 * interval
    assert len(result) == 672
    assert continuous(result, interval)


def test_older_window_excludes_a_bar_kept_by_a_newer_read(monkeypatch):
    interval = 15 * 60_000
    monkeypatch.setattr(
        production_market, "public_market_data", kline_pages(interval, [])
    )
    now = 1000 * interval + interval // 3
    # At a boundary, the newer read can finish before the older one starts.
    production_market.completed_candles("XBTUSDTM", 15, 672, now + interval)

    result = production_market.completed_candles("XBTUSDTM", 15, 672, now)

    assert len(result) == 672
    assert result[0][0] == 328 * interval
    assert result[-1][0] == 999 * interval


def test_market_snapshot_includes_all_exit_candle_timeframes(monkeypatch):
    now = 1796262540.0
    monkeypatch.setattr(production_market, "time", lambda: now)

    def market_data(_path, params):
        if "granularity" not in params:
            return {}
        interval = params["granularity"] * 60_000
        return [
            [stamp, 100, 101, 99, 100, 1]
            for stamp in range(params["from"], params["to"] + 1, interval)
        ]

    monkeypatch.setattr(production_market, "public_market_data", market_data)
    snapshot = production_market.futures_market_snapshot("XBTUSDTM")
    for minutes, count in ((3, 120), (5, 120), (15, 672), (60, 168), (1440, 100)):
        source = snapshot.sources[f"candles_{minutes}"]
        assert source.error is None
        assert len(source.data) == count
        assert source.observed_at == now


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
