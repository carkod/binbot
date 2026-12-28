import {
  Alert,
  Box,
  Card,
  Group,
  SegmentedControl,
  SimpleGrid,
  Text,
  Title,
  useMantineTheme,
} from "@mantine/core";
import { motion } from "motion/react";
import { useMemo, useState } from "react";
import type { ReactNode } from "react";
import { useNavigate } from "react-router";
import { eligibleCandidateSymbols } from "../../features/candidateRankings";
import {
  useFuturesMarketActivityQuery,
  type FastestMoversSnapshot,
  type FuturesMarketActivityEntry,
} from "../../features/marketApiSlice";
import {
  MAX_RANK_GAP_MS,
  rankCandidates,
} from "../../features/rankAcceleration";
import { useGetSymbolsQuery } from "../../features/symbolsApiSlice";
import {
  BinanceKlineIntervals,
  ExchangeId,
  MarketType,
} from "../../utils/enums";
import { chartRevealVariants } from "../../utils/motion";
import { formatTimestamp } from "../../utils/time";
import { useRankAcceleration } from "../hooks/useRankAcceleration";
import CardLoadingSpinner from "./CardLoadingSpinner";
import PlotlyChart from "./PlotlyChart";

/** Two missed cron runs: the newest stored boundary is over 35 minutes old. */
const MAX_ACTIVITY_AGE_MS = 35 * 60 * 1000;

type TurnoverActivity = FuturesMarketActivityEntry & {
  relative_turnover: number;
  turnover_15m: number;
  turnover_baseline: number;
};

const hasTurnover = (
  row: FuturesMarketActivityEntry,
): row is TurnoverActivity =>
  row.relative_turnover !== null &&
  row.turnover_15m !== null &&
  row.turnover_baseline !== null;

/** The two windows that the API calculates open-interest metrics for. */
type OpenInterestWindow =
  BinanceKlineIntervals.FIFTEEN_MINUTES | BinanceKlineIntervals.ONE_HOUR;

/** Growth and acceleration for the selected window only: a gap in the other
 * window's history does not hide this one. */
const openInterestWindow = (
  row: FuturesMarketActivityEntry,
  window: OpenInterestWindow,
) => {
  const fifteenMinutes = window === BinanceKlineIntervals.FIFTEEN_MINUTES;

  const growth = fifteenMinutes ? row.oi_growth_15m : row.oi_growth_1h;

  const acceleration = fifteenMinutes
    ? row.oi_acceleration_15m
    : row.oi_acceleration_1h;

  return growth === null || acceleration === null
    ? []
    : [{ symbol: row.symbol, growth, acceleration }];
};

interface RankingBar {
  symbol: string;
  label: string;
  value: number;
  text: string;
  detail: string;
  color: string;
}

function RankingChart({
  title,
  description,
  axis,
  rows,
  loading,
  message,
  controls,
  footer,
}: {
  title: string;
  description: string;
  axis: string;
  rows: RankingBar[];
  loading?: boolean;
  message?: string;
  controls?: ReactNode;
  footer?: ReactNode;
}) {
  const navigate = useNavigate();

  if (loading) return <CardLoadingSpinner label={title.toLowerCase()} />;

  return (
    <motion.div
      initial="hidden"
      animate="visible"
      variants={chartRevealVariants}
    >
      <Card mb="md">
        <Group justify="space-between" mb="xs">
          <Title order={4}>{title}</Title>

          {controls}
        </Group>

        <Text size="sm" c="dimmed" mb="sm">
          {description}
        </Text>

        {message && (
          <Alert color="warning" mb="sm">
            {message}
          </Alert>
        )}

        {rows.length ? (
          <PlotlyChart
            data={[
              {
                type: "bar",
                orientation: "h",
                x: rows.map((row) => row.value),
                y: rows.map((row) => row.label),
                customdata: rows.map((row) => row.symbol),
                text: rows.map((row) => row.text),
                textposition: "auto",
                hovertext: rows.map((row) => row.detail),
                hovertemplate: "%{y}<br>%{hovertext}<extra></extra>",
                marker: { color: rows.map((row) => row.color) },
              },
            ]}
            layout={{
              autosize: true,
              height: 400,
              margin: { t: 10, l: 130, r: 35, b: 55 },
              xaxis: {
                title: { text: axis },
                zeroline: true,
                automargin: true,
              },
              yaxis: {
                autorange: "reversed",
                automargin: true,
                type: "category",
              },
              showlegend: false,
            }}
            config={{ responsive: true, displayModeBar: false }}
            style={{ width: "100%" }}
            useResizeHandler={true}
            onClick={(event: { points: { customdata: string }[] }) => {
              const symbol = event.points[0]?.customdata;

              if (symbol)
                navigate(`/bots/futures/new/${encodeURIComponent(symbol)}`);
            }}
          />
        ) : (
          <Text c="dimmed" py="lg">
            No candidates with comparable history yet.
          </Text>
        )}

        <Box mt="sm">{footer}</Box>
      </Card>
    </motion.div>
  );
}

