"""The production market snapshot read by the local exit-params agent in binquant."""

from time import time
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pybinbot import FuturesMarketSnapshot, MarketObservation

from api.charts.routes import charts_blueprint
from api.exchange_apis.kucoin.futures import market_context as production_market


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
