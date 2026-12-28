import { Box, Tabs } from "@mantine/core";
import "@testing-library/jest-dom";
import userEvent from "@testing-library/user-event";
import moment from "moment";
import { Provider } from "react-redux";
import { MemoryRouter } from "react-router";
import { vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen as testingScreen,
  waitFor,
} from "../../../utils/render";

import {
  defaultRecoveryParams,
  singleBot,
  type Bot,
} from "../../../features/bots/botInitialState";
import { setBot, setCurrentPrice } from "../../../features/bots/botSlice";
import {
  BotStatus,
  EntryMode,
  ExchangeId,
  MarketType,
  QuoteAsset,
  TabsKeys,
} from "../../../utils/enums";
import { SymbolContext } from "../../hooks";
import { makeStore } from "../../store";
import BaseOrderTab from "../BaseOrderTab";
import PnlAnalysis from "../PnlAnalysis";

const settingsResponse = vi.hoisted(() => ({
  data: { fiat: "USDT", base_order_size: 123 },
  isLoading: false,
}));

const symbolResponse = vi.hoisted(() => ({
  currentData: undefined as { max_leverage: number | null } | undefined,
}));

const getOneSymbol = vi.hoisted(() => vi.fn());

vi.mock("../../../features/symbolsApiSlice", async () => ({
  ...(await vi.importActual("../../../features/symbolsApiSlice")),
  useGetOneSymbolQuery: (...args: unknown[]) => {
    getOneSymbol(...args);

    return symbolResponse;
  },
}));

vi.mock("../../../features/autotradeApiSlice", async () => {
  const actual = await vi.importActual("../../../features/autotradeApiSlice");

  return {
    ...actual,
    useGetSettingsQuery: vi.fn(() => settingsResponse),
  };
});

vi.mock("../../../features/kucoinApiSlice", async () => ({
  ...(await vi.importActual("../../../features/kucoinApiSlice")),
  useFuturesContractQuery: () => ({ currentData: { multiplier: 1 } }),
}));

const symbolContextValue = {
  symbolsList: ["BTCUSDT", "ETHUSDT"],
  quoteAsset: "USDT",
  baseAsset: "BTC",
  futuresLeverage: 1,
  updateQuoteBaseState: vi.fn(),
  isLoading: false,
};

function renderLeverage(
  botOverrides: Partial<Bot> = {},
  fiatAvailable?: number,
) {
  const store = makeStore();

  store.dispatch(
    setBot({
      bot: {
        ...singleBot,
        pair: "XBTUSDTM",
        market_type: MarketType.FUTURES,
        ...botOverrides,
      },
    }),
  );

  render(
    <Provider store={store}>
      <SymbolContext.Provider
        value={{ ...symbolContextValue, futuresLeverage: 3 }}
      >
        <MemoryRouter initialEntries={["/bots/futures/new"]}>
          <Tabs value={TabsKeys.MAIN}>
            <Box>
              <BaseOrderTab fiatAvailable={fiatAvailable} />

              <PnlAnalysis />
            </Box>
          </Tabs>
        </MemoryRouter>
      </SymbolContext.Provider>
    </Provider>,
  );

  return store;
}

