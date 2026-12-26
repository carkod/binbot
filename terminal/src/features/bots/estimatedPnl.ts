import {
  entryReferencePrice,
  isTrailingArmed,
  stopLossReferencePrice,
} from "../../utils/charting/editing";
import { BotPosition, BotStatus, MarketType } from "../../utils/enums";
import type { Bot } from "./botInitialState";

/** Gross exit PnL in the pair's quote currency, before fees and slippage. */
export function estimateBotExitPnl(
  bot: Bot,
  {
    contractMultiplier = null,
    futuresLeverage = 1,
    previewStopLossSettings = false,
    previewTrailingSettings = false,
  }: {
    contractMultiplier?: number | null;
    futuresLeverage?: number;
    previewStopLossSettings?: boolean;
    previewTrailingSettings?: boolean;
  } = {},
): { stopLoss: number | null; takeProfit: number | null } {
  const unavailable = { stopLoss: null, takeProfit: null };

  const entryPrice = entryReferencePrice(bot, bot.deal?.current_price ?? 0);

  if (!Number.isFinite(entryPrice) || entryPrice <= 0) return unavailable;

  const baseOrderSize = bot.deal?.base_order_size ?? 0;

  const isOrderPreview =
    bot.status === BotStatus.INACTIVE && !bot.orders?.length;

  let quantity: number;

  if (bot.market_type === MarketType.FUTURES) {
    if (!isOrderPreview && baseOrderSize > 0) {
      if (!Number.isFinite(contractMultiplier) || contractMultiplier <= 0)
        return unavailable;
      // The saved base order is already a leveraged contract quantity.
      quantity = baseOrderSize * contractMultiplier;
    } else {
      quantity =
        (bot.fiat_order_size * (bot.futures_leverage ?? futuresLeverage)) /
        entryPrice;
    }
  } else if (!isOrderPreview && bot.deal?.opening_qty > 0) {
    quantity = bot.deal.opening_qty;
  } else if (!isOrderPreview && baseOrderSize > 0) {
    quantity = baseOrderSize / entryPrice;
  } else {
    if (bot.fiat !== bot.quote_asset) return unavailable;
    quantity = bot.fiat_order_size / entryPrice;
  }

  if (!Number.isFinite(quantity) || quantity <= 0) return unavailable;

  const direction = bot.position === BotPosition.SHORT ? -1 : 1;

  const profitPercentage = bot.trailing ? bot.trailing_profit : bot.take_profit;

  const storedProfitPrice = bot.trailing
    ? bot.deal?.trailing_profit_price
    : bot.deal?.take_profit_price;

  // The stop sits at the budgeted stop_loss from its reference; the loss is
  // still measured from the entry reference (the fill once filled).
  const stopBase = stopLossReferencePrice(bot, bot.deal?.current_price ?? 0);

  // An armed trail has locked its stop, which stop_loss no longer sets.
  const trailingArmed = isTrailingArmed(bot);

  const stopPrice =
    previewStopLossSettings && !trailingArmed
      ? stopBase * (1 - (direction * bot.stop_loss) / 100)
      : bot.deal?.stop_loss_price ||
        stopBase * (1 - (direction * bot.stop_loss) / 100);

  const profitPrice = previewTrailingSettings
    ? entryPrice * (1 + (direction * profitPercentage) / 100)
    : storedProfitPrice ||
      entryPrice * (1 + (direction * profitPercentage) / 100);

  return {
    stopLoss:
      (trailingArmed || bot.stop_loss > 0) &&
      Number.isFinite(stopPrice) &&
      stopPrice > 0
        ? (stopPrice - entryPrice) * quantity * direction
        : null,
    takeProfit:
      profitPercentage > 0 && Number.isFinite(profitPrice) && profitPrice > 0
        ? (profitPrice - entryPrice) * quantity * direction
        : null,
  };
}
