import { useMemo } from "react";
import {
  useFuturesRankingsQuery,
  useHyperliquidRankingsQuery,
} from "../../features/kucoinApiSlice";
import { useGetSymbolsQuery } from "../../features/symbolsApiSlice";
import { ExchangeId } from "../../utils/enums";
import { normalizePriceChangePercent } from "../../utils/gainers-losers";

export function useFilteredFuturesRankings() {
  const { data: apiSymbols = [], isLoading: loadingSymbols } =
    useGetSymbolsQuery();

  // The API lists the symbols of the autotrade exchange only.
  const isHyperliquid = apiSymbols[0]?.exchange_id === ExchangeId.HYPERLIQUID;

  const kucoin = useFuturesRankingsQuery(undefined, {
    skip: loadingSymbols || isHyperliquid,
  });

  const hyperliquid = useHyperliquidRankingsQuery(undefined, {
    skip: !isHyperliquid,
  });

  const { data: futuresRankings = [], isLoading: loadingFutures } =
    isHyperliquid ? hyperliquid : kucoin;

  const combined = useMemo(() => {
    const symbolMap = new Map(
      apiSymbols.map((symbol) => [
        isHyperliquid ? symbol.symbol : symbol.id,
        symbol,
      ]),
    );

    return futuresRankings
      .filter((ranking) => symbolMap.has(ranking.symbol))
      .map((ranking) => ({
        ...ranking,
        symbol: symbolMap.get(ranking.symbol).id,
        priceChangePercent: normalizePriceChangePercent(ranking),
        apiSymbol: symbolMap.get(ranking.symbol),
      }));
  }, [apiSymbols, futuresRankings, isHyperliquid]);

  return {
    combined,
    isLoading: loadingSymbols || loadingFutures,
  };
}
