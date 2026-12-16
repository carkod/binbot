import "@testing-library/jest-dom";
import { fireEvent, render, screen, within } from "../../../utils/render";
import { MemoryRouter } from "react-router";
import { vi } from "vitest";
import { useCandidateRankingsQuery } from "../../../features/kucoinApiSlice";
import { useGetSymbolsQuery } from "../../../features/symbolsApiSlice";
import type { FastestMoversSnapshot } from "../../../features/marketApiSlice";
import { RANK_HISTORY_KEY } from "../../../features/rankAcceleration";
import CandidateRankingCharts from "../CandidateRankingCharts";

vi.mock("../../../features/kucoinApiSlice", () => ({
  useCandidateRankingsQuery: vi.fn(),
}));
vi.mock("../../../features/symbolsApiSlice", () => ({
  useGetSymbolsQuery: vi.fn(),
}));
vi.mock("../PlotlyChart", () => ({
  default: (props: {
    data: unknown;
    layout: { xaxis: { title: { text: string } } };
  }) => (
    <div
      data-testid="candidate-plot"
      data-axis={props.layout.xaxis.title.text}
      data-traces={JSON.stringify(props.data)}
    />
  ),
}));

const NOW = 1_800_000_000_000;

const snapshot = (at = NOW): FastestMoversSnapshot => ({
  source: "kucoin_futures",
  recorded_at: new Date(at).toISOString(),
  comparison_at: new Date(at - 3_600_000).toISOString(),
  gainers: Array.from({ length: 10 }, (_, i) => ({
    symbol: `G${i + 1}USDTM`,
    price_change_1h_percent: 10 - i,
    price_change_3h_percent: null,
    price_change_percent: 1,
    last_price: 1,
    turnover_24h: 1000,
  })),
  losers: [],
});

const scan = {
  asOf: NOW,
  eligible: 2,
  rateLimited: false,
  turnoverFailures: 0,
  openInterestFailures: 1,
  turnover: [
    {
      symbol: "G6USDTM",
      relativeTurnover: 2,
      turnover: 200,
      baseline: 100,
      priceChange: 1,
    },
    {
      symbol: "G7USDTM",
      relativeTurnover: 4,
      turnover: 400,
      baseline: 100,
      priceChange: -1,
    },
  ],
  openInterest: [
    {
      symbol: "G6USDTM",
      growth15m: 4,
      acceleration15m: 3,
      growth1h: 8,
      acceleration1h: -2,
      fundingRate: 0.01,
    },
    {
      symbol: "G7USDTM",
      growth15m: 2,
      acceleration15m: 1,
      growth1h: 10,
      acceleration1h: 4,
      fundingRate: null,
    },
  ],
};

const chartData = (index: number) =>
  JSON.parse(
    screen.getAllByTestId("candidate-plot")[index].getAttribute("data-traces"),
  )[0];

describe("dashboard candidate charts", () => {
  beforeEach(() => {
    vi.spyOn(Date, "now").mockReturnValue(NOW);
    localStorage.clear();
    vi.mocked(useGetSymbolsQuery).mockReturnValue({
      data: [6, 7].map((i) => ({
        id: `G${i}USDTM`,
        active: true,
        quote_asset: "USDT",
        exchange_id: "kucoin",
        cooldown_start_ts: 0,
        cooldown: 0,
      })),
      isLoading: false,
    } as unknown as ReturnType<typeof useGetSymbolsQuery>);
    vi.mocked(useCandidateRankingsQuery).mockReturnValue({
      currentData: scan,
      isLoading: false,
      isFetching: false,
    } as unknown as ReturnType<typeof useCandidateRankingsQuery>);
  });

  afterEach(() => vi.restoreAllMocks());

  it("ranks turnover and OI, shows coverage, and switches OI windows", () => {
    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );
    expect(chartData(0).y).toEqual(["G7USDTM", "G6USDTM"]);
    expect(chartData(0).x).toEqual([4, 2]);
    expect(chartData(1).x).toEqual([3, 1]);
    expect(screen.getByText(/1 requests failed/)).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("1h", { selector: "input" }));
    expect(chartData(1).y).toEqual(["G7USDTM", "G6USDTM"]);
    expect(chartData(1).x).toEqual([4, -2]);
    expect(useGetSymbolsQuery).toHaveBeenCalledWith(
      { market_type: "FUTURES", active: true },
      { pollingInterval: 300_000 },
    );
  });

  it("shows original hourly ranks and measures climbs from a saved distinct snapshot", () => {
    const previous = snapshot(NOW - 300_000);

    [previous.gainers[5], previous.gainers[9]] = [
      previous.gainers[9],
      previous.gainers[5],
    ];
    localStorage.setItem(RANK_HISTORY_KEY, JSON.stringify([previous]));
    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );
    expect(chartData(2).y).toEqual(["Rising #6 G6USDTM", "Rising #7 G7USDTM"]);
    fireEvent.click(screen.getByLabelText("Rank climb", { selector: "input" }));
    expect(chartData(2).x).toEqual([4, 0]);
    expect(JSON.parse(localStorage.getItem(RANK_HISTORY_KEY))).toHaveLength(2);
  });

  it("renders scan loading states and explains a failed refresh while keeping existing charts", () => {
    vi.mocked(useCandidateRankingsQuery).mockReturnValue({
      isLoading: true,
      isFetching: true,
    } as unknown as ReturnType<typeof useCandidateRankingsQuery>);

    const { rerender } = render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );

    expect(
      screen.getByRole("status", { name: "Loading relative turnover..." }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("status", {
        name: "Loading open-interest acceleration...",
      }),
    ).toBeInTheDocument();
    vi.mocked(useCandidateRankingsQuery).mockReturnValue({
      currentData: scan,
      isError: true,
    } as unknown as ReturnType<typeof useCandidateRankingsQuery>);
    rerender(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );
    expect(screen.getAllByTestId("candidate-plot")).toHaveLength(3);
    expect(screen.getAllByText(/KuCoin scan failed/)).toHaveLength(2);
  });

  it("reports empty eligible universes without starting a public scan", () => {
    vi.mocked(useGetSymbolsQuery).mockReturnValue({
      data: [],
      isLoading: false,
    } as unknown as ReturnType<typeof useGetSymbolsQuery>);
    vi.mocked(useCandidateRankingsQuery).mockReturnValue(
      {} as ReturnType<typeof useCandidateRankingsQuery>,
    );
    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={undefined} />
      </MemoryRouter>,
    );
    expect(
      screen.getAllByText("No eligible KuCoin USDT futures symbols."),
    ).toHaveLength(2);
    expect(useCandidateRankingsQuery).toHaveBeenCalledWith(
      // NOW is a boundary; its window starts after the 20-second delay.
      { symbols: [], asOf: NOW - 15 * 60_000 },
      expect.objectContaining({ skip: true }),
    );
    expect(
      within(screen.getAllByRole("alert")[2]).getByText(
        /Waiting for the hourly movers feed/,
      ),
    ).toBeInTheDocument();
  });
});