describe("BaseOrderTab", () => {
  it("limits leverage to the most the exchange allows", () => {
    symbolResponse.currentData = { max_leverage: 3 };

    const store = renderLeverage({ futures_leverage: 5 });

    const leverage = testingScreen.getByRole("combobox", { name: "Leverage" });

    expect(
      Array.from(leverage.querySelectorAll("option"), (option) => option.value),
    ).toEqual(["1", "2", "3"]);

    expect(store.getState().bot.bot.futures_leverage).toBe(3);

    symbolResponse.currentData = undefined;
  });

  it("updates preview PnLs after the margin input loses focus", async () => {
    const user = userEvent.setup();

    const store = renderLeverage({
      pair: "ARCUSDTM",
      futures_leverage: 5,
      fiat_order_size: 74.15,
      stop_loss: 3,
      take_profit: 6,
      deal: {
        ...singleBot.deal,
        current_price: 0.027665,
        base_order_size: 13401,
      },
    });

    const margin = testingScreen.getByRole("spinbutton", {
      name: /Fiat order size/,
    });

    expect(testingScreen.getByText("-11.12 USDT")).toBeInTheDocument();
    await user.clear(margin);
    await user.type(margin, "37.075");
    await user.tab();

    expect(store.getState().bot.bot.fiat_order_size).toBe(37.075);
    expect(margin).toHaveValue(37.075);
    expect(testingScreen.getByText("-5.56 USDT")).toBeInTheDocument();
    expect(testingScreen.getByText("+11.12 USDT")).toBeInTheDocument();
  });

  it("clears the preview estimates when margin is zero", async () => {
    const user = userEvent.setup();

    const store = renderLeverage({
      fiat_order_size: 74.15,
      deal: { ...singleBot.deal, current_price: 0.027665 },
    });

    const margin = testingScreen.getByRole("spinbutton", {
      name: /Fiat order size/,
    });

    await user.clear(margin);
    await user.type(margin, "0");
    await user.tab();

    expect(store.getState().bot.bot.fiat_order_size).toBe(0);
    expect(testingScreen.queryByText("Unavailable")).toBeNull();
  });

  it("preserves zero after replacing the automatically filled margin", async () => {
    const user = userEvent.setup();

    const store = renderLeverage(
      {
        fiat_order_size: 0,
        deal: { ...singleBot.deal, current_price: 0.027665 },
      },
      74.15,
    );

    const margin = testingScreen.getByRole("spinbutton", {
      name: /Fiat order size/,
    });

    expect(margin).toHaveValue(74.15);
    await user.clear(margin);
    await user.type(margin, "0");
    await user.tab();

    expect(margin).toHaveValue(0);
    expect(store.getState().bot.bot.fiat_order_size).toBe(0);
    expect(testingScreen.queryByText("Unavailable")).toBeNull();
  });

  it("clears the preview on blur when the margin input is emptied", async () => {
    const user = userEvent.setup();

    const store = renderLeverage({
      fiat_order_size: 74.15,
      deal: { ...singleBot.deal, current_price: 0.027665 },
    });

    await user.clear(
      testingScreen.getByRole("spinbutton", { name: /Fiat order size/ }),
    );

    await user.tab();

    expect(store.getState().bot.bot.fiat_order_size).toBe(0);
    expect(testingScreen.queryByText("Unavailable")).toBeNull();
  });

  it("fills Max and updates preview PnLs after the margin has been edited and blurred", async () => {
    const user = userEvent.setup();

    const store = renderLeverage(
      {
        futures_leverage: 5,
        fiat_order_size: 74.15,
        stop_loss: 3,
        take_profit: 6,
        deal: { ...singleBot.deal, current_price: 0.027665 },
      },
      100,
    );

    const margin = testingScreen.getByRole("spinbutton", {
      name: /Fiat order size/,
    });

    await user.clear(margin);
    await user.type(margin, "37.075");
    await user.tab();
    await user.click(testingScreen.getByRole("button", { name: "Max" }));

    expect(margin).toHaveValue(100);
    expect(store.getState().bot.bot.fiat_order_size).toBe(100);
    expect(testingScreen.getByText("-15.00 USDT")).toBeInTheDocument();
    expect(testingScreen.getByText("+30.00 USDT")).toBeInTheDocument();
  });

  it("defaults to immediate with a null price and hides conditional fields", () => {
    const store = renderLeverage();

    expect(testingScreen.getByLabelText("Entry")).toHaveValue(
      EntryMode.IMMEDIATE,
    );

    expect(store.getState().bot.bot.entry_price).toBeNull();

    expect(
      testingScreen.queryByLabelText("Entry limit price"),
    ).not.toBeInTheDocument();

    expect(
      testingScreen.queryByLabelText("Entry expires at"),
    ).not.toBeInTheDocument();
  });

  it("prefills the chart price and six-hour expiry, allowing both to be edited", async () => {
    const user = userEvent.setup();

    const now = new Date("2026-11-13T10:00:00Z").getTime();

    const clock = vi.spyOn(Date, "now").mockReturnValue(now);

    const store = renderLeverage({
      deal: { ...singleBot.deal, current_price: 95 },
    });

    fireEvent.change(testingScreen.getByLabelText("Entry"), {
      target: { value: EntryMode.CONDITIONAL_LIMIT },
    });

    expect(testingScreen.getByLabelText("Entry limit price")).toHaveValue(95);

    expect(store.getState().bot.bot.entry_expires_at).toBe(
      now + 15 * 60 * 1000,
    );

    const expiry = testingScreen.getByLabelText("Entry expires at");

    expect(expiry).toHaveTextContent(
      moment(now + 15 * 60 * 1000).format("DD/MM/YYYY HH:mm:ss"),
    );

    clock.mockRestore();

    fireEvent.change(testingScreen.getByLabelText("Entry limit price"), {
      target: { value: "90" },
    });

    await user.click(expiry);

    await user.click(
      testingScreen.getByRole("button", { name: "14 November 2026" }),
    );

    fireEvent.change(
      testingScreen.getByRole("spinbutton", { name: "Expiry hours" }),
      { target: { value: "09" } },
    );

    fireEvent.change(
      testingScreen.getByRole("spinbutton", { name: "Expiry minutes" }),
      { target: { value: "30" } },
    );

    await user.click(
      testingScreen.getByRole("button", { name: "Apply entry expiry" }),
    );

    expect(store.getState().bot.bot.entry_price).toBe(90);

    expect(store.getState().bot.bot.entry_expires_at).toBe(
      new Date("2026-11-14T09:30").getTime(),
    );

    act(() => {
      store.dispatch(setCurrentPrice(100));
    });

    expect(testingScreen.getByLabelText("Entry limit price")).toHaveValue(90);

    fireEvent.change(testingScreen.getByLabelText("Entry"), {
      target: { value: EntryMode.IMMEDIATE },
    });

    expect(store.getState().bot.bot.entry_price).toBeNull();

    expect(
      testingScreen.queryByLabelText("Entry limit price"),
    ).not.toBeInTheDocument();

    fireEvent.change(testingScreen.getByLabelText("Entry"), {
      target: { value: EntryMode.CONDITIONAL_LIMIT },
    });

    expect(testingScreen.getByLabelText("Entry limit price")).toHaveValue(100);

    expect(store.getState().bot.bot.entry_expires_at).toBe(
      new Date("2026-11-14T09:30").getTime(),
    );
  });

  it("waits for the chart price and preserves an explicitly cleared price as null", () => {
    const store = renderLeverage();

    fireEvent.change(testingScreen.getByLabelText("Entry"), {
      target: { value: EntryMode.CONDITIONAL_LIMIT },
    });

    expect(store.getState().bot.bot.entry_price).toBeNull();

    act(() => {
      store.dispatch(setCurrentPrice(95));
    });

    expect(testingScreen.getByLabelText("Entry limit price")).toHaveValue(95);

    act(() => {
      store.dispatch(setCurrentPrice(100));
    });

    expect(testingScreen.getByLabelText("Entry limit price")).toHaveValue(95);

    fireEvent.change(testingScreen.getByLabelText("Entry limit price"), {
      target: { value: "" },
    });

    act(() => {
      store.dispatch(setCurrentPrice(105));
    });

    expect(store.getState().bot.bot.entry_price).toBeNull();
  });

  it("preserves saved conditional settings", () => {
    const store = renderLeverage({
      entry_mode: EntryMode.CONDITIONAL_LIMIT,
      entry_price: 90,
      entry_expires_at: 1800000000000,
      deal: { ...singleBot.deal, current_price: 95 },
    });

    expect(testingScreen.getByLabelText("Entry limit price")).toHaveValue(90);
    expect(store.getState().bot.bot.entry_expires_at).toBe(1800000000000);
  });

  it("enables automatic recovery without exposing source metadata or changing order size", () => {
    const store = renderLeverage({ fiat_order_size: 25 });

    const recoveryToggle = testingScreen.getByRole("switch", {
      name: /^Recovery mode /,
    });

    fireEvent.click(recoveryToggle);

    expect(recoveryToggle).toBeChecked();

    expect(store.getState().bot.bot.recovery_params).toEqual(
      defaultRecoveryParams,
    );

    expect(store.getState().bot.bot.fiat_order_size).toBe(25);
    expect(testingScreen.queryByLabelText("Reversal path")).toBeNull();
    expect(testingScreen.queryByLabelText("Source contracts")).toBeNull();

    fireEvent.click(recoveryToggle);

    expect(recoveryToggle).not.toBeChecked();
    expect(store.getState().bot.bot.recovery_params).toBeNull();
    expect(store.getState().bot.bot.recovery_mode_id).toBeNull();
  });

  it("preserves the recovery role and parent link when displaying an existing child", () => {
    const recoveryParams = {
      ...defaultRecoveryParams,
      reversal_path: "recovery" as const,
      source_bot_id: "source-bot",
      source_contracts: 7,
    };

    const store = renderLeverage({ recovery_params: recoveryParams });

    expect(
      testingScreen.getByRole("switch", { name: /^Recovery mode / }),
    ).toBeChecked();

    expect(store.getState().bot.bot.recovery_params).toEqual(recoveryParams);
  });

  it("inherits symbol leverage for a new futures bot without submitting an override", () => {
    const store = renderLeverage();

    expect(
      testingScreen.getByRole("combobox", { name: "Leverage" }),
    ).toHaveValue("3");

    expect(store.getState().bot.bot.futures_leverage).toBeUndefined();
  });

  it("shows and previews an inherited default capped by the exchange", () => {
    symbolResponse.currentData = { max_leverage: 2 };

    const store = renderLeverage({
      fiat_order_size: 100,
      stop_loss: 3,
      take_profit: 6,
      deal: { ...singleBot.deal, current_price: 0.027665 },
    });

    expect(
      testingScreen.getByRole("combobox", { name: "Leverage" }),
    ).toHaveValue("2");

    expect(testingScreen.getByText("-6.00 USDT")).toBeInTheDocument();
    expect(store.getState().bot.bot.futures_leverage).toBeUndefined();

    symbolResponse.currentData = undefined;
  });

  it("reads the limit from the saved bot's own exchange", () => {
    renderLeverage({ exchange_id: ExchangeId.HYPERLIQUID });

    expect(getOneSymbol).toHaveBeenCalledWith(
      { pair: "XBTUSDTM", exchangeId: ExchangeId.HYPERLIQUID },
      { skip: false },
    );
  });

  it("allows only 1x through 5x and stores the chosen leverage as a number", () => {
    const store = renderLeverage();

    const leverage = testingScreen.getByRole("combobox", { name: "Leverage" });

    expect(
      Array.from(leverage.querySelectorAll("option"), (option) => option.value),
    ).toEqual(["1", "2", "3", "4", "5"]);

    fireEvent.change(leverage, { target: { value: "5" } });
    expect(leverage).toHaveValue("5");
    expect(store.getState().bot.bot.futures_leverage).toBe(5);
  });

  it("shows the bot's saved leverage instead of the symbol default", () => {
    const store = renderLeverage({ futures_leverage: 4 });

    expect(
      testingScreen.getByRole("combobox", { name: "Leverage" }),
    ).toHaveValue("4");

    expect(store.getState().bot.bot.futures_leverage).toBe(4);
  });

  it.each([BotStatus.PENDING, BotStatus.ACTIVE, BotStatus.COMPLETED])(
    "locks leverage for a %s deal",
    (status) => {
      renderLeverage({ status, futures_leverage: 2 });

      expect(
        testingScreen.getByRole("combobox", { name: "Leverage" }),
      ).toBeDisabled();
    },
  );

  it("does not offer futures leverage for spot bots", () => {
    renderLeverage({ market_type: MarketType.SPOT });

    expect(
      testingScreen.queryByRole("combobox", { name: "Leverage" }),
    ).not.toBeInTheDocument();
  });

  it("applies the configured default fiat order size to a new bot", async () => {
    const store = makeStore();

    store.dispatch(
      setBot({
        bot: {
          ...singleBot,
          fiat: "USDC",
          fiat_order_size: 0,
          quote_asset: QuoteAsset.USDC,
        },
      }),
    );

    render(
      <Provider store={store}>
        <SymbolContext.Provider value={symbolContextValue}>
          <MemoryRouter initialEntries={["/bots/new"]}>
            <Tabs value={TabsKeys.MAIN}>
              <Box>
                <BaseOrderTab />
              </Box>
            </Tabs>
          </MemoryRouter>
        </SymbolContext.Provider>
      </Provider>,
    );

    await waitFor(() => {
      expect(store.getState().bot.bot.fiat_order_size).toBe(123);
    });

    expect(store.getState().bot.bot.fiat).toBe("USDT");
    expect(store.getState().bot.bot.quote_asset).toBe("USDT");
  });
});
