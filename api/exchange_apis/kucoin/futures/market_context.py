"""Fresh public futures data served by the production market snapshot endpoint."""

from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict
from threading import Condition
from time import time
from typing import Any

from pybinbot import FuturesMarketSnapshot, MarketObservation
from requests import get


KUCOIN_FUTURES_URL = "https://api-futures.kucoin.com"
PAGE_BARS = 190  # KuCoin returns the oldest bars, capped at 200 per request.
CANDLE_WINDOWS = {5: 120, 15: 672, 60: 168, 1440: 100}
SOURCE_TTL_SECONDS = {"contract": 15, "book": 2, "trades": 2}
MAX_CACHED_SOURCES = 512
_sources: OrderedDict[tuple[str, str], tuple[float, MarketObservation]] = OrderedDict()
_loading: set[tuple[str, str]] = set()
_source_condition = Condition()


def public_market_data(path: str, params: dict[str, Any]) -> Any:
    response = get(f"{KUCOIN_FUTURES_URL}{path}", params=params, timeout=(3, 10))
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != "200000":
        raise ValueError("KuCoin rejected the market-data request")
    return payload["data"]


def completed_candles(symbol: str, minutes: int, count: int, now_ms: int) -> list:
    interval = minutes * 60_000
    end = now_ms // interval * interval
    cursor = end - count * interval
    rows: dict[int, list] = {}
    while cursor < end:
        page_end = min(end, cursor + PAGE_BARS * interval)
        data = public_market_data(
            "/api/v1/kline/query",
            {"symbol": symbol, "granularity": minutes, "from": cursor, "to": page_end},
        )
        for row in data:
            timestamp = int(row[0])
            if end - count * interval <= timestamp and timestamp + interval <= now_ms:
                rows[timestamp] = row
        cursor = page_end
    return [rows[key] for key in sorted(rows)]


def observe_market_source(symbol: str, source: str, now_ms: int) -> MarketObservation:
    try:
        if source.startswith("candles_"):
            minutes = int(source.removeprefix("candles_"))
            data = completed_candles(symbol, minutes, CANDLE_WINDOWS[minutes], now_ms)
        elif source == "contract":
            data = public_market_data(f"/api/v1/contracts/{symbol}", {})
        elif source == "book":
            data = public_market_data("/api/v1/level2/depth100", {"symbol": symbol})
        elif source == "trades":
            data = public_market_data("/api/v1/trade/history", {"symbol": symbol})
        else:
            raise ValueError("Unsupported market source")
        return MarketObservation(observed_at=time(), data=data)
    except Exception as error:
        return MarketObservation(observed_at=time(), error=type(error).__name__)


def cached_market_source(symbol: str, source: str, now_ms: int) -> MarketObservation:
    key = (symbol, source)
    with _source_condition:
        while key in _loading:
            _source_condition.wait()
        now = time()
        for expired in [key for key, (expiry, _) in _sources.items() if expiry <= now]:
            del _sources[expired]
        if key in _sources:
            _sources.move_to_end(key)
            return _sources[key][1].model_copy(deep=True)
        _loading.add(key)
    try:
        observation = observe_market_source(symbol, source, now_ms)
        if observation.error is None:
            if source.startswith("candles_"):
                interval = int(source.removeprefix("candles_")) * 60_000
                expires_at = (now_ms // interval + 1) * interval / 1000
            else:
                expires_at = now_ms / 1000 + SOURCE_TTL_SECONDS[source]
            with _source_condition:
                _sources[key] = (expires_at, observation.model_copy(deep=True))
                while len(_sources) > MAX_CACHED_SOURCES:
                    _sources.popitem(last=False)
        return observation
    finally:
        with _source_condition:
            _loading.remove(key)
            _source_condition.notify_all()


def futures_market_snapshot(symbol: str) -> FuturesMarketSnapshot:
    now_ms = int(time() * 1000)
    sources = [
        "contract",
        "book",
        "trades",
        *(f"candles_{key}" for key in CANDLE_WINDOWS),
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = {
            source: pool.submit(cached_market_source, symbol, source, now_ms)
            for source in sources
        }
        observations = {source: result.result() for source, result in pending.items()}
    return FuturesMarketSnapshot(
        symbol=symbol, captured_at=time(), sources=observations
    )
