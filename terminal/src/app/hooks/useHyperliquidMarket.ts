import { useGetSettingsQuery } from "../../features/autotradeApiSlice";
import { useGetHyperliquidNameQuery } from "../../features/symbolsApiSlice";
import { ExchangeId } from "../../utils/enums";

/**
 * Whether a bot trades on Hyperliquid, and what Hyperliquid calls its pair.
 * A saved bot keeps its own exchange after the settings change. The name is
 * undefined while it loads, and `isReady` is false until the exchange, and the
 * name if one is needed, are known.
 */
export function useHyperliquidMarket(bot: {
  pair: string;
  exchange_id?: ExchangeId;
}) {
  const { data: settings } = useGetSettingsQuery();

  const exchange = bot.exchange_id ?? settings?.exchange_id;

  const isHyperliquid = exchange === ExchangeId.HYPERLIQUID;

  const { currentData: name } = useGetHyperliquidNameQuery(bot.pair, {
    skip: !isHyperliquid || !bot.pair,
  });

  return {
    exchange,
    isHyperliquid,
    name,
    isReady: Boolean(exchange && (!isHyperliquid || name)),
  };
}
