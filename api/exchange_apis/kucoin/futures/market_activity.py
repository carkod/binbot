"""Closed 15m candle turnover and open interest for each KuCoin futures contract."""

import logging
from time import monotonic, sleep
from typing import TypedDict

from pybinbot import KucoinFutures
from requests import HTTPError

INTERVAL_MS = 15 * 60_000
# One kline (weight 3) and one open-interest read (weight 10) for each
# contract. At this pace a scan stays under 45 weight per second.
SECONDS_PER_CONTRACT = 0.3


class ClosedCandleActivity(TypedDict, total=False):
    """Values for one contract, named as the futures_price_sample columns."""

    turnover_15m: float
    candle_price_change: float
    open_interest: float


def is_rate_limited(error: Exception) -> bool:
    return (
        isinstance(error, HTTPError)
        and error.response is not None
        and error.response.status_code == 429
    )


def closed_candle(
    kucoin_futures_api: KucoinFutures, symbol: str, boundary_ms: int
) -> ClosedCandleActivity:
    """USDT turnover and price change of the 15m candle that closed at the boundary."""
    candles = kucoin_futures_api.get_completed_klines(symbol, 15, 1, boundary_ms)
    if not candles:
        return {}
    _, open_price, _, _, close_price, _, turnover = candles[0]
    if open_price <= 0 or close_price <= 0 or turnover < 0:
        return {}
    return {
        "turnover_15m": turnover,
        "candle_price_change": (close_price / open_price - 1) * 100,
    }


def open_interest_at(
    kucoin_futures_api: KucoinFutures, symbol: str, boundary_ms: int
) -> ClosedCandleActivity:
    """Open interest in contracts at the boundary."""
    points = kucoin_futures_api.get_open_interest_history(
        symbol,
        interval="15min",
        page_size=1,
        start_at=boundary_ms,
        end_at=boundary_ms,
    )
    point = next((point for point in points if point.timestamp == boundary_ms), None)
    if point is None or point.open_interest <= 0:
        return {}
    return {"open_interest": point.open_interest}


def closed_candle_activity(
    kucoin_futures_api: KucoinFutures, symbols: list[str], boundary_ms: int
) -> dict[str, ClosedCandleActivity]:
    """
    For each symbol, the closed candle and the open interest at `boundary_ms`.
    Keys match the futures_price_sample columns. A value that KuCoin did not
    return is left out; a rate limit stops the scan and keeps what was read.
    """
    activity: dict[str, ClosedCandleActivity] = {}
    for position, symbol in enumerate(symbols):
        started = monotonic()
        values: ClosedCandleActivity = {}
        rate_limited = False
        for source, read in (
            ("candle", lambda: closed_candle(kucoin_futures_api, symbol, boundary_ms)),
            (
                "open interest",
                lambda: open_interest_at(kucoin_futures_api, symbol, boundary_ms),
            ),
        ):
            try:
                values.update(read())
            except Exception as error:
                if is_rate_limited(error):
                    rate_limited = True
                    break
                logging.warning(
                    "15m %s for %s unavailable: %s",
                    source,
                    symbol,
                    type(error).__name__,
                )
        if values:
            activity[symbol] = values
        if rate_limited:
            logging.warning(
                "KuCoin rate limit reached at %s; scan stopped after %s of %s contracts",
                symbol,
                position,
                len(symbols),
            )
            break
        sleep(max(0.0, SECONDS_PER_CONTRACT - (monotonic() - started)))
    return activity
