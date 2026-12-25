import { useCallback, useState, type ReactNode } from "react";
import {
  useFuturesLiquidityQuery,
  useHyperliquidLiquidityQuery,
} from "../../features/kucoinApiSlice";
import { OBI_POLL_INTERVAL_MS } from "../../features/kucoinLiquidity";
import { MicrostructureContext } from "../hooks/useMicrostructureData";
import { useOrderBookHistory } from "../hooks/useOrderBookHistory";

export const MicrostructureProvider = ({
  children,
}: {
  children: ReactNode;
}) => {
  // Keep the last bot symbol collecting across tabs and navigation.
  const [symbol, setSymbol] = useState("");

  const [hyperliquidName, setHyperliquidName] = useState("");

  const selectSymbol = useCallback((next: string, name = "") => {
    setSymbol(next);
    setHyperliquidName(name);
  }, []);

  const polling = {
    pollingInterval: OBI_POLL_INTERVAL_MS,
    skipPollingIfUnfocused: false,
    refetchOnMountOrArgChange: true,
    refetchOnFocus: true,
    refetchOnReconnect: true,
  };

  const kucoin = useFuturesLiquidityQuery(symbol, {
    skip: !symbol || Boolean(hyperliquidName),
    ...polling,
  });

  const hyperliquid = useHyperliquidLiquidityQuery(hyperliquidName, {
    skip: !hyperliquidName,
    ...polling,
  });

  const liquidity = hyperliquidName ? hyperliquid : kucoin;

  const snapshot = liquidity.currentData;

  const orderBookHistory = useOrderBookHistory(
    snapshot,
    Boolean(symbol),
    liquidity.isError,
    symbol,
  );

  return (
    <MicrostructureContext.Provider
      value={{
        symbol,
        hyperliquidName,
        selectSymbol,
        liquidity,
        orderBookHistory,
      }}
    >
      {children}
    </MicrostructureContext.Provider>
  );
};
