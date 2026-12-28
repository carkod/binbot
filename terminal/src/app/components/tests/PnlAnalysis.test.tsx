import { Provider } from "react-redux";
import { vi } from "vitest";
import { singleBot, type Bot } from "../../../features/bots/botInitialState";
import { resetBot, setField } from "../../../features/bots/botSlice";
import { BotStatus, EntryMode, MarketType } from "../../../utils/enums";
import { act, render, screen } from "../../../utils/render";
import { SymbolContext } from "../../hooks";
import { makeStore } from "../../store";
import PnlAnalysis from "../PnlAnalysis";

const contractQuery = vi.hoisted(() => vi.fn());

vi.mock("../../../features/kucoinApiSlice", async () => ({
  ...(await vi.importActual("../../../features/kucoinApiSlice")),
  useFuturesContractQuery: contractQuery,
}));

function renderPnl(bot: Partial<Bot> = {}) {
  contractQuery.mockReturnValue({ currentData: { multiplier: 0.01 } });

  const store = makeStore();

  store.dispatch(
    resetBot({
      ...singleBot,
      market_type: MarketType.FUTURES,
      fiat_order_size: 100,
      entry_mode: EntryMode.CONDITIONAL_LIMIT,
      entry_price: 100,
      futures_leverage: 2,
      stop_loss: 5,
      take_profit: 10,
      ...bot,
    }),
  );

  render(
    <Provider store={store}>
      <SymbolContext.Provider
        value={{
          symbolsList: [],
          quoteAsset: "USDT",
          baseAsset: "BTC",
          futuresLeverage: 1,
          updateQuoteBaseState: vi.fn(),
          isLoading: false,
        }}
      >
        <PnlAnalysis />
      </SymbolContext.Provider>
    </Provider>,
  );

  return store;
}

it("updates both estimates as order size and exit settings change", () => {
  const store = renderPnl();

  expect(screen.getByRole("heading", { name: "Estimated PnL" })).toBeTruthy();
  expect(screen.getByText("-10.00 USDT")).toBeTruthy();
  expect(screen.getByText("+20.00 USDT")).toBeTruthy();

  act(() => {
    store.dispatch(setField({ name: "fiat_order_size", value: 200 }));
    store.dispatch(setField({ name: "stop_loss", value: 2 }));
    store.dispatch(setField({ name: "take_profit", value: 3 }));
  });

  expect(screen.getByText("-8.00 USDT")).toBeTruthy();
  expect(screen.getByText("+12.00 USDT")).toBeTruthy();
});

it("updates saved-contract estimates when the conditional entry price changes", () => {
  const store = renderPnl({
    status: BotStatus.PENDING,
    pair: "BTCUSDTM",
    deal: { ...singleBot.deal, base_order_size: 200 },
  });

  expect(screen.getByText("+20.00 USDT")).toBeTruthy();

  act(() => {
    store.dispatch(setField({ name: "entry_price", value: 50 }));
  });

  expect(screen.getByText("-5.00 USDT")).toBeTruthy();
  expect(screen.getByText("+10.00 USDT")).toBeTruthy();
});

it("halves ARC stop-loss PnL when preview margin is halved at 5x leverage", () => {
  const store = renderPnl({
    pair: "ARCUSDTM",
    entry_price: 0.027665,
    futures_leverage: 5,
    fiat_order_size: 74.15,
    stop_loss: 3,
    deal: { ...singleBot.deal, base_order_size: 13401 },
  });

  expect(screen.getByText("-11.12 USDT")).toBeTruthy();

  act(() => {
    store.dispatch(setField({ name: "fiat_order_size", value: 37.075 }));
  });

  expect(screen.getByText("-5.56 USDT")).toBeTruthy();
});

it("shows blank estimates until an order size is entered", () => {
  renderPnl({ fiat_order_size: 0 });

  expect(screen.queryByText(/USDT/)).toBeNull();
  expect(screen.queryByText("Unavailable")).toBeNull();
});
