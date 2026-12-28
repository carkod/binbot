import "@testing-library/jest-dom";
import { describe, expect, it, vi } from "vitest";
import type { BtcChop, BtcChopPoint } from "../../../features/marketApiSlice";
import { useBtcChopQuery } from "../../../features/marketApiSlice";
import { render, screen as rtlScreen } from "../../../utils/render";

type PlotlyProps = {
  layout: { shapes?: Array<{ x0: string; x1: string }> };
};

const plotlyChartMock = vi.hoisted(() =>
  vi.fn((_props: PlotlyProps) => <div data-testid="plotly-chart" />),
);

vi.mock("../PlotlyChart", () => ({ default: plotlyChartMock }));

vi.mock("../../../features/marketApiSlice", () => ({
  useBtcChopQuery: vi.fn(),
}));

import BtcChopCard from "../BtcChopCard";
import { BinanceKlineIntervals } from "../../../utils/enums";

const query = vi.mocked(useBtcChopQuery);

const point = (
  timestamp: string,
  overrides: Partial<BtcChopPoint> = {},
): BtcChopPoint => ({
  timestamp,
  close: 50000,
  crossings: 1,
  efficiency: 0.5,
  atr_pct: 0.5,
  atr_percentile: 50,
  change_6h_pct: 1,
  raw_chop: false,
  chop: false,
  ...overrides,
});

const chopBar = { crossings: 4, efficiency: 0.1, atr_percentile: 90 };

const response = (data: BtcChopPoint[]): BtcChop => ({
  symbol: "XBTUSDTM",
  interval: BinanceKlineIntervals.FIFTEEN_MINUTES,
  as_of: data.at(-1)?.timestamp ?? "",
  thresholds: {
    window_bars: 24,
    min_crossings: 3,
    max_efficiency: 0.25,
    min_atr_percentile: 70,
    crossing_buffer_atr: 0.25,
    percentile_bars: 2880,
    persistence_bars: 2,
  },
  data,
});

const mockQuery = (result: Partial<ReturnType<typeof useBtcChopQuery>>) =>
  query.mockReturnValue(result as ReturnType<typeof useBtcChopQuery>);

describe("BtcChopCard", () => {
  it("shades confirmed chop runs from the first bar's open to the last close", () => {
    mockQuery({
      isLoading: false,
      data: response([
        point("2026-12-09T10:00:00Z", { ...chopBar, raw_chop: true }),
        point("2026-12-09T10:15:00Z", {
          ...chopBar,
          raw_chop: true,
          chop: true,
        }),
        point("2026-12-09T10:30:00Z", {
          ...chopBar,
          raw_chop: true,
          chop: true,
        }),
        point("2026-12-09T10:45:00Z"),
      ]),
    });

    render(<BtcChopCard />);

    expect(plotlyChartMock.mock.calls.at(-1)?.[0].layout.shapes).toEqual([
      expect.objectContaining({
        x0: "2026-12-09T10:00:00.000Z",
        x1: "2026-12-09T10:30:00Z",
      }),
    ]);

    expect(rtlScreen.getByText("No chop")).toBeInTheDocument();
    expect(rtlScreen.getByText(/2 of 4 bars/)).toBeInTheDocument();
  });

  it("labels a single raw bar as unconfirmed and shows each threshold", () => {
    mockQuery({
      isLoading: false,
      data: response([
        point("2026-12-09T10:00:00Z", { ...chopBar, raw_chop: true }),
      ]),
    });

    render(<BtcChopCard />);

    expect(rtlScreen.getByText("Unconfirmed chop")).toBeInTheDocument();
    expect(rtlScreen.getByText("(≥ 3)")).toBeInTheDocument();
    expect(rtlScreen.getByText("(≤ 0.25)")).toBeInTheDocument();
    expect(rtlScreen.getByText("(≥ 70)")).toBeInTheDocument();
  });

  it("labels two consecutive raw bars as chop", () => {
    mockQuery({
      isLoading: false,
      data: response([
        point("2026-12-09T10:00:00Z", { ...chopBar, raw_chop: true }),
        point("2026-12-09T10:15:00Z", {
          ...chopBar,
          raw_chop: true,
          chop: true,
        }),
      ]),
    });

    render(<BtcChopCard />);

    expect(rtlScreen.getByText("Chop")).toBeInTheDocument();
  });

  it("reports missing candles instead of drawing a partial regime", () => {
    mockQuery({ isLoading: false, isError: true });

    render(<BtcChopCard />);

    expect(rtlScreen.getByRole("alert")).toHaveTextContent(
      "BTC chop could not be refreshed",
    );

    expect(rtlScreen.queryByTestId("plotly-chart")).not.toBeInTheDocument();
  });
});
