import "@testing-library/jest-dom";
import {
  beforeEach as beforeEachTest,
  describe as describeBlock,
  expect as expectValue,
  it as testCase,
  vi,
} from "vitest";
import { render, screen as rtlScreen } from "../../../utils/render";

type PlotlyTrace = {
  name?: string;
  x?: string[];
  y?: Array<number | null>;
};

type PlotlyProps = {
  data: PlotlyTrace[];
  layout: {
    shapes?: { x0: string; x1: string; fillcolor: string }[];
    yaxis?: {
      title?: { text?: string; standoff?: number };
    };
  };
};

const plotlyChartMock = vi.hoisted(() =>
  vi.fn((props: PlotlyProps) => (
    <div
      data-testid="plotly-chart"
      data-chart-props={JSON.stringify({
        data: props.data,
        layout: props.layout,
      })}
    />
  )),
);

vi.mock("../PlotlyChart", () => ({
  default: plotlyChartMock,
}));

import { CHOP_SHADE } from "../../../utils/chopRuns";
import BitcoinPriceCard from "../BitcoinPriceCard";
import { BinanceKlineIntervals } from "../../../utils/enums";

const btcCloseSeries = {
  symbol: "XBTUSDTM" as const,
  interval: BinanceKlineIntervals.FIFTEEN_MINUTES as const,
  timestamp: [
    "2026-08-10T09:45:00Z",
    "2026-08-10T10:00:00Z",
    "2026-08-10T10:15:00Z",
  ],
  high: [64900, 65100, 65200],
  low: [64700, 64900, 65000],
  close: [64800, 65000, 65125.5],
};

const latestPlotlyProps = () => {
  const call = plotlyChartMock.mock.calls.at(-1);

  expectValue(call).toBeDefined();

  return call?.[0] as PlotlyProps;
};

describeBlock("BitcoinPriceCard", () => {
  beforeEachTest(() => {
    plotlyChartMock.mockClear();
  });

  testCase("plots BTC close prices on their candle timestamps", () => {
    render(<BitcoinPriceCard btcCloseSeries={btcCloseSeries} />);

    const props = latestPlotlyProps();

    expectValue(props.data).toHaveLength(1);
    expectValue(props.data[0].name).toBe("BTC close");
    expectValue(props.data[0].x).toEqual(btcCloseSeries.timestamp);
    expectValue(props.data[0].y).toEqual([64800, 65000, 65125.5]);

    expectValue(props.layout.yaxis?.title).toEqual({
      text: "Close price",
      standoff: 14,
    });
  });

  testCase(
    "shows the percentage change from the first to the latest close",
    () => {
      render(<BitcoinPriceCard btcCloseSeries={btcCloseSeries} />);

      expectValue(rtlScreen.getByText("+0.5%")).toBeInTheDocument();
    },
  );

  // 26 contiguous bars: the first 24 only give the next bars their six hours.
  const sixHourSeries = (
    closeAt: (index: number) => number,
    spread: number,
  ) => {
    const start = Date.parse("2026-08-10T00:15:00Z");

    const close = Array.from({ length: 26 }, (_, index) => closeAt(index));

    return {
      symbol: "BTC-USDT" as const,
      interval: BinanceKlineIntervals.FIFTEEN_MINUTES as const,
      timestamp: close.map((_, index) =>
        new Date(start + index * 15 * 60 * 1000).toISOString(),
      ),
      high: close.map((value) => value + spread),
      low: close.map((value) => value - spread),
      close,
    };
  };

  testCase(
    "shades bars whose close the previous six hours crossed 3 or more times",
    () => {
      // Every candle's range spans the flat close, so each one is a crossing.
      const series = sixHourSeries(() => 65000, 50);

      render(<BitcoinPriceCard btcCloseSeries={series} />);

      expectValue(latestPlotlyProps().layout.shapes).toEqual([
        expectValue.objectContaining({
          x0: new Date(
            Date.parse(series.timestamp[24]) - 15 * 60 * 1000,
          ).toISOString(),
          x1: series.timestamp[25],
          fillcolor: CHOP_SHADE,
        }),
      ]);

      expectValue(
        rtlScreen.getByText(/Shaded: 3 or more price crossings/),
      ).toHaveTextContent("(2 of 2 bars)");
    },
  );

  testCase("does not shade a trend that never revisits a close", () => {
    render(
      <BitcoinPriceCard
        btcCloseSeries={sixHourSeries((index) => 65000 + index * 100, 10)}
      />,
    );

    expectValue(latestPlotlyProps().layout.shapes).toEqual([]);

    expectValue(
      rtlScreen.getByText(/Shaded: 3 or more price crossings/),
    ).toHaveTextContent("(0 of 2 bars)");
  });
});