export default function CandidateRankingCharts({
  fastestMovers,
}: {
  fastestMovers: FastestMoversSnapshot | undefined;
}) {
  const theme = useMantineTheme();

  const {
    data: symbols,
    isLoading: loadingSymbols,
    isError: symbolsError,
  } = useGetSymbolsQuery(
    { market_type: MarketType.FUTURES, active: true },
    { pollingInterval: 5 * 60 * 1000 },
  );

  const eligible = useMemo(
    () => eligibleCandidateSymbols(symbols ?? [], Date.now()),
    [symbols],
  );

  // The market breadth cron stores each closed 15m candle a few minutes
  // after its boundary.
  // Binbot collects closed-candle turnover and open interest from KuCoin only.
  const hasActivity = symbols?.[0]?.exchange_id !== ExchangeId.HYPERLIQUID;

  const {
    data: activity,
    isLoading,
    isFetching,
    isError,
  } = useFuturesMarketActivityQuery(undefined, {
    skip: !hasActivity,
    pollingInterval: 5 * 60 * 1000,
  });

  const eligibleActivity = useMemo(() => {
    const allowed = new Set(eligible);

    return (activity?.symbols ?? []).filter((row) => allowed.has(row.symbol));
  }, [activity, eligible]);

  const [oiWindow, setOiWindow] = useState<OpenInterestWindow>(
    BinanceKlineIntervals.FIFTEEN_MINUTES,
  );

  const [rankMetric, setRankMetric] = useState("change");

  const previous = useRankAcceleration(fastestMovers);

  const rankRows = fastestMovers
    ? rankCandidates(fastestMovers, previous, eligible)
    : [];

  const comparable =
    previous &&
    Date.parse(fastestMovers?.recorded_at) - Date.parse(previous.recorded_at) <=
      MAX_RANK_GAP_MS;

  const sourceMessage = symbolsError
    ? "Eligible symbols could not be loaded."
    : isError
      ? "Market activity could not be loaded. The next refresh will retry."
      : symbols && !eligible.length
        ? "No eligible futures symbols."
        : activity && !activity.as_of
          ? "Waiting for the first stored 15m candle."
          : activity?.as_of &&
              Date.now() - Date.parse(activity.as_of) > MAX_ACTIVITY_AGE_MS
            ? "Stored market activity is stale. Check the market breadth cron."
            : undefined;

  const coverage = (count: number) => (
    <Text size="xs" c="dimmed">
      Coverage: {count}/{eligible.length} eligible contracts
      {activity?.as_of && ` · As of ${formatTimestamp(activity.as_of)}`}
      {isFetching && " · Refreshing…"}
    </Text>
  );

  const turnoverActivity = eligibleActivity.filter(hasTurnover);

  const turnoverRows: RankingBar[] = [...turnoverActivity]
    .sort((a, b) => b.relative_turnover - a.relative_turnover)
    .slice(0, 10)
    .map((row) => ({
      symbol: row.symbol,
      label: row.symbol,
      value: row.relative_turnover,
      text: `${row.relative_turnover.toFixed(2)}×`,
      detail: `Turnover: ${row.turnover_15m.toLocaleString()} USDT<br>Baseline: ${row.turnover_baseline.toLocaleString()} USDT<br>Candle price: ${row.candle_price_change === null ? "Unavailable" : `${row.candle_price_change.toFixed(2)}%`}`,
      color:
        row.candle_price_change === null
          ? theme.colors.gray[5]
          : row.candle_price_change >= 0
            ? theme.colors.success[5]
            : theme.colors.danger[5],
    }));

  const openInterestActivity = eligibleActivity.flatMap((row) =>
    openInterestWindow(row, oiWindow),
  );

  const oiRows: RankingBar[] = [...openInterestActivity]
    .sort((a, b) => b.acceleration - a.acceleration)
    .slice(0, 10)
    .map(({ symbol, growth, acceleration }) => ({
      symbol,
      label: symbol,
      value: acceleration,
      text: `${acceleration.toFixed(2)} pp`,
      detail: `OI growth: ${growth.toFixed(2)}%<br>Acceleration: ${acceleration.toFixed(2)} pp`,
      color: growth >= 0 ? theme.colors.success[5] : theme.colors.danger[5],
    }));

  const ranks: RankingBar[] = rankRows
    .filter((row) => rankMetric === "change" || row.rankClimb !== null)
    .sort((a, b) => (rankMetric === "climb" ? b.rankClimb - a.rankClimb : 0))
    .map((row) => ({
      symbol: row.symbol,
      label: `${row.side} #${row.rank} ${row.symbol}`,
      value:
        rankMetric === "change" ? row.price_change_1h_percent : row.rankClimb,
      text:
        rankMetric === "change"
          ? `${row.price_change_1h_percent.toFixed(2)}%`
          : `${row.rankClimb > 0 ? "+" : ""}${row.rankClimb}`,
      detail: `1h price: ${row.price_change_1h_percent.toFixed(2)}%<br>${row.rankClimb !== null ? `Rank climb: ${row.rankClimb > 0 ? "+" : ""}${row.rankClimb}` : row.newlyRanked ? "New in this side’s top 10" : "Waiting for a previous snapshot"}`,
      color:
        row.side === "Rising"
          ? theme.colors.success[5]
          : theme.colors.danger[5],
    }));

  return (
    <>
      {!hasActivity && (
        <Text c="dimmed" mb="md">
          Relative turnover and open-interest rankings are available for KuCoin
          only.
        </Text>
      )}

      {hasActivity && (
        <SimpleGrid cols={{ base: 1, lg: 2 }}>
          <RankingChart
            title="Relative turnover"
            axis="Turnover / own 24h baseline (×)"
            description="Latest completed 15m USDT turnover divided by the mean of the preceding 96 candles. Green/red shows that candle’s price direction. Confirm a break or retest."
            rows={turnoverRows}
            loading={loadingSymbols || isLoading}
            message={sourceMessage}
            footer={coverage(turnoverActivity.length)}
          />

          <RankingChart
            title="Open-interest acceleration"
            axis="Change in OI growth (percentage points)"
            description="OI growth minus the preceding equal window’s growth. Green/red shows increasing/decreasing OI, not trade direction. Use price and flow to assess direction."
            rows={oiRows}
            loading={loadingSymbols || isLoading}
            controls={
              <SegmentedControl
                aria-label="Open-interest window"
                value={oiWindow}
                onChange={(value) => setOiWindow(value as OpenInterestWindow)}
                data={[
                  {
                    label: "15m",
                    value: BinanceKlineIntervals.FIFTEEN_MINUTES,
                  },
                  { label: "1h", value: BinanceKlineIntervals.ONE_HOUR },
                ]}
              />
            }
            message={sourceMessage}
            footer={coverage(openInterestActivity.length)}
          />
        </SimpleGrid>
      )}

      <RankingChart
        title="Ranks 6–10 and rank acceleration"
        axis={
          rankMetric === "change"
            ? "One-hour price change (%)"
            : "Places climbed toward #1"
        }
        description="The next five hourly movers on each side. Rank climb compares consecutive snapshots observed in this browser; positive means closer to #1 on the same side."
        controls={
          <SegmentedControl
            aria-label="Rank metric"
            value={rankMetric}
            onChange={(value) => setRankMetric(String(value))}
            data={[
              { label: "1h change", value: "change" },
              { label: "Rank climb", value: "climb" },
            ]}
          />
        }
        rows={ranks}
        loading={loadingSymbols}
        message={
          symbolsError
            ? sourceMessage
            : !fastestMovers?.comparison_at
              ? "Waiting for the hourly movers feed."
              : Date.now() - Date.parse(fastestMovers.recorded_at) >
                  MAX_RANK_GAP_MS
                ? "Hourly movers snapshot is stale."
                : !comparable
                  ? "Rank comparison warms up after the next distinct snapshot (at most 30 minutes apart)."
                  : undefined
        }
        footer={
          <Text size="xs" c="dimmed">
            {fastestMovers?.recorded_at &&
              `As of ${formatTimestamp(fastestMovers.recorded_at)}`}

            {comparable &&
              ` · Compared with ${formatTimestamp(previous.recorded_at)}`}

            {rankRows.some((row) => row.newlyRanked) &&
              " · New top-10 entrants have no measured rank climb."}
          </Text>
        }
      />
    </>
  );
}
