import type { BtcCloseSeries } from "../features/kucoinApiSlice";

export const CHOP_LOOKBACK_HOURS = 6;

export const CHOP_CROSSING_THRESHOLD = 3;

const CANDLE_MS = 15 * 60 * 1000;

const WINDOW_BARS = (CHOP_LOOKBACK_HOURS * 60 * 60 * 1000) / CANDLE_MS;

export type PriceCrossingsPoint = {
  /** Candle close time. */
  timestamp: string;
  close: number;
  /** Crossings of this close by the six hours of candles before the bar. */
  crossings: number;
  chop: boolean;
};

/**
 * Port of `pybinbot.strategy.price_crossings.price_crossings_six_hours`, the
 * count `top_gainer_short` exits on. Counts each candle with low < price < high
 * once, including wicks. Otherwise counts close-to-close changes of side to
 * catch gaps. Returns null for incomplete or invalid candles.
 */
const crossingsOfPrice = (
  price: number,
  highs: number[],
  lows: number[],
  closes: number[],
): number | null => {
  if (!Number.isFinite(price) || price <= 0) {
    return null;
  }

  let previousSide = 0;

  let crossings = 0;

  for (let index = 0; index < closes.length; index += 1) {
    const high = highs[index];

    const low = lows[index];

    const close = closes[index];

    if (
      !Number.isFinite(high) ||
      !Number.isFinite(low) ||
      !Number.isFinite(close) ||
      low <= 0 ||
      low > close ||
      close > high
    ) {
      return null;
    }

    const side = close > price ? 1 : close < price ? -1 : 0;

    if (low < price && price < high) {
      crossings += 1;
    } else if (previousSide && side && side !== previousSide) {
      crossings += 1;
    }

    if (side) {
      previousSide = side;
    }
  }

  return crossings;
};

/**
 * Crossings of each bar's close by the six hours of candles before it, so the
 * bar never counts itself. Bars without six contiguous valid hours before them
 * are left out instead of estimated. KuCoin also returns the candle still
 * forming, so bars whose close is after `nowMs` are left out too.
 */
export const priceCrossingsSeries = (
  { timestamp, high, low, close }: BtcCloseSeries,
  nowMs: number,
): PriceCrossingsPoint[] => {
  const closeTimes = timestamp.map((value) => new Date(value).getTime());

  const points: PriceCrossingsPoint[] = [];

  for (let index = WINDOW_BARS; index < close.length; index += 1) {
    if (closeTimes[index] > nowMs) {
      break;
    }

    const start = index - WINDOW_BARS;

    // The window must end exactly where the bar opens, as Python does with
    // `now_ms` at the bar's open, so the bar's own close time is included.
    const contiguous = closeTimes
      .slice(start, index + 1)
      .every(
        (time, offset, times) =>
          offset === 0 || time - times[offset - 1] === CANDLE_MS,
      );

    const crossings = contiguous
      ? crossingsOfPrice(
          close[index],
          high.slice(start, index),
          low.slice(start, index),
          close.slice(start, index),
        )
      : null;

    if (crossings !== null) {
      points.push({
        timestamp: timestamp[index],
        close: close[index],
        crossings,
        chop: crossings >= CHOP_CROSSING_THRESHOLD,
      });
    }
  }

  return points;
};
