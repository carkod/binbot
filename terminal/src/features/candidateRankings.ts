import { ExchangeId, QuoteAsset } from "../utils/enums";
import type { ISymbol } from "./symbolsApiSlice";

const RANKED_QUOTE: Record<string, string> = {
  [ExchangeId.KUCOIN]: QuoteAsset.USDT,
  [ExchangeId.HYPERLIQUID]: QuoteAsset.USDC,
};

/** Enabled KuCoin USDT and Hyperliquid USDC symbols whose cooldown has elapsed. */
export function eligibleCandidateSymbols(symbols: ISymbol[], now: number) {
  return symbols
    .filter(
      (symbol) =>
        symbol.active &&
        symbol.quote_asset === RANKED_QUOTE[symbol.exchange_id] &&
        (symbol.cooldown_start_ts ?? 0) + symbol.cooldown * 1000 <= now,
    )
    .map((symbol) => symbol.id)
    .sort();
}
