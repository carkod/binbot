"""BTC vertical-chop regime: large swings, repeated reversals, little net progress.

Computed on request from completed KuCoin XBTUSDTM 15m candles and cached per
API process until the next candle boundary. Nothing is stored. A bar is raw
chop when all three measurements pass; `chop` also needs the previous bar to be
raw chop (two-bar persistence), so it uses only data available at that bar.
"""

from datetime import datetime, timezone
from threading import Lock

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from pybinbot import KucoinFutures

from api.tools.config import Config

SYMBOL = "XBTUSDTM"
CANDLE_MINUTES = 15
CANDLE_MS = CANDLE_MINUTES * 60_000
WINDOW_BARS = 24  # Six hours of 15m candles.
ATR_BARS = 14
ATR_WARMUP_BARS = 100  # Lets Wilder smoothing settle before the oldest ranked ATR.
PERCENTILE_BARS = 30 * 24 * 4  # Thirty days of 15m candles.
MIN_CROSSINGS = 3
MAX_EFFICIENCY = 0.25
MIN_ATR_PERCENTILE = 70.0
CROSSING_BUFFER_ATR = 0.25
MAX_POINTS = 672  # Seven days.
# One extra point gives the oldest returned bar its persistence predecessor.
CANDLE_COUNT = ATR_WARMUP_BARS + PERCENTILE_BARS + MAX_POINTS + 1

_cache: dict[int, list[dict]] = {}
_cache_lock = Lock()


class IncompleteCandles(Exception):
    """KuCoin did not return every completed candle the measurements need."""


def count_crossings(closes: np.ndarray, midpoint: float, buffer: float) -> int:
    """Count closes that move from one side of the midpoint buffer to the other."""
    crossings = 0
    side = 0
    for close in closes:
        current = (
            1 if close > midpoint + buffer else -1 if close < midpoint - buffer else 0
        )
        if current and side and current != side:
            crossings += 1
        if current:
            side = current
    return crossings


def chop_points(candles: list[list], count: int) -> list[dict]:
    """Measure the newest `count` bars. Candles are oldest first, continuous."""
    # KuCoin rows: [open_time_ms, open, high, low, close, volume].
    open_times = np.array([int(row[0]) for row in candles])
    highs = np.array([float(row[2]) for row in candles])
    lows = np.array([float(row[3]) for row in candles])
    closes = np.array([float(row[4]) for row in candles])
    needed = ATR_WARMUP_BARS + PERCENTILE_BARS + count
    if len(candles) < needed or np.any(np.diff(open_times) != CANDLE_MS):
        raise IncompleteCandles(
            f"Expected {needed} continuous {CANDLE_MINUTES}m candles, got {len(candles)}"
        )

    true_range = np.maximum(
        highs[1:] - lows[1:],
        np.maximum(np.abs(highs[1:] - closes[:-1]), np.abs(lows[1:] - closes[:-1])),
    )
    atr = np.full(len(closes), np.nan)
    atr[ATR_BARS] = true_range[:ATR_BARS].mean()
    for index in range(ATR_BARS + 1, len(closes)):
        atr[index] = (
            atr[index - 1] * (ATR_BARS - 1) + true_range[index - 1]
        ) / ATR_BARS
    atr_pct = atr / closes * 100

    first = len(closes) - count
    ranked = sliding_window_view(atr_pct, PERCENTILE_BARS)[
        first - PERCENTILE_BARS + 1 :
    ]
    percentiles = (ranked <= atr_pct[first:, None]).mean(axis=1) * 100

    points: list[dict] = []
    previous_raw = False
    for offset, index in enumerate(range(first, len(closes))):
        window = slice(index - WINDOW_BARS + 1, index + 1)
        midpoint = (highs[window].max() + lows[window].min()) / 2
        crossings = count_crossings(
            closes[window], midpoint, CROSSING_BUFFER_ATR * atr[index]
        )
        anchored = closes[index - WINDOW_BARS : index + 1]
        travelled = np.abs(np.diff(anchored)).sum()
        efficiency = (
            float(abs(anchored[-1] - anchored[0]) / travelled) if travelled else None
        )
        percentile = float(percentiles[offset])
        raw = (
            crossings >= MIN_CROSSINGS
            and efficiency is not None
            and efficiency <= MAX_EFFICIENCY
            and percentile >= MIN_ATR_PERCENTILE
        )
        points.append(
            {
                "timestamp": datetime.fromtimestamp(
                    (open_times[index] + CANDLE_MS) / 1000, timezone.utc
                ),
                "close": float(closes[index]),
                "crossings": crossings,
                "efficiency": efficiency,
                "atr_pct": float(atr_pct[index]),
                "atr_percentile": percentile,
                "change_6h_pct": float(
                    (closes[index] / closes[index - WINDOW_BARS] - 1) * 100
                ),
                "raw_chop": raw,
                "chop": raw and previous_raw,
            }
        )
        previous_raw = raw
    return points


def btc_chop_series(now_ms: int) -> list[dict]:
    """Newest MAX_POINTS bars, refetched once per completed candle per process.

    The lock is held during the fetch, so concurrent requests share one
    refresh. Failures raise and are never cached; the next request retries.
    """
    boundary = now_ms // CANDLE_MS
    with _cache_lock:
        if boundary not in _cache:
            config = Config()
            kucoin_futures_api = KucoinFutures(
                key=config.kucoin_key,
                secret=config.kucoin_secret,
                passphrase=config.kucoin_passphrase,
            )
            candles = kucoin_futures_api.get_completed_klines(
                SYMBOL, CANDLE_MINUTES, CANDLE_COUNT, now_ms
            )
            points = chop_points(candles, MAX_POINTS + 1)[1:]
            _cache.clear()
            _cache[boundary] = points
        return _cache[boundary]
