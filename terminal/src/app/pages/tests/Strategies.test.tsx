import "@testing-library/jest-dom";
import { vi } from "vitest";
import { useGetAlgoRankingQuery } from "../../../features/bots/botsApiSlice";
import { render, screen as rtlScreen, within } from "../../../utils/render";
import { useBinquantStrategyNames } from "../../hooks/useBinquantStrategyNames";
import StrategiesPage from "../Strategies";

vi.mock("../../../features/balanceApiSlice", () => ({
  useGetBalanceQuery: vi.fn(() => ({ data: { fiat_currency: "USDC" } })),
}));

vi.mock("../../../features/bots/botsApiSlice", () => ({
  useGetAlgoRankingQuery: vi.fn(() => ({ data: [], isLoading: false })),
}));

vi.mock("../../hooks/useBinquantStrategyNames", () => ({
  useBinquantStrategyNames: vi.fn(() => ({
    strategyNames: new Set<string>(),
    isLoading: false,
    error: undefined,
  })),
}));

describe("Strategies page", () => {
  const renderStrategies = () => render(<StrategiesPage />);

  it("shows a loading state for the strategy ranking", () => {
    vi.mocked(useGetAlgoRankingQuery).mockReturnValueOnce({
      isLoading: true,
      refetch: vi.fn(),
    } as ReturnType<typeof useGetAlgoRankingQuery>);

    renderStrategies();

    expect(
      rtlScreen.getByRole("status", { name: "Loading strategy ranking..." }),
    ).toBeInTheDocument();
  });

  it("shows a strategy directory error in the strategy ranking card", () => {
    vi.mocked(useBinquantStrategyNames).mockReturnValueOnce({
      strategyNames: new Set(),
      isLoading: false,
      error: "Unable to load Binquant strategies",
    });

    renderStrategies();

    expect(rtlScreen.getByRole("alert")).toHaveTextContent(
      "Unable to load Binquant strategies",
    );
  });

  it("shows current Binquant strategies and all terminal bots in the ranking", () => {
    vi.mocked(useGetAlgoRankingQuery).mockReturnValueOnce({
      data: [
        { name: "top_gainer_early_momentum", count: 3, bot_profit: 9 },
        { name: "terminal", count: 7, bot_profit: 12 },
        { name: "retired_strategy", count: 10, bot_profit: 20 },
      ],
      isLoading: false,
    } as unknown as ReturnType<typeof useGetAlgoRankingQuery>);

    vi.mocked(useBinquantStrategyNames).mockReturnValueOnce({
      strategyNames: new Set(["top_gainer_early_momentum"]),
      isLoading: false,
      error: undefined,
    });

    renderStrategies();

    const algorithmCard = rtlScreen
      .getByText("Strategy ranking")
      .closest(".mantine-Card-root");

    expect(
      within(algorithmCard as HTMLElement).getByText(
        "top_gainer_early_momentum",
      ),
    ).toBeInTheDocument();

    expect(
      within(algorithmCard as HTMLElement).getByText("terminal"),
    ).toBeInTheDocument();

    expect(
      within(algorithmCard as HTMLElement).getByText("7"),
    ).toBeInTheDocument();

    expect(
      within(algorithmCard as HTMLElement).queryByText("retired_strategy"),
    ).not.toBeInTheDocument();
  });
});
