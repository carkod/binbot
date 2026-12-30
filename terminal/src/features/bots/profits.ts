import { BotPosition, BotStatus } from "../../utils/enums";
import { roundDecimals } from "../../utils/math";
import { type Bot } from "./botInitialState";

export function getProfit(
  base_price: number,
  current_price: number,
  position = BotPosition.LONG,
  qty = 1,
) {
  if (base_price && current_price && qty) {
    const costBasis = base_price * qty;

    let realizedPnl = (current_price - base_price) * qty;

    if (position === BotPosition.SHORT) {
      realizedPnl = realizedPnl * -1;
    }

    const percent = (realizedPnl / costBasis) * 100;

    return parseFloat(percent.toFixed(2));
  }

  return 0;
}

/**
 * This function calculates the profit (not including commissions/fees)
 * for a single bot, namely the BotForm and TestBotForm components
 * by using input data from that individual bot as opposed to computeTotalProfit
 * function which uses an accumulator function to aggregate all profits of all bots
 */
export function computeSingleBotProfit(
  bot: Bot,
  realTimeCurrPrice: number = 0,
) {
  if (!bot?.deal) {
    return 0;
  }

  const base_order_size =
    bot.deal.base_order_size && bot.deal.base_order_size > 0
      ? bot.deal.base_order_size
      : bot.fiat_order_size;

  if (base_order_size <= 0) {
    return 0;
  }

  if (bot.deal.opening_price > 0) {
    // 1. closing price, 2. real time price, 3. deal current price
    const currentPrice =
      bot.deal.closing_price > 0
        ? bot.deal.closing_price
        : realTimeCurrPrice > 0
          ? realTimeCurrPrice
          : bot.deal.current_price;

    const buyPrice = bot.deal.opening_price;

    if (currentPrice > 0) {
      const qty =
        bot.deal.closing_price > 0 && bot.deal.closing_qty > 0
          ? bot.deal.closing_qty
          : 1;

      const profitChange = getProfit(buyPrice, currentPrice, bot.position, qty);

      return roundDecimals(profitChange, 2);
    }

    return 0;
  }

  if (bot.deal.closing_price > 0) {
    // Completed margin short
    const profitChange = getProfit(
      bot.deal.opening_price,
      bot.deal.closing_price,
      bot.position,
      bot.deal.closing_qty,
    );

    return roundDecimals(profitChange, 2);
  }

  // Not completed margin_short
  const closePrice =
    bot.deal.closing_price > 0
      ? bot.deal.closing_price
      : realTimeCurrPrice || bot.deal.current_price;

  if (closePrice === 0) {
    return 0;
  }

  const profitChange = getProfit(
    bot.deal.opening_price,
    closePrice,
    bot.position,
  );

  return roundDecimals(profitChange, 2);
}

/**
 * PnL of a closed futures position in fiat and as a percent of its entry
 * value, after fees and funding. Leverage does not change it. Quantities are
 * in the coin, as on Hyperliquid (contract multiplier 1).
 */
export function computeNetPnl(bot: Bot) {
  const {
    opening_price,
    closing_price,
    closing_qty,
    total_commissions,
    total_funding = 0,
  } = bot.deal;

  if (!opening_price || !closing_price || !closing_qty) return null;

  const direction = bot.position === BotPosition.SHORT ? -1 : 1;

  const amount =
    direction * (closing_price - opening_price) * closing_qty -
    total_commissions +
    total_funding;

  return {
    amount,
    percent: roundDecimals((amount / (opening_price * closing_qty)) * 100, 2),
  };
}

/** A paper card's profit: net of fees and funding once the trade has closed. */
export function computePaperBotProfit(bot: Bot) {
  const netPnl = bot.status === BotStatus.COMPLETED ? computeNetPnl(bot) : null;

  return netPnl?.percent ?? computeSingleBotProfit(bot);
}

/** Sum of each bot's card profit, ignoring position size. */
export function computeTotalProfit(
  bots: Bot[] = [],
  cardProfit: (bot: Bot) => number = computeSingleBotProfit,
) {
  const totalProfit = bots.reduce(
    (accumulator, bot) => accumulator + cardProfit(bot),
    0,
  );

  return roundDecimals(totalProfit, 2);
}

/** Winning bots minus losing bots, by card profit. Break-even bots do not count. */
export function computeBotNetCount(
  bots: Bot[] = [],
  cardProfit: (bot: Bot) => number = computeSingleBotProfit,
) {
  return bots.reduce(
    (netCount, bot) => netCount + Math.sign(cardProfit(bot)),
    0,
  );
}
