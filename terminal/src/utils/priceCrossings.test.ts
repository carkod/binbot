import { describe, expect, it } from "vitest";
import type { BtcCloseSeries } from "../features/kucoinApiSlice";
import { priceCrossingsSeries } from "./priceCrossings";

const CANDLE_MS = 15 * 60 * 1000;

const series = (
  candles: { high: number; low: number; close: number }[],
  gapAt?: number,
): BtcCloseSeries => ({
  symbol: "XBTUSDTM",
  interval: "15m",
  timestamp: candles.map((_, index) =>
    new Date(
      (index + 1) * CANDLE_MS +
        (gapAt !== undefined && index >= gapAt ? CANDLE_MS : 0),
    ).toISOString(),
  ),
  high: candles.map((candle) => candle.high),
  low: candles.map((candle) => candle.low),
  close: candles.map((candle) => candle.close),
});

const flat = (price: number, count: number) =>
  Array.from({ length: count }, () => ({
    high: price + 0.5,
    low: price - 0.5,
    close: price,
  }));

describe("priceCrossingsSeries", () => {
  it("counts every candle spanning the close once, including wicks", () => {
    const points = priceCrossingsSeries(series(flat(100, 30)));

    expect(points).toHaveLength(6);
    expect(points.at(-1)?.crossings).toBe(24);
    expect(points.at(-1)?.chop).toBe(true);
  });

  it("does not count the bar itself or candles far from its close", () => {
    const candles = [...flat(90, 24), { high: 201, low: 199, close: 200 }];

    expect(priceCrossingsSeries(series(candles))[0].crossings).toBe(0);
    expect(priceCrossingsSeries(series(candles))[0].chop).toBe(false);
  });

  it("counts a gap across the close as a single crossing", () => {
    const candles = [
      ...flat(90, 12),
      ...flat(110, 12),
      { high: 101, low: 99, close: 100 },
    ];

    expect(priceCrossingsSeries(series(candles))[0].crossings).toBe(1);
  });

  it("leaves out bars whose six hours of candles are not contiguous", () => {
    const points = priceCrossingsSeries(series(flat(100, 30), 10));

    expect(points).toHaveLength(0);
  });
});
