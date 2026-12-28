import type { Bot } from "../../features/bots/botInitialState";
import { BotPosition, BotStatus, EntryMode, MarketType } from "../enums";

export type OrderLineField =
  | "stop_loss"
  | "entry_price"
  | "take_profit"
  | "trailing_profit"
  | "trailing_deviation";

export type ChartEditField = OrderLineField | "entry_expires_at";

export function canEditConditionalEntry(bot: Bot): boolean {
  return (
    bot.market_type === MarketType.FUTURES &&
    bot.entry_mode === EntryMode.CONDITIONAL_LIMIT &&
    bot.status === BotStatus.INACTIVE &&
    !bot.orders?.length
  );
}

export const fieldOrderLines: Record<OrderLineField, string> = {
  stop_loss: "stop_loss",
  entry_price: "base_order",
  take_profit: "take_profit",
  trailing_profit: "trailing_profit",
  trailing_deviation: "trailing_stop_loss",
};

export function entryReferencePrice(bot: Bot, currentPrice: number): number {
  return (
    bot.deal?.opening_price ||
    (bot.entry_mode === EntryMode.CONDITIONAL_LIMIT ? bot.entry_price : 0) ||
    currentPrice
  );
}

/**
 * True when deal.stop_loss_price is the trailing stop, as Binbot decides it: a
 * stop loss sits on the loss side of the fill and a trail only arms in profit.
 */
export function isTrailingArmed(bot: Bot): boolean {
  const fill = bot.deal?.opening_price ?? 0;

  const stop = bot.deal?.stop_loss_price ?? 0;

  const direction = bot.position === BotPosition.SHORT ? -1 : 1;

  return fill > 0 && stop > 0 && (stop - fill) * direction > 0;
}

/**
 * Price the budgeted stop_loss percent is measured from, as Binbot measures it:
 * entry_price for a planned immediate entry, unless the fill is already beyond
 * that invalidation; otherwise the entry reference. take_profit and trailing
 * stay relative to the entry reference.
 */
export function stopLossReferencePrice(bot: Bot, currentPrice: number): number {
  const fill = bot.deal?.opening_price ?? 0;

  if (
    (bot.entry_mode ?? EntryMode.IMMEDIATE) === EntryMode.IMMEDIATE &&
    bot.entry_price &&
    bot.stop_loss > 0
  ) {
    const direction = bot.position === BotPosition.SHORT ? -1 : 1;

    const invalidation =
      bot.entry_price * (1 - (direction * bot.stop_loss) / 100);

    if (fill <= 0 || (fill - invalidation) * direction > 0)
      return bot.entry_price;
  }

  return entryReferencePrice(bot, currentPrice);
}

export function percentageFromOrderLine(
  field: Exclude<OrderLineField, "entry_price">,
  price: number,
  reference: number,
  position: BotPosition,
): number | null {
  if (
    !Number.isFinite(price) ||
    price <= 0 ||
    !Number.isFinite(reference) ||
    reference <= 0
  )
    return null;

  const direction = position === BotPosition.SHORT ? -1 : 1;

  const percentage =
    100 *
    direction *
    (field === "trailing_profit" || field === "take_profit"
      ? price / reference - 1
      : 1 - price / reference);

  return percentage >= 0 && percentage < 100
    ? Math.round(percentage * 1e8) / 1e8
    : null;
}
