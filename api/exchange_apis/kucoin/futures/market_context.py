"""Fresh public futures data served by the production market snapshot endpoint."""

from concurrent.futures import Future, ThreadPoolExecutor
from collections import OrderedDict
from threading import Lock
from time import time
from typing import Any

from pybinbot import FuturesMarketSnapshot, MarketObservation
from requests import get


KUCOIN_FUTURES_URL = "https://api-futures.kucoin.com"
PAGE_BARS = 190  # KuCoin returns the oldest bars, capped at 200 per request.
CANDLE_WINDOWS = {3: 120, 5: 120, 15: 672, 60: 168, 1440: 100}
SOURCE_TTL_SECONDS = {"contract": 15, "book": 2, "trades": 2}
MAX_CACHED_SOURCES = 512
_sources: OrderedDict[tuple[str, str, int], tuple[float, MarketObservation]] = (
    OrderedDict()
)
_loading: dict[tuple[str, str, int], Future[MarketObservation]] = {}
_source_lock = Lock()
# Each (symbol, minutes, count) keeps its completed window, and the next read
# only fetches from the newest kept bar onwards while that window is continuous.
_candle_history: OrderedDict[tuple[str, int, int], list[list]] = OrderedDict()
_candle_history_lock = Lock()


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
    start = end - count * interval
    # Each window length keeps its own history, so a shorter read of the same
    # symbol and interval can never leave a longer read without its older bars.
    key = (symbol, minutes, count)
    with _candle_history_lock:
        kept = _candle_history.get(key, [])
    # Only bars inside this window: a newer read may already have kept a bar
    # that closed after this read's cutoff.
    rows = {int(row[0]): row for row in kept if start <= int(row[0]) < end}
    continuous = (
        bool(rows)
        and min(rows) == start
        and len(rows) == (max(rows) - start) // interval + 1
    )
    # A continuous history only needs the newest bars. Read the newest kept bar
    # again: a bar read just after it closed can still be corrected by KuCoin,
    # and it is in the same page, so it costs no extra weight. A history with a
    # gap is read again in full, so a bar that KuCoin left out can be filled.
    cursor = max(rows) if continuous else start
    while cursor < end:
        page_end = min(end, cursor + PAGE_BARS * interval)
        data = public_market_data(
            "/api/v1/kline/query",
            {"symbol": symbol, "granularity": minutes, "from": cursor, "to": page_end},
        )
        for row in data:
            timestamp = int(row[0])
            if start <= timestamp and timestamp + interval <= now_ms:
                rows[timestamp] = row
        cursor = page_end
    candles = [rows[key] for key in sorted(rows)]
    with _candle_history_lock:
        _candle_history[key] = candles
        _candle_history.move_to_end(key)
        while len(_candle_history) > MAX_CACHED_SOURCES:
            _candle_history.popitem(last=False)
    return candles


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
    interval = (
        int(source.removeprefix("candles_")) * 60_000
        if source.startswith("candles_")
        else 0
    )
    key = (symbol, source, now_ms // interval if interval else 0)
    with _source_lock:
        now = time()
        for expired in [key for key, (expiry, _) in _sources.items() if expiry <= now]:
            del _sources[expired]
        if key in _sources:
            _sources.move_to_end(key)
            return _sources[key][1].model_copy(deep=True)
        pending = _loading.get(key)
        owns_fetch = pending is None
        if pending is None:
            pending = Future()
            _loading[key] = pending
    if not owns_fetch:
        return pending.result().model_copy(deep=True)
    try:
        observation = observe_market_source(symbol, source, now_ms)
        if observation.error is None:
            if interval:
                expires_at = (now_ms // interval + 1) * interval / 1000
            else:
                expires_at = observation.observed_at + SOURCE_TTL_SECONDS[source]
            with _source_lock:
                if expires_at > time():
                    _sources[key] = (expires_at, observation.model_copy(deep=True))
                    while len(_sources) > MAX_CACHED_SOURCES:
                        _sources.popitem(last=False)
        result = observation.model_copy(deep=True)
        pending.set_result(observation)
        return result
    except BaseException as error:
        pending.set_exception(error)
        raise
    finally:
        with _source_lock:
            del _loading[key]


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
