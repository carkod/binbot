"""Candles and current prices that every bot of one position sweep shares.

Hyperliquid weighs each candle read at 20 or more, so reading 500 symbol
candles and 500 BTC candles for every bot on every sweep used most of the
per-IP budget with four bots. This feed reads the history of each
(symbol, interval) once. After that it reads a few recent candles only when a
candle period has closed, and keeps the open candle current with one
all-mids read per perp DEX per sweep. The candle that the mids move is kept
apart from the exchange's candles. Neither it, nor an exchange candle read
while its period ran, is returned after the period ends, so a candle that the
exchange did not confirm is never a closed one.

KuCoin has no all-mids read, so its candles cannot stay current between
reads: every sweep reads them again, as before. The BTC benchmark is still
read once per sweep for all bots.

A WebSocket feed plugs in through `apply_candle` and `apply_mids`.
"""

import logging
from dataclasses import dataclass, field
from time import monotonic, time

from pybinbot import (
    FuturesExchange,
    HyperliquidFutures,
    HyperliquidRateLimiter,
    KucoinApi,
    KucoinKlineIntervals,
)
from pybinbot.apis.hyperliquid.helpers import dex_of
from pybinbot.apis.hyperliquid.rest import LIGHT_INFO_WEIGHT

log = logging.getLogger(__name__)

# Candles kept per series; the history read loads the same number.
HISTORY_CANDLES = 500

SeriesKey = tuple[str, KucoinKlineIntervals]


@dataclass
class CandleSeries:
    candles: list[list]
    # The candle period (open time // interval ms) last read from the exchange.
    period: int
    # The open candle as the mids move it: a copy of the exchange's candle, or
    # one opened at a mid when the period has no exchange candle yet.
    live: list | None = None
    # Open times of exchange candles read before their period ended: they are
    # not final until a later read returns them again.
    unconfirmed: set[int] = field(default_factory=set)

    def record_read(self, kline: list, read_ms: int) -> None:
        """Note whether `kline`, read at `read_ms`, holds final values."""
        if kline[6] < read_ms:
            self.unconfirmed.discard(kline[0])
        else:
            self.unconfirmed.add(kline[0])


