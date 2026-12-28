import "@testing-library/jest-dom";
import { fireEvent, render, screen, within } from "../../../utils/render";
import { MemoryRouter } from "react-router";
import { vi } from "vitest";
import { useGetSymbolsQuery } from "../../../features/symbolsApiSlice";
import {
  useFuturesMarketActivityQuery,
  type FastestMoversSnapshot,
  type FuturesMarketActivity,
  type FuturesMarketActivityEntry,
} from "../../../features/marketApiSlice";
import { RANK_HISTORY_KEY } from "../../../features/rankAcceleration";
import CandidateRankingCharts from "../CandidateRankingCharts";

vi.mock("../../../features/marketApiSlice", () => ({
  useFuturesMarketActivityQuery: vi.fn(),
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

const entry = (
  symbol: string,
  values: Partial<FuturesMarketActivityEntry>,
): FuturesMarketActivityEntry => ({
  symbol,
  candle_price_change: null,
  turnover_15m: null,
  turnover_baseline: null,
  relative_turnover: null,
  open_interest: null,
  oi_growth_15m: null,
  oi_acceleration_15m: null,
  oi_growth_1h: null,
  oi_acceleration_1h: null,
  ...values,
});

const activity = (asOf = NOW - 120_000): FuturesMarketActivity => ({
  as_of: new Date(asOf).toISOString(),
  symbols: [
    entry("G6USDTM", {
      candle_price_change: 1,
      turnover_15m: 200,
      turnover_baseline: 100,
      relative_turnover: 2,
      open_interest: 1000,
      oi_growth_15m: 4,
      oi_acceleration_15m: 3,
      oi_growth_1h: 8,
      oi_acceleration_1h: -2,
    }),
    // A gap in its OI history: ranked by turnover only.
    entry("G7USDTM", {
      candle_price_change: -1,
      turnover_15m: 400,
      turnover_baseline: 100,
      relative_turnover: 4,
    }),
    entry("OIONLYUSDTM", {
      open_interest: 500,
      oi_growth_15m: 2,
      oi_acceleration_15m: 1,
      oi_growth_1h: 10,
      oi_acceleration_1h: 4,
    }),
    // Stored, but not an eligible symbol.
    entry("G9USDTM", {
      candle_price_change: 1,
      turnover_15m: 900,
      turnover_baseline: 100,
      relative_turnover: 9,
    }),
  ],
});

const activityQuery = (
  result: Partial<ReturnType<typeof useFuturesMarketActivityQuery>>,
) =>
  vi
    .mocked(useFuturesMarketActivityQuery)
    .mockReturnValue(
      result as ReturnType<typeof useFuturesMarketActivityQuery>,
    );

const chartData = (index: number) =>
  JSON.parse(
    screen.getAllByTestId("candidate-plot")[index].getAttribute("data-traces"),
  )[0];

describe("dashboard candidate charts", () => {
  beforeEach(() => {
    vi.spyOn(Date, "now").mockReturnValue(NOW);
    localStorage.clear();

    vi.mocked(useGetSymbolsQuery).mockReturnValue({
      data: ["G6USDTM", "G7USDTM", "OIONLYUSDTM"].map((id) => ({
        id,
        active: true,
        quote_asset: "USDT",
        exchange_id: "kucoin",
        cooldown_start_ts: 0,
        cooldown: 0,
      })),
      isLoading: false,
    } as unknown as ReturnType<typeof useGetSymbolsQuery>);

    activityQuery({ data: activity(), isLoading: false, isFetching: false });
  });

  afterEach(() => vi.restoreAllMocks());

  it("ranks eligible stored turnover and OI, shows coverage, and switches OI windows", () => {
    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );

    expect(chartData(0).y).toEqual(["G7USDTM", "G6USDTM"]);
    expect(chartData(0).x).toEqual([4, 2]);
    expect(chartData(1).y).toEqual(["G6USDTM", "OIONLYUSDTM"]);
    expect(chartData(1).x).toEqual([3, 1]);

    expect(
      screen.getAllByText(/Coverage: 2\/3 eligible contracts · As of/),
    ).toHaveLength(2);

    fireEvent.click(screen.getByLabelText("1h", { selector: "input" }));
    expect(chartData(1).y).toEqual(["OIONLYUSDTM", "G6USDTM"]);
    expect(chartData(1).x).toEqual([4, -2]);

    expect(useFuturesMarketActivityQuery).toHaveBeenCalledWith(undefined, {
      skip: false,
      pollingInterval: 300_000,
    });

    expect(useGetSymbolsQuery).toHaveBeenCalledWith(
      { market_type: "FUTURES", active: true },
      { pollingInterval: 300_000 },
    );
  });

  it("ranks a contract in the 15m OI window when only its 1h history has a gap", () => {
    activityQuery({
      data: {
        as_of: new Date(NOW - 120_000).toISOString(),
        symbols: [
          entry("G6USDTM", {
            open_interest: 1210,
            oi_growth_15m: 10,
            oi_acceleration_15m: 0,
          }),
        ],
      },
    });

    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );

    // The turnover chart has no rows, so the OI chart is the first plot.
    expect(chartData(0).y).toEqual(["G6USDTM"]);

    expect(
      screen.getAllByText("No candidates with comparable history yet."),
    ).toHaveLength(1);

    expect(
      screen.getByText(/Coverage: 1\/3 eligible contracts · As of/),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByLabelText("1h", { selector: "input" }));

    expect(
      screen.getAllByText("No candidates with comparable history yet."),
    ).toHaveLength(2);
  });

  it("warns when the stored activity is stale", () => {
    activityQuery({ data: activity(NOW - 36 * 60_000) });

    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );

    expect(screen.getAllByText(/Stored market activity is stale/)).toHaveLength(
      2,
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

  it("renders loading states and explains a failed refresh while keeping existing charts", () => {
    activityQuery({ isLoading: true, isFetching: true });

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

    activityQuery({ data: activity(), isError: true });

    rerender(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );

    expect(screen.getAllByTestId("candidate-plot")).toHaveLength(3);

    expect(
      screen.getAllByText(/Market activity could not be loaded/),
    ).toHaveLength(2);
  });

  it("says the activity rankings are KuCoin only on Hyperliquid", () => {
    vi.mocked(useGetSymbolsQuery).mockReturnValue({
      data: [{ id: "XBTUSDCM", exchange_id: "hyperliquid" }],
      isLoading: false,
    } as unknown as ReturnType<typeof useGetSymbolsQuery>);

    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={snapshot()} />
      </MemoryRouter>,
    );

    expect(screen.getByText(/available for KuCoin only/)).toBeInTheDocument();
    expect(screen.queryByText("Relative turnover")).not.toBeInTheDocument();

    expect(useFuturesMarketActivityQuery).toHaveBeenLastCalledWith(
      undefined,
      expect.objectContaining({ skip: true }),
    );
  });

  it("reports an empty eligible universe", () => {
    vi.mocked(useGetSymbolsQuery).mockReturnValue({
      data: [],
      isLoading: false,
    } as unknown as ReturnType<typeof useGetSymbolsQuery>);

    render(
      <MemoryRouter>
        <CandidateRankingCharts fastestMovers={undefined} />
      </MemoryRouter>,
    );

    expect(screen.getAllByText("No eligible futures symbols.")).toHaveLength(2);

    expect(
      within(screen.getAllByRole("alert")[2]).getByText(
        /Waiting for the hourly movers feed/,
      ),
    ).toBeInTheDocument();
  });
});
