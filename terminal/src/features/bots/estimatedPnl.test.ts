import {
  BotPosition,
  BotStatus,
  EntryMode,
  MarketType,
  QuoteAsset,
} from "../../utils/enums";
import { singleBot, type Bot } from "./botInitialState";
import { estimateBotExitPnl } from "./estimatedPnl";

const makeBot = (overrides: Partial<Bot> = {}): Bot => ({
  ...singleBot,
  fiat_order_size: 100,
  fiat: "USDT",
  quote_asset: QuoteAsset.USDT,
  market_type: MarketType.FUTURES,
  stop_loss: 6.5,
  take_profit: 10,
  ...overrides,
  deal: {
    ...singleBot.deal,
    current_price: 100,
    ...overrides.deal,
  },
});

describe("estimated exit PnL", () => {
  it.each([BotPosition.LONG, BotPosition.SHORT])(
    "sizes a new %s futures position from margin and leverage",
    (position) => {
      expect(
        estimateBotExitPnl(makeBot({ position, futures_leverage: 3 })),
      ).toEqual({
        stopLoss: expect.closeTo(-19.5, 8),
        takeProfit: expect.closeTo(30, 8),
      });
    },
  );

  it.each([
    [BotPosition.LONG, 104],
    [BotPosition.SHORT, 96],
  ])("values the locked %s stop as a profit", (position, locked) => {
    const bot = makeBot({
      position,
      status: BotStatus.ACTIVE,
      trailing: false,
      deal: {
        ...singleBot.deal,
        opening_price: 100,
        stop_loss_price: locked,
      },
    });

    // Editing stop_loss, even to zero, cannot move a locked stop.
    for (const stop_loss of [6.5, 0]) {
      for (const previewStopLossSettings of [false, true]) {
        expect(
          estimateBotExitPnl({ ...bot, stop_loss }, { previewStopLossSettings })
            .stopLoss,
        ).toBeCloseTo(4, 8);
      }
    }
  });

  it.each([
    [BotPosition.LONG, 98],
    [BotPosition.SHORT, 102],
  ])(
    "has no stop estimate for an unarmed %s with a zero stop loss",
    (position, stop) => {
      const bot = makeBot({
        position,
        status: BotStatus.ACTIVE,
        stop_loss: 0,
        deal: {
          ...singleBot.deal,
          opening_price: 100,
          stop_loss_price: stop,
        },
      });

      expect(estimateBotExitPnl(bot).stopLoss).toBeNull();
    },
  );

  it("uses symbol leverage until the bot has an override", () => {
    expect(estimateBotExitPnl(makeBot(), { futuresLeverage: 2 })).toEqual({
      stopLoss: expect.closeTo(-13, 8),
      takeProfit: expect.closeTo(20, 8),
    });
  });

  it("values saved contracts with their multiplier without applying leverage again", () => {
    const bot = makeBot({
      status: BotStatus.ACTIVE,
      futures_leverage: 5,
      deal: { ...singleBot.deal, base_order_size: 200, opening_price: 100 },
    });

    expect(estimateBotExitPnl(bot, { contractMultiplier: 0.01 })).toEqual({
      stopLoss: expect.closeTo(-13, 8),
      takeProfit: expect.closeTo(20, 8),
    });

    expect(estimateBotExitPnl(bot)).toEqual({
      stopLoss: null,
      takeProfit: null,
    });
  });

  it("uses filled entry and saved exit prices rather than the live market price", () => {
    const bot = makeBot({
      status: BotStatus.ACTIVE,
      position: BotPosition.SHORT,
      deal: {
        ...singleBot.deal,
        current_price: 200,
        opening_price: 100,
        base_order_size: 20,
        stop_loss_price: 104,
        take_profit_price: 88,
      },
    });

    expect(estimateBotExitPnl(bot, { contractMultiplier: 0.1 })).toEqual({
      stopLoss: expect.closeTo(-8, 8),
      takeProfit: expect.closeTo(24, 8),
    });

    expect(
      estimateBotExitPnl(bot, {
        contractMultiplier: 0.1,
        previewStopLossSettings: true,
        previewTrailingSettings: true,
      }),
    ).toEqual({
      stopLoss: expect.closeTo(-13, 8),
      takeProfit: expect.closeTo(20, 8),
    });
  });

  it("uses the conditional entry price when valuing saved contracts", () => {
    const bot = makeBot({
      status: BotStatus.PENDING,
      entry_mode: EntryMode.CONDITIONAL_LIMIT,
      entry_price: 50,
      deal: { ...singleBot.deal, base_order_size: 20, current_price: 100 },
    });

    expect(estimateBotExitPnl(bot, { contractMultiplier: 0.1 })).toEqual({
      stopLoss: expect.closeTo(-6.5, 8),
      takeProfit: expect.closeTo(10, 8),
    });
  });

  it("uses spot order spend before entry and filled asset quantity after entry", () => {
    const bot = makeBot({ market_type: MarketType.SPOT });

    expect(estimateBotExitPnl(bot)).toEqual({
      stopLoss: expect.closeTo(-6.5, 8),
      takeProfit: expect.closeTo(10, 8),
    });

    bot.status = BotStatus.ACTIVE;
    bot.deal = { ...bot.deal, opening_price: 100, opening_qty: 2 };

    expect(estimateBotExitPnl(bot)).toEqual({
      stopLoss: expect.closeTo(-13, 8),
      takeProfit: expect.closeTo(20, 8),
    });

    bot.deal = { ...bot.deal, opening_qty: 0, base_order_size: 200 };

    expect(estimateBotExitPnl(bot)).toEqual({
      stopLoss: expect.closeTo(-13, 8),
      takeProfit: expect.closeTo(20, 8),
    });
  });

  it("recalculates an unstarted futures order from edited margin despite a saved size", () => {
    const bot = makeBot({
      pair: "ARCUSDTM",
      futures_leverage: 5,
      fiat_order_size: 74.15,
      stop_loss: 3,
      deal: {
        ...singleBot.deal,
        base_order_size: 13401,
        current_price: 0.027665,
      },
    });

    expect(estimateBotExitPnl(bot).stopLoss).toBeCloseTo(-11.1225, 8);
    bot.fiat_order_size = 37.075;
    expect(estimateBotExitPnl(bot).stopLoss).toBeCloseTo(-5.56125, 8);
  });

  it("keeps submitted contract exposure when the margin field changes", () => {
    const bot = makeBot({
      status: BotStatus.PENDING,
      futures_leverage: 5,
      deal: { ...singleBot.deal, base_order_size: 200, current_price: 100 },
    });

    expect(
      estimateBotExitPnl(bot, { contractMultiplier: 0.01 }).stopLoss,
    ).toBeCloseTo(-13, 8);

    bot.fiat_order_size = 50;

    expect(
      estimateBotExitPnl(bot, { contractMultiplier: 0.01 }).stopLoss,
    ).toBeCloseTo(-13, 8);
  });

  it("estimates the trailing activation threshold when trailing is enabled", () => {
    expect(
      estimateBotExitPnl(makeBot({ trailing: true, trailing_profit: 5 })),
    ).toEqual({
      stopLoss: expect.closeTo(-6.5, 8),
      takeProfit: expect.closeTo(5, 8),
    });
  });

  it("shows unavailable for disabled exits or missing price and size", () => {
    expect(estimateBotExitPnl(makeBot({ stop_loss: 0 }))).toEqual({
      stopLoss: null,
      takeProfit: expect.closeTo(10, 8),
    });

    expect(estimateBotExitPnl(makeBot({ fiat_order_size: 0 }))).toEqual({
      stopLoss: null,
      takeProfit: null,
    });

    expect(
      estimateBotExitPnl(makeBot({ deal: { ...singleBot.deal } })),
    ).toEqual({ stopLoss: null, takeProfit: null });
  });
});
