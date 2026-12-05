import { Text } from "@mantine/core";
import { useCvdSymbolQuery } from "../../features/marketApiSlice";
import StoredCvdCard from "./StoredCvdCard";

const SymbolCvdCard = ({
  symbol,
  enabled,
}: {
  symbol: string;
  enabled: boolean;
}) => {
  const supportsCvd = symbol.toUpperCase().endsWith("USDTM");

  const { currentData, isFetching, isError, error } = useCvdSymbolQuery(
    symbol,
    {
      skip: !enabled || !symbol || !supportsCvd,
      pollingInterval: 30000,
      refetchOnMountOrArgChange: true,
      refetchOnFocus: true,
      refetchOnReconnect: true,
    },
  );

  if (!enabled || !symbol) {
    return <Text>Enter a symbol</Text>;
  }
  if (
    !supportsCvd ||
    (isError && error && "status" in error && error.status === 404)
  ) {
    return <Text c="dimmed">CVD data not available for {symbol}.</Text>;
  }
  return (
    <StoredCvdCard
      embedded
      symbol={symbol}
      result={currentData}
      isLoading={!currentData && isFetching}
      isError={isError}
    />
  );
};

export default SymbolCvdCard;
