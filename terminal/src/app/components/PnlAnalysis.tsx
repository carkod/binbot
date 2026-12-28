import { Card, Grid, Text, Title } from "@mantine/core";
import { selectBot } from "../../features/bots/botSlice";
import { estimateBotExitPnl } from "../../features/bots/estimatedPnl";
import { useFuturesContractQuery } from "../../features/kucoinApiSlice";
import { MarketType } from "../../utils/enums";
import { isPositiveFinite } from "../../utils/math";
import { useAppSelector } from "../hooks";
import { useFuturesLeverage } from "../hooks/useFuturesLeverage";
import { useHyperliquidMarket } from "../hooks/useHyperliquidMarket";

export default function PnlAnalysis() {
  const { bot, previewStopLossSettings, previewTrailingSettings } =
    useAppSelector(selectBot);

  const { leverage } = useFuturesLeverage(bot);

  const isFutures = bot.market_type === MarketType.FUTURES;

  const { isHyperliquid } = useHyperliquidMarket(bot);

  const { currentData: contract } = useFuturesContractQuery(bot.pair, {
    skip:
      isHyperliquid || !isFutures || !bot.pair || !bot.deal?.base_order_size,
  });

  const estimates = estimateBotExitPnl(bot, {
    // Hyperliquid sizes are in coins, not contracts.
    contractMultiplier: isHyperliquid ? 1 : contract?.multiplier,
    futuresLeverage: leverage,
    previewStopLossSettings,
    previewTrailingSettings,
  });

  const currency = !isFutures
    ? bot.quote_asset
    : isHyperliquid
      ? "USDC"
      : "USDT";

  return (
    <Card mb="md">
      <Title order={5} mb="sm">
        Estimated PnL
      </Title>

      {[
        { label: "Stop loss", value: estimates.stopLoss },
        { label: "Take profit", value: estimates.takeProfit },
      ].map(({ label, value }) => (
        <Grid key={label} mb="sm">
          <Grid.Col span={6}>{label}</Grid.Col>

          <Grid.Col span={6} ta="right">
            <Text
              fw={700}
              c={
                isPositiveFinite(value ?? 0)
                  ? "success.8"
                  : value < 0
                    ? "danger.8"
                    : undefined
              }
            >
              {value === null
                ? "\u00A0"
                : `${value > 0 ? "+" : ""}${value.toFixed(2)} ${currency}`}
            </Text>
          </Grid.Col>
        </Grid>
      ))}

      <Text size="xs" c="dimmed">
        Based on base order size and entry price. Excludes fees and slippage.
        {bot.trailing && " Take profit estimates PnL at trailing activation."}
      </Text>
    </Card>
  );
}
