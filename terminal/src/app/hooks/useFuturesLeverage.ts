import { useGetSettingsQuery } from "../../features/autotradeApiSlice";
import type { Bot } from "../../features/bots/botInitialState";
import { useGetOneSymbolQuery } from "../../features/symbolsApiSlice";
import { MarketType } from "../../utils/enums";
import { useSymbolData } from "../hooks";

// Same bound as the bot table's leverage constraint in the API.
const MAX_BOT_LEVERAGE = 5;

/**
 * The leverage a futures bot will trade at, and the most its market allows.
 * A saved bot keeps its own exchange after the settings change. A bot with no
 * leverage inherits the symbol default, capped as the API caps it on creation.
 */
export function useFuturesLeverage(bot: Bot) {
  const { futuresLeverage } = useSymbolData();

  const { data: settings } = useGetSettingsQuery();

  const { currentData: symbol } = useGetOneSymbolQuery(
    { pair: bot.pair, exchangeId: bot.exchange_id ?? settings?.exchange_id },
    { skip: !bot.pair || bot.market_type !== MarketType.FUTURES },
  );

  const maxLeverage = Math.min(
    symbol?.max_leverage ?? MAX_BOT_LEVERAGE,
    MAX_BOT_LEVERAGE,
  );

  return {
    leverage: bot.futures_leverage ?? Math.min(futuresLeverage, maxLeverage),
    maxLeverage,
  };
}
