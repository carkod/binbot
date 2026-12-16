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
import { useCandidateRankingsQuery } from "../../features/kucoinApiSlice";
import type { FastestMoversSnapshot } from "../../features/marketApiSlice";
import {
  MAX_RANK_GAP_MS,
  rankCandidates,
} from "../../features/rankAcceleration";
import { useGetSymbolsQuery } from "../../features/symbolsApiSlice";
import { MarketType } from "../../utils/enums";
import { chartRevealVariants } from "../../utils/motion";
import { formatTimestamp } from "../../utils/time";
import { useCandidateWindow } from "../hooks/useCandidateWindow";
import { useRankAcceleration } from "../hooks/useRankAcceleration";
import CardLoadingSpinner from "./CardLoadingSpinner";
import PlotlyChart from "./PlotlyChart";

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

  // One scan per 15-minute window, shared by every open tab.
  const scanWindow = useCandidateWindow();

  const eligible = useMemo(
    () => eligibleCandidateSymbols(symbols ?? [], Date.now()),
    [symbols],
  );

  const {
    currentData: data,
    isLoading,
    isFetching,
    isError,
  } = useCandidateRankingsQuery(
    { symbols: eligible, asOf: scanWindow },
    { skip: !symbols || !eligible.length || symbolsError },
  );

  const [oiWindow, setOiWindow] = useState("15m");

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
      ? "KuCoin scan failed. The next refresh will retry."
      : symbols && !eligible.length
        ? "No eligible KuCoin USDT futures symbols."
        : undefined;

  const scanMessage = data?.rateLimited
    ? "KuCoin rate limit reached. Coverage is partial; the next refresh will retry."
    : undefined;

  const coverage = (count: number, failures: number) => (
    <Text size="xs" c="dimmed">
      Coverage: {count}/{data?.eligible ?? 0} eligible contracts
      {failures > 0 && ` · ${failures} requests failed`}
      {data && ` · As of ${formatTimestamp(new Date(data.asOf).toISOString())}`}
      {isFetching && " · Refreshing…"}
    </Text>
  );

  const turnoverRows: RankingBar[] = [...(data?.turnover ?? [])]
    .sort((a, b) => b.relativeTurnover - a.relativeTurnover)
    .slice(0, 10)
    .map((row) => ({
      symbol: row.symbol,
      label: row.symbol,
      value: row.relativeTurnover,
      text: `${row.relativeTurnover.toFixed(2)}×`,
      detail: `Turnover: ${row.turnover.toLocaleString()} USDT<br>Baseline: ${row.baseline.toLocaleString()} USDT<br>Candle price: ${row.priceChange.toFixed(2)}%`,
      color:
        row.priceChange >= 0 ? theme.colors.success[5] : theme.colors.danger[5],
    }));

  const oiRows: RankingBar[] = [...(data?.openInterest ?? [])]
    .sort((a, b) =>
      oiWindow === "15m"
        ? b.acceleration15m - a.acceleration15m
        : b.acceleration1h - a.acceleration1h,
    )
    .slice(0, 10)
    .map((row) => {
      const growth = oiWindow === "15m" ? row.growth15m : row.growth1h;

      const acceleration =
        oiWindow === "15m" ? row.acceleration15m : row.acceleration1h;

      return {
        symbol: row.symbol,
        label: row.symbol,
        value: acceleration,
        text: `${acceleration.toFixed(2)} pp`,
        detail: `OI growth: ${growth.toFixed(2)}%<br>Acceleration: ${acceleration.toFixed(2)} pp<br>Funding: ${row.fundingRate === null ? "Unavailable" : `${row.fundingRate.toFixed(4)}%`}`,
        color: growth >= 0 ? theme.colors.success[5] : theme.colors.danger[5],
      };
    });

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
      <SimpleGrid cols={{ base: 1, lg: 2 }}>
        <RankingChart
          title="Relative turnover"
          axis="Turnover / own 24h baseline (×)"
          description="Latest completed 15m USDT turnover divided by the mean of the preceding 96 candles. Green/red shows that candle’s price direction. Confirm a break or retest."
          rows={turnoverRows}
          loading={loadingSymbols || isLoading || (!data && isFetching)}
          message={sourceMessage ?? scanMessage}
          footer={coverage(
            data?.turnover.length ?? 0,
            data?.turnoverFailures ?? 0,
          )}
        />
        <RankingChart
          title="Open-interest acceleration"
          axis="Change in OI growth (percentage points)"
          description="OI growth minus the preceding equal window’s growth. Green/red shows increasing/decreasing OI, not trade direction. Use price and flow to assess direction."
          rows={oiRows}
          loading={loadingSymbols || isLoading || (!data && isFetching)}
          controls={
            <SegmentedControl
              aria-label="Open-interest window"
              value={oiWindow}
              onChange={(value) => setOiWindow(String(value))}
              data={[
                { label: "15m", value: "15m" },
                { label: "1h", value: "1h" },
              ]}
            />
          }
          message={sourceMessage ?? scanMessage}
          footer={coverage(
            data?.openInterest.length ?? 0,
            data?.openInterestFailures ?? 0,
          )}
        />
      </SimpleGrid>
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
