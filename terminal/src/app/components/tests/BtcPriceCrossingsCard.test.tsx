import "@testing-library/jest-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { BtcCloseSeries } from "../../../features/kucoinApiSlice";
import { render, screen as rtlScreen } from "../../../utils/render";

type PlotlyProps = {
  layout: { shapes?: Array<{ x0: string; x1: string }> };
};

const plotlyChartMock = vi.hoisted(() =>
  vi.fn((_props: PlotlyProps) => <div data-testid="plotly-chart" />),
);

vi.mock("../PlotlyChart", () => ({ default: plotlyChartMock }));

import BtcPriceCrossingsCard from "../BtcPriceCrossingsCard";
import { BinanceKlineIntervals } from "../../../utils/enums";

const CANDLE_MS = 15 * 60 * 1000;

/** Thirty contiguous candles: the last six bars each have 24 candles spanning them. */
const series = (spread: number, count = 30): BtcCloseSeries => ({
  symbol: "XBTUSDTM",
  interval: BinanceKlineIntervals.FIFTEEN_MINUTES,
  timestamp: Array.from({ length: count }, (_, index) =>
    new Date((index + 1) * CANDLE_MS).toISOString(),
  ),
  high: Array.from({ length: count }, () => 100 + spread),
  low: Array.from({ length: count }, () => 100 - spread),
  close: Array.from({ length: count }, () => 100),
});

describe("BtcPriceCrossingsCard", () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: 1000 * CANDLE_MS });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shades runs of bars at or above the crossing threshold", () => {
    render(<BtcPriceCrossingsCard btcCloseSeries={series(0.5)} />);

    expect(plotlyChartMock.mock.calls.at(-1)?.[0].layout.shapes).toEqual([
      expect.objectContaining({
        x0: new Date(24 * CANDLE_MS).toISOString(),
        x1: new Date(30 * CANDLE_MS).toISOString(),
      }),
    ]);

    expect(rtlScreen.getByText("Chop")).toBeInTheDocument();
    expect(rtlScreen.getByText("(≥ 3)")).toBeInTheDocument();
    expect(rtlScreen.getByText(/6 of 6 bars/)).toBeInTheDocument();
  });

  it("labels the latest bar as no chop when candles stay away from its close", () => {
    const quiet = series(0.5);

    quiet.close = quiet.close.map((_, index) => 90 + (index === 29 ? 10 : 0));
    quiet.high = quiet.close.map((value) => value + 0.5);
    quiet.low = quiet.close.map((value) => value - 0.5);

    render(<BtcPriceCrossingsCard btcCloseSeries={quiet} />);

    expect(rtlScreen.getByText("No chop")).toBeInTheDocument();
  });

  it("says there are too few candles instead of drawing a partial series", () => {
    render(<BtcPriceCrossingsCard btcCloseSeries={series(0.5, 10)} />);

    expect(
      rtlScreen.getByText(/Not enough contiguous BTC candles/),
    ).toBeInTheDocument();

    expect(rtlScreen.queryByTestId("plotly-chart")).not.toBeInTheDocument();
  });
});
