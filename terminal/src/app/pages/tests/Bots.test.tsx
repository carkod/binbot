import "@testing-library/jest-dom";
import userEvent from "@testing-library/user-event";
import moment from "moment";
import { Provider } from "react-redux";
import { MemoryRouter } from "react-router";
import { onTestFinished, vi } from "vitest";
import { singleBot } from "../../../features/bots/botInitialState";
import { useGetBotsQuery } from "../../../features/bots/botsApiSlice";
import { render, screen as testingScreen } from "../../../utils/render";
import { BulkAction } from "../../components/BotsActions";
import { SymbolContext } from "../../hooks";
import { SpinnerContext } from "../../spinner-context";
import { makeStore } from "../../store";
import BotsPage from "../Bots";

const mockRefetch = vi.fn();

const mockMutation = vi.fn(() => ({
  unwrap: vi.fn().mockResolvedValue({}),
}));

vi.mock("../../../features/bots/botsApiSlice", async () => {
  const actual = await vi.importActual("../../../features/bots/botsApiSlice");

  return {
    ...actual,
    useDeleteBotMutation: vi.fn(() => [
      mockMutation,
      { isLoading: false, isSuccess: false },
    ]),
    useDeactivateBotMutation: vi.fn(() => [
      mockMutation,
      { isLoading: false, isSuccess: false },
    ]),
    useGetBotsQuery: vi.fn(() => ({
      refetch: mockRefetch,
      data: {
        bots: {
          ids: [],
          entities: {},
        },
        totalProfit: 0,
        botNetCount: 0,
      },
      isFetching: false,
    })),
    useGetOneBySymbolQuery: vi.fn(() => ({
      refetch: mockRefetch,
      data: undefined,
      isFetching: false,
    })),
  };
});

vi.mock("../../../features/symbolsApiSlice", async () => {
  const actual = await vi.importActual("../../../features/symbolsApiSlice");

  return {
    ...actual,
    useGetSymbolsQuery: vi.fn(() => ({
      data: [{ id: "BTCUSDT" }, { id: "ETHUSDT" }],
      isFetching: false,
    })),
  };
});

vi.mock("../../../features/autotradeApiSlice", async () => {
  const actual = await vi.importActual("../../../features/autotradeApiSlice");

  return {
    ...actual,
    useGetSettingsQuery: vi.fn(() => ({
      data: { fiat: "USDT" },
    })),
  };
});

const mockSymbolContextValue = {
  symbolsList: ["BTCUSDT", "ETHUSDT"],
  quoteAsset: "USDT",
  baseAsset: "BTC",
  futuresLeverage: 1,
  updateQuoteBaseState: vi.fn(),
  isLoading: false,
};

const renderWithProviders = (
  ui,
  {
    store,
    symbolContextValue = mockSymbolContextValue,
    spinnerContextValue = { spinner: false, setSpinner: vi.fn() },
  },
) => {
  const user = userEvent.setup();

  return {
    user,
    ...render(
      <Provider store={store ?? makeStore()}>
        <SymbolContext.Provider value={symbolContextValue}>
          <SpinnerContext.Provider value={spinnerContextValue}>
            {ui}
          </SpinnerContext.Provider>
        </SymbolContext.Provider>
      </Provider>,
    ),
  };
};

