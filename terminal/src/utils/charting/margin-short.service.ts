import { entryReferencePrice, stopLossReferencePrice } from "./editing";
import { type Bot } from "../../features/bots/botInitialState";
import { BotStatus, EntryMode } from "../enums";
import { dealColors } from "../../utils/charting/index";
import type { OrderLine } from "./index.d";

export default function marginTrading(
  bot: Bot,
  currentPrice: number,
  previewTrailingSettings = false,
  previewStopLossSettings = false,
  previewTrailingDeviationSettings = false,
): OrderLine[] {
  const quoteAsset = bot.quote_asset;

  let totalOrderLines: OrderLine[] = [];

  const qtyText = bot.deal ? String(bot.deal.opening_qty) : "";

  const price = entryReferencePrice(
    bot,
    currentPrice || bot.deal.current_price,
  );

  const baseOrderSize =
    bot.deal.base_order_size > 0
      ? bot.deal.base_order_size
      : bot.fiat_order_size;

  const conditionalEntry =
    bot.entry_mode === EntryMode.CONDITIONAL_LIMIT &&
    bot.entry_price > 0 &&
    (bot.status === BotStatus.INACTIVE || bot.status === BotStatus.PENDING);

  if ((baseOrderSize > 0 && currentPrice) || conditionalEntry) {
    if (bot.deal.closing_price > 0) {
      // Completed bot
      totalOrderLines.push({
        id: "base_order",
        text: "Base (Margin sell)",
        tooltip: [
          bot.status,
          `${
            bot.deal.opening_qty && bot.deal.opening_qty > 0
              ? `${bot.deal.opening_qty} ${quoteAsset}`
              : ""
          }`,
        ],
        quantity: `${qtyText} ${quoteAsset}`,
        price: bot.deal.opening_price,
        color: dealColors.base_order,
      });
    } else {
      // if no closing_price
      // bot inactive: currentPrice, bot active: opening_price
      totalOrderLines.push({
        id: "base_order",
        text: "Base (Margin sell)",
        tooltip: [
          bot.status,
          `${
            bot.deal.opening_qty && bot.deal.opening_qty > 0
              ? `${bot.deal.opening_qty} ${quoteAsset}`
              : ""
          }`,
        ],
        quantity: `${qtyText} ${quoteAsset}`,
        price: price,
        color: dealColors.base_order,
      });
    }

    if (bot.trailing && bot.status === BotStatus.ACTIVE) {
      const trailingProfitPrice = previewTrailingSettings
        ? price * (1 - bot.trailing_profit / 100)
        : bot.deal.trailing_profit_price;

      if (trailingProfitPrice > 0) {
        totalOrderLines.push({
          id: "trailing_profit",
          text: `Trail profit ${bot.trailing_profit}%`,
          tooltip: [bot.status, " Trace upward profit"],
          quantity: `${qtyText} ${quoteAsset}`,
          price: trailingProfitPrice,
          color: dealColors.trailing_profit,
        });
      }

      if (
        previewTrailingSettings ||
        previewTrailingDeviationSettings ||
        bot.deal.trailing_stop_loss_price > 0
      ) {
        totalOrderLines.push({
          id: "trailing_stop_loss",
          text: `Trailing stop loss -${bot.trailing_deviation}%`,
          tooltip: [bot.status, " Sell order when prices drop here"],
          quantity: `${qtyText} ${quoteAsset}`,
          price:
            previewTrailingSettings || previewTrailingDeviationSettings
              ? trailingProfitPrice * (1 + bot.trailing_deviation / 100)
              : bot.deal.trailing_stop_loss_price,
          color: dealColors.trailing_stop_loss,
        });
      }
    } else if (
      bot.status === BotStatus.COMPLETED &&
      bot.deal.closing_price > 0
    ) {
      // completed bot
      totalOrderLines.push({
        id: "trailing_profit",
        text: `Trail profit ${bot.trailing_profit}%`,
        tooltip: [bot.status, " Breakpoint to increase Take profit"],
        quantity: `${qtyText} ${quoteAsset}`,
        price: bot.deal.trailing_profit_price,
        color: dealColors.trailing_profit,
        lineStyle: 2,
      });
      if (bot.deal.trailing_stop_loss_price > 0) {
        totalOrderLines.push({
          id: "trailing_stop_loss",
          text: `Trailing stop loss -${bot.trailing_deviation}%`,
          tooltip: [bot.status, " Sell order when prices drop here"],
          quantity: `${bot.deal.opening_qty || baseOrderSize} ${quoteAsset}`,
          price: bot.deal.trailing_stop_loss_price,
          color: dealColors.trailing_stop_loss,
        });
      }
    } else if (
      (bot.status === BotStatus.INACTIVE || bot.status === BotStatus.PENDING) &&
      bot.trailing &&
      (previewTrailingSettings ||
        previewTrailingDeviationSettings ||
        (bot.trailing_deviation > 0 && bot.trailing_profit > 0))
    ) {
      // Preview the short's trailing levels below the base order.
      const trailingProfitPrice = price * (1 - bot.trailing_profit / 100);

      totalOrderLines.push({
        id: "trailing_profit",
        text: `Trailing profit ${bot.trailing_profit}%`,
        tooltip: [bot.status, " Breakpoint to increase trailing profit"],
        quantity: `${qtyText} ${quoteAsset}`,
        price: trailingProfitPrice,
        color: dealColors.trailing_profit,
        lineStyle: 2,
      });
      totalOrderLines.push({
        id: "trailing_stop_loss",
        text: `Trailing stop loss -${bot.trailing_deviation}%`,
        tooltip: [bot.status, " Buy back when prices rise here"],
        quantity: `${bot.deal.opening_qty || baseOrderSize} ${quoteAsset}`,
        price: trailingProfitPrice * (1 + bot.trailing_deviation / 100),
        color: dealColors.trailing_stop_loss,
      });
    }
  }

  if (
    !bot.trailing &&
    bot.take_profit > 0 &&
    price > 0 &&
    (bot.status !== BotStatus.COMPLETED || bot.deal.take_profit_price > 0)
  ) {
    const takeProfitPrice =
      previewTrailingSettings || bot.status === BotStatus.INACTIVE
        ? price * (1 - bot.take_profit / 100)
        : bot.deal.take_profit_price || price * (1 - bot.take_profit / 100);

    totalOrderLines.push({
      id: "take_profit",
      text: `Take profit ${bot.take_profit}% (Margin)`,
      tooltip: [bot.status, " Buy back Order "],
      quantity: `${qtyText} ${quoteAsset}`,
      price: takeProfitPrice,
      color: dealColors.take_profit,
    });
  }

  if (bot.stop_loss > 0 || previewStopLossSettings) {
    const stopBase = stopLossReferencePrice(
      bot,
      currentPrice || bot.deal.current_price,
    );

    const stopLossPrice = previewStopLossSettings
      ? stopBase * (1 + bot.stop_loss / 100)
      : bot.deal.stop_loss_price || stopBase * (1 + bot.stop_loss / 100);

    totalOrderLines.push({
      id: "stop_loss",
      text: `Stop Loss ${bot.stop_loss}%`,
      tooltip: [bot.status, " Buy back order "],
      quantity: `${qtyText} ${quoteAsset}`,
      price: stopLossPrice, // buy_profit * take_profit%
      color: dealColors.stop_loss,
    });
  }

  return totalOrderLines;
}
