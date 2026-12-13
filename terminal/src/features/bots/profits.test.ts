import { BotPosition } from "../../utils/enums";
import { singleBot, type Bot } from "./botInitialState";
import {
  computeBotNetCount,
  computeSingleBotProfit,
  computeTotalProfit,
  getProfit,
} from "./profits";

const makeBot = (overrides: Partial<Bot> = {}): Bot => ({
  ...singleBot,
  fiat_order_size: 100,
  ...overrides,
  deal: {
    ...singleBot.deal!,
    base_order_size: 100,
    ...overrides.deal,
  },
});

describe("bot profits", () => {
  it("calculates completed long realized PnL percentage against cost basis", () => {
    const bot = makeBot({
      position: BotPosition.LONG,
      deal: {
        ...singleBot.deal!,
        opening_price: 100,
        closing_price: 110,
        closing_qty: 0.5,
      },
    });

    expect(computeSingleBotProfit(bot)).toBe(10);
    expect(computeTotalProfit([bot])).toBe(10);
    expect(getProfit(100, 110, BotPosition.LONG, 0.5)).toBe(10);
  });

  it("inverts completed PnL percentage for shorts", () => {
    const bot = makeBot({
      position: BotPosition.SHORT,
      deal: {
        ...singleBot.deal!,
        opening_price: 100,
        closing_price: 90,
        closing_qty: 0.5,
      },
    });

    expect(computeSingleBotProfit(bot)).toBe(10);
    expect(computeTotalProfit([bot])).toBe(10);
    expect(getProfit(100, 90, BotPosition.SHORT, 0.5)).toBe(10);
  });

  it("keeps live price-move percentage before closing quantity is known", () => {
    const bot = makeBot({
      position: BotPosition.LONG,
      deal: {
        ...singleBot.deal!,
        opening_price: 100,
      },
    });

    expect(computeSingleBotProfit(bot, 110)).toBe(10);
    expect(getProfit(100, 110)).toBe(10);
  });

  it("sums every bot card profit regardless of position size", () => {
    const winner = makeBot({
      id: "winner",
      fiat_order_size: 1000,
      position: BotPosition.LONG,
      deal: {
        ...singleBot.deal!,
        base_order_size: 1000,
        opening_price: 100,
        closing_price: 110,
      },
    });

    const loser = makeBot({
      id: "loser",
      fiat_order_size: 10,
      position: BotPosition.SHORT,
      deal: {
        ...singleBot.deal!,
        base_order_size: 10,
        opening_price: 200,
        closing_price: 210,
      },
    });

    const openBot = makeBot({
      id: "open",
      deal: {
        ...singleBot.deal!,
        opening_price: 100,
        current_price: 120,
      },
    });

    expect(computeTotalProfit([winner, loser])).toBe(5);
    expect(computeTotalProfit([winner, loser, openBot])).toBe(25);
    expect(computeTotalProfit([loser])).toBe(-5);
    expect(computeTotalProfit([])).toBe(0);
  });

  it("counts winning bots minus losing bots, ignoring break-even bots", () => {
    const winner = makeBot({
      id: "winner",
      position: BotPosition.LONG,
      deal: { ...singleBot.deal!, opening_price: 100, closing_price: 110 },
    });

    const bigLoser = makeBot({
      id: "big-loser",
      position: BotPosition.LONG,
      deal: { ...singleBot.deal!, opening_price: 100, closing_price: 50 },
    });

    const breakEven = makeBot({
      id: "break-even",
      deal: { ...singleBot.deal!, opening_price: 100, current_price: 100 },
    });

    expect(computeBotNetCount([winner, winner, bigLoser, breakEven])).toBe(1);
    expect(computeBotNetCount([bigLoser, breakEven])).toBe(-1);
    expect(computeBotNetCount([])).toBe(0);
  });
});