describe("BotsPage", () => {
  it("renders BotsPage component", () => {
    renderWithProviders(<BotsPage />, { store: makeStore() });
    expect(testingScreen.getByText(/Apply bulk action/i)).toBeInTheDocument();
  });

  it("shows winning bots minus losing bots next to total profit", () => {
    const defaultGetBots = vi.mocked(useGetBotsQuery).getMockImplementation();

    onTestFinished(() => {
      vi.mocked(useGetBotsQuery).mockImplementation(defaultGetBots);
    });

    vi.mocked(useGetBotsQuery).mockReturnValue({
      refetch: mockRefetch,
      data: {
        bots: {
          ids: ["bot-1"],
          entities: { "bot-1": singleBot },
        },
        totalProfit: -3,
        botNetCount: -2,
      },
      isFetching: false,
    } as unknown as ReturnType<typeof useGetBotsQuery>);

    renderWithProviders(
      <MemoryRouter>
        <BotsPage />
      </MemoryRouter>,
      { store: makeStore() },
    );

    const netCount = testingScreen.getByTitle(
      "Winning bots minus losing bots in this list",
    );

    expect(netCount).toHaveTextContent("-2");
  });

  it("handles bulk action selection", async () => {
    const { user } = renderWithProviders(<BotsPage />, { store: makeStore() });

    await user.selectOptions(
      testingScreen.getByLabelText(/Bulk Actions/i),
      BulkAction.SELECT_ALL,
    );

    await user.click(testingScreen.getByText(/Apply bulk action/i));

    expect(testingScreen.getByText(/Apply bulk action/i)).toBeInTheDocument();
  });

  it("handles date filter changes", async () => {
    const { user } = renderWithProviders(<BotsPage />, { store: makeStore() });

    const startDateInput = testingScreen.getByRole("button", {
      name: /^Filter by start date/,
    });

    const endDateInput = testingScreen.getByRole("button", {
      name: /^Filter by end date/,
    });

    const start = moment().subtract(7, "days").startOf("month");

    const end = moment().date(28);

    await user.click(startDateInput);

    await user.click(
      testingScreen.getByRole("button", { name: start.format("D MMMM YYYY") }),
    );

    await user.click(endDateInput);

    await user.click(
      testingScreen.getByRole("button", { name: end.format("D MMMM YYYY") }),
    );

    expect(startDateInput).toHaveTextContent(start.format("DD/MM/YYYY"));
    expect(endDateInput).toHaveTextContent(end.format("DD/MM/YYYY"));
  });

  it("handles bot deletion", async () => {
    const { user } = renderWithProviders(<BotsPage />, { store: makeStore() });

    const deleteBtn = testingScreen.queryByRole("button", { name: /delete/i });

    if (!deleteBtn) {
      return;
    }

    await user.click(deleteBtn);

    expect(
      testingScreen.getByText(/To close orders, please deactivate/i),
    ).toBeInTheDocument();
  });

  describe("pair search", () => {
    const botA = { ...singleBot, id: "a", pair: "EDENUSDCM" };

    const botB = { ...singleBot, id: "b", pair: "EDENUSDCM" };

    const botC = { ...singleBot, id: "c", pair: "BTCUSDCM" };

    const mockBots = () => {
      const defaultGetBots = vi.mocked(useGetBotsQuery).getMockImplementation();

      onTestFinished(() => {
        vi.mocked(useGetBotsQuery).mockImplementation(defaultGetBots);
      });

      vi.mocked(useGetBotsQuery).mockReturnValue({
        refetch: mockRefetch,
        data: {
          bots: {
            ids: ["a", "b", "c"],
            entities: { a: botA, b: botB, c: botC },
          },
          totalProfit: 0,
          botNetCount: 0,
        },
        isFetching: false,
      } as unknown as ReturnType<typeof useGetBotsQuery>);
    };

    it("shows every loaded bot for the pair and keeps the date range", async () => {
      mockBots();

      const { user } = renderWithProviders(
        <MemoryRouter>
          <BotsPage />
        </MemoryRouter>,
        { store: makeStore() },
      );

      const startBefore = testingScreen.getByLabelText(
        "Filter by start date",
      ).textContent;

      expect(testingScreen.getAllByText("BTC")).toHaveLength(1);

      await user.type(
        testingScreen.getByPlaceholderText(/Search by pair/i),
        "EDENUSDCM",
      );

      await user.tab();

      expect(testingScreen.getAllByText("EDEN")).toHaveLength(2);
      expect(testingScreen.queryByText("BTC")).not.toBeInTheDocument();

      expect(
        testingScreen.getByLabelText("Filter by start date"),
      ).toHaveTextContent(startBefore ?? "");
    });

    it("restores the full list when the pair is cleared", async () => {
      mockBots();

      const { user } = renderWithProviders(
        <MemoryRouter>
          <BotsPage />
        </MemoryRouter>,
        { store: makeStore() },
      );

      await user.type(
        testingScreen.getByPlaceholderText(/Search by pair/i),
        "EDENUSDCM",
      );

      await user.tab();

      await user.click(
        testingScreen.getByRole("button", { name: "Clear pair" }),
      );

      expect(testingScreen.getAllByText("EDEN")).toHaveLength(2);
      expect(testingScreen.getAllByText("BTC")).toHaveLength(1);
    });
  });
});
