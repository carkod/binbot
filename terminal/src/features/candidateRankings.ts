import type { ISymbol } from "./symbolsApiSlice";

/** Enabled KuCoin USDT symbols whose cooldown has elapsed. */
export function eligibleCandidateSymbols(symbols: ISymbol[], now: number) {
  return symbols
    .filter(
      (symbol) =>
        symbol.active &&
        symbol.exchange_id === "kucoin" &&
        symbol.quote_asset === "USDT" &&
        (symbol.cooldown_start_ts ?? 0) + symbol.cooldown * 1000 <= now,
    )
    .map((symbol) => symbol.id)
    .sort();
}