class MarketFeed:
    def __init__(self, hyperliquid: HyperliquidFutures | None) -> None:
        # The Hyperliquid client reads all mids; None on KuCoin.
        self.hyperliquid = hyperliquid
        self.series: dict[SeriesKey, CandleSeries] = {}
        self.mids: dict[str, float] = {}
        self.mids_read_ms = 0
        # Series that a bot read in the current sweep.
        self.read: set[SeriesKey] = set()

    def start_sweep(self) -> None:
        """Get the store ready for a new position sweep.

        Series that no bot read in the last sweep belong to bots that closed,
        so they are dropped. Then the mids of each DEX in use are read once.
        A series whose symbol has no mid cannot stay current, so it is
        dropped and read again in full when a bot next needs it.
        """
        self.series = {
            key: series for key, series in self.series.items() if key in self.read
        }
        self.read = set()
        self.mids = {}
        if self.hyperliquid is not None:
            for dex in sorted({dex_of(symbol) for symbol, _ in self.series}):
                try:
                    mids = self.hyperliquid.call(
                        self.hyperliquid.info.all_mids, dex, weight=LIGHT_INFO_WEIGHT
                    )
                except Exception:
                    # Its series are read again in full below.
                    log.exception("Hyperliquid mids for DEX %r are unavailable", dex)
                    continue
                self.apply_mids({coin: float(price) for coin, price in mids.items()})
        self.series = {
            key: series for key, series in self.series.items() if key[0] in self.mids
        }

    def klines(
        self,
        api: KucoinApi | FuturesExchange,
        symbol: str,
        interval: KucoinKlineIntervals,
    ) -> list[list]:
        """Candles of `symbol`, oldest first, including the open one.

        The first read loads the history. A later read in a new candle period
        reads only the candles since the last read, or since the oldest
        unconfirmed one, which gives the closed candles their final exchange
        values. A closed period that the exchange has not confirmed is left
        out.
        """
        key = (symbol, interval)
        interval_ms = interval.get_ms()
        read_ms = int(time() * 1000)
        period = read_ms // interval_ms
        series = self.series.get(key)
        if series is None:
            series = CandleSeries(
                candles=api.get_ui_klines(symbol=symbol, interval=interval.value),
                period=period,
            )
            for kline in series.candles:
                series.record_read(kline, read_ms)
            self.series[key] = series
        elif series.period < period:
            oldest = min(
                [series.period, *(t // interval_ms for t in series.unconfirmed)]
            )
            for kline in api.get_ui_klines(
                symbol=symbol,
                interval=interval.value,
                limit=period - oldest + 1,
            ):
                self.apply_candle(symbol, interval, kline, read_ms)
            series.period = period
        self.read.add(key)

        now_ms = int(time() * 1000)
        candles = series.candles
        if any(t + interval_ms <= now_ms for t in series.unconfirmed):
            candles = [
                row
                for row in candles
                if row[0] not in series.unconfirmed or row[6] >= now_ms
            ]
        live = series.live
        # A candle moved by mids is not an exchange candle once it has ended.
        if live is None or live[6] < now_ms:
            return candles
        if candles and candles[-1][0] == live[0]:
            candles = candles[:-1]
        return [*candles, live][-HISTORY_CANDLES:]

    def price(self, api: KucoinApi | FuturesExchange, symbol: str) -> float:
        """The current price: this sweep's mid, else the exchange ticker."""
        if symbol in self.mids:
            return self.mids[symbol]
        return api.get_ticker_price(symbol)

    def apply_candle(
        self,
        symbol: str,
        interval: KucoinKlineIntervals,
        kline: list,
        read_ms: int | None = None,
    ) -> None:
        """Merge one exchange candle into its series; it replaces the candle
        with the same open time. A candle of the current period marks the
        series as read in that period, so REST does not read it again.

        `read_ms` is when the exchange was asked for it; it defaults to now,
        for a pushed candle."""
        series = self.series.get((symbol, interval))
        if series is None:
            return
        candles = series.candles
        open_time = kline[0]
        index = len(candles)
        while index > 0 and candles[index - 1][0] > open_time:
            index -= 1
        if index > 0 and candles[index - 1][0] == open_time:
            candles[index - 1] = kline
        else:
            candles.insert(index, kline)
            del candles[:-HISTORY_CANDLES]
        series.record_read(kline, int(time() * 1000) if read_ms is None else read_ms)
        # A candle that left the history needs no confirmation.
        series.unconfirmed = {t for t in series.unconfirmed if t >= candles[0][0]}
        series.period = max(series.period, open_time // interval.get_ms())
        if series.live is not None and open_time >= series.live[0]:
            series.live = None

    def apply_mids(self, mids: dict[str, float]) -> None:
        """Record current prices and move each open candle to them.

        A mid above the high or below the low extends it. When a new period
        has started and its candle is not read yet, a candle is opened at
        the mid; the exchange's candle replaces it when it is read.
        """
        self.mids.update(mids)
        now_ms = int(time() * 1000)
        self.mids_read_ms = now_ms
        for (symbol, interval), series in self.series.items():
            price = mids.get(symbol)
            if price is None or not series.candles:
                continue
            interval_ms = interval.get_ms()
            last = series.live or series.candles[-1]
            open_time = last[0] + (now_ms - last[0]) // interval_ms * interval_ms
            if open_time <= last[0]:
                series.live = [
                    last[0],
                    last[1],
                    max(last[2], price),
                    min(last[3], price),
                    price,
                    *last[5:],
                ]
            else:
                series.live = [
                    open_time,
                    price,
                    price,
                    price,
                    price,
                    0.0,
                    open_time + interval_ms - 1,
                ]


def rest_weight_used(limiter: HyperliquidRateLimiter) -> int:
    """REST weight this client spent in the limiter's window (one minute).

    Reads the limiter's own record of calls; HyperliquidRateLimiter has no
    public read for it.
    """
    with limiter._lock:
        calls = list(limiter._calls)
    now = monotonic()
    return sum(
        weight
        for called_at, weight in calls
        if now - called_at < limiter.window_seconds
    )
