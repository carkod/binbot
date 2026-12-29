import "@testing-library/jest-dom";
import { MemoryRouter, Route, Routes } from "react-router";
import { beforeEach, vi } from "vitest";
import { singleBot, type Bot } from "../../../features/bots/botInitialState";
import { BotStatus, MarketType } from "../../../utils/enums";
import { screen, waitFor } from "../../../utils/render";
import { renderWithProviders } from "../../../utils/test-utils";
import PaperBotDetail from "../PaperBotDetail";
import PaperTradingPage from "../PaperTrading";

const closedBot: Bot = {
  ...singleBot,
  id: "paper-1",
  pair: "SOLUSDC",
  market_type: MarketType.FUTURES,
  status: BotStatus.COMPLETED,
  logs: ["Paper entry filled"],
  deal: {
    ...singleBot.deal,
    opening_price: 100,
    closing_price: 110,
    closing_qty: 2,
    total_commissions: 0.5,
    total_funding: -0.25,
  },
};

const activeBot: Bot = {
  ...singleBot,
  id: "paper-2",
  pair: "ETHUSDC",
  status: BotStatus.ACTIVE,
};

const settings = {
  id: "autotrade_settings",
  autotrade: true,
  base_order_size: 25,
  max_active_autotrade_bots: 2,
  stop_loss: 3,
  take_profit: 2,
  trailing: false,
  trailing_deviation: 1,
  trailing_profit: 2,
  fiat: "USDC",
  exchange_id: "hyperliquid",
};

const requests: { method: string; path: string; body: string }[] = [];

beforeEach(() => {
  requests.length = 0;

  vi.spyOn(window, "fetch").mockImplementation(async (input) => {
    const request = input as Request;

    const path = new URL(request.url).pathname;

    requests.push({
      method: request.method,
      path,
      body: await request.clone().text(),
    });

    const data = path.startsWith("/autotrade-settings")
      ? settings
      : path === "/paper-trading"
        ? [closedBot, activeBot]
        : closedBot;

    return new Response(JSON.stringify({ message: "ok", data }), {
      headers: { "Content-Type": "application/json" },
    });
  });
});

const renderAt = (url: string) =>
  renderWithProviders(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="/paper-trading" element={<PaperTradingPage />} />

        <Route path="/paper-trading/:id" element={<PaperBotDetail />} />
      </Routes>
    </MemoryRouter>,
  );

test("shows closed paper bots net of fees and funding", async () => {
  renderAt("/paper-trading");

  // 2 * 10 = 20 gross, less 0.5 fees and 0.25 funding, on a 200 entry.
  expect(await screen.findByText("Net P&L 19.25 USDC")).toBeInTheDocument();
  expect(screen.getByText("9.63%")).toBeInTheDocument();
  expect(screen.getByText("-0.25 USDC")).toBeInTheDocument();
});

test("deactivates an open paper bot after confirmation", async () => {
  const { user } = renderAt("/paper-trading");

  await user.click(await screen.findByRole("button", { name: "Deactivate" }));

  await user.click(
    screen.getByRole("button", { name: "Confirm deactivation" }),
  );

  await waitFor(() =>
    expect(requests).toContainEqual({
      method: "POST",
      path: "/paper-trading/deactivate/paper-2",
      body: "",
    }),
  );
});

test("saves the paper autotrade settings", async () => {
  const { user } = renderAt("/paper-trading");

  await user.click(screen.getByRole("tab", { name: "Settings" }));

  const size = await screen.findByLabelText("Base order size (quantity)");

  await user.clear(size);
  await user.type(size, "40");
  await user.click(screen.getByRole("button", { name: "Save" }));

  await waitFor(() => {
    const save = requests.find((request) => request.method === "PUT");

    expect(save?.path).toBe("/autotrade-settings/paper-trading");

    expect(JSON.parse(save!.body)).toEqual({
      ...settings,
      base_order_size: 40,
    });
  });
});

test("shows a paper bot's orders and logs", async () => {
  renderAt("/paper-trading/paper-1");

  expect(await screen.findByText("Bot information")).toBeInTheDocument();
  expect(screen.getByText("Paper entry filled")).toBeInTheDocument();
});
