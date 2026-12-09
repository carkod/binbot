import { Badge, Box, Card, Grid, SimpleGrid, Text, Title } from "@mantine/core";
import moment from "moment";
import { type FC } from "react";
import {
  type BtcChopPoint,
  useBtcChopQuery,
} from "../../features/marketApiSlice";
import CardLoadingSpinner from "./CardLoadingSpinner";
import PlotlyChart from "./PlotlyChart";

const CANDLE_MS = 15 * 60 * 1000;

const CHOP_SHADE = "rgba(255, 193, 7, 0.22)";

type ChopMeasurementProps = {
  label: string;
  value: string;
  threshold: string;
  passes: boolean;
};

const ChopMeasurement: FC<ChopMeasurementProps> = ({
  label,
  value,
  threshold,
  passes,
}) => (
  <Box>
    <Text c="dimmed" fz=".75rem">
      {label}
    </Text>
    <Text fw={600} className={passes ? "tone-warning" : undefined}>
      {value}{" "}
      <Text span c="dimmed" fz=".75rem" fw={400}>
        ({threshold})
      </Text>
    </Text>
  </Box>
);

/** Contiguous confirmed-chop runs, spanning each bar from open to close. */
const chopRuns = (points: BtcChopPoint[]) => {
  const runs: { x0: string; x1: string }[] = [];

  points.forEach((point, index) => {
    if (!point.chop) {
      return;
    }
    if (index > 0 && points[index - 1].chop) {
      runs[runs.length - 1].x1 = point.timestamp;

      return;
    }
    runs.push({
      x0: new Date(
        new Date(point.timestamp).getTime() - CANDLE_MS,
      ).toISOString(),
      x1: point.timestamp,
    });
  });

  return runs;
};

const BtcChopCard: FC = () => {
  const { data, isLoading, isError } = useBtcChopQuery(undefined, {
    pollingInterval: 5 * 60 * 1000,
  });

  if (isLoading && !data) {
    return <CardLoadingSpinner label="BTC vertical chop" />;
  }

  const points = data?.data ?? [];

  const latest = points.at(-1);

  const thresholds = data?.thresholds;

  const chopBars = points.filter((point) => point.chop).length;

  return (
    <Card mb="md">
      <Box mb="sm">
        <Grid>
          <Grid.Col span={{ base: 12, sm: 1 }}>
            <Box
              fz="1.875rem"
              c="warning.5"
              className="fa-solid fa-wave-square"
              component="i"
            />
          </Grid.Col>
          <Grid.Col span={{ base: 12, sm: 11 }}>
            <Title
              order={5}
              mt={0}
              display="flex"
              style={{ alignItems: "center", gap: 8 }}
            >
              <span>BTC Vertical Chop</span>
              {latest && (
                <Badge
                  color={
                    latest.chop
                      ? "warning"
                      : latest.raw_chop
                        ? "secondary"
                        : "success"
                  }
                  variant="light"
                >
                  {latest.chop
                    ? "Chop"
                    : latest.raw_chop
                      ? "Unconfirmed chop"
                      : "No chop"}
                </Badge>
              )}
            </Title>
            <Text mb={0}>
              Large swings, repeated reversals and little net progress over six
              hours of completed XBTUSDTM 15-minute candles. A bar is chop when
              all three measurements pass on it and on the previous bar.
            </Text>
          </Grid.Col>
        </Grid>
      </Box>
      {isError && (
        <Text role="alert" c="danger.8" mb="sm">
          BTC chop could not be refreshed. KuCoin candles may be missing or
          unavailable.
        </Text>
      )}
      {latest && thresholds && (
        <SimpleGrid cols={3} mb="sm">
          <ChopMeasurement
            label="Midpoint crossings"
            value={String(latest.crossings)}
            threshold={`≥ ${thresholds.min_crossings}`}
            passes={latest.crossings >= thresholds.min_crossings}
          />
          <ChopMeasurement
            label="Directional efficiency"
            value={latest.efficiency?.toFixed(2) ?? "–"}
            threshold={`≤ ${thresholds.max_efficiency}`}
            passes={
              latest.efficiency !== null &&
              latest.efficiency <= thresholds.max_efficiency
            }
          />
          <ChopMeasurement
            label="ATR % percentile (30d)"
            value={latest.atr_percentile.toFixed(0)}
            threshold={`≥ ${thresholds.min_atr_percentile}`}
            passes={latest.atr_percentile >= thresholds.min_atr_percentile}
          />
        </SimpleGrid>
      )}
      <Box>
        {points.length > 0 ? (
          <PlotlyChart
            data={[
              {
                x: points.map((point) => point.timestamp),
                y: points.map((point) => point.close),
                type: "scatter",
                mode: "lines",
                name: "BTC close",
                line: { color: "#f7931a", width: 2 },
                customdata: points.map((point) => [
                  point.crossings,
                  point.efficiency ?? Number.NaN,
                  point.atr_percentile,
                  point.change_6h_pct,
                  point.chop ? "Chop" : point.raw_chop ? "Unconfirmed" : "—",
                ]),
                hovertemplate:
                  "%{x|%d/%m %H:%M}<br>Close: %{y:,.1f}<br>Crossings: %{customdata[0]}<br>Efficiency: %{customdata[1]:.2f}<br>ATR percentile: %{customdata[2]:.0f}<br>6h change: %{customdata[3]:+.2f}%<br>%{customdata[4]}<extra></extra>",
              },
            ]}
            layout={{
              autosize: true,
              height: 380,
              margin: { t: 20, l: 85, r: 20, b: 60 },
              showlegend: false,
              shapes: chopRuns(points).map((run) => ({
                type: "rect",
                xref: "x",
                yref: "paper",
                x0: run.x0,
                x1: run.x1,
                y0: 0,
                y1: 1,
                fillcolor: CHOP_SHADE,
                line: { width: 0 },
                layer: "below",
              })),
              xaxis: {
                title: { text: "Candle close (UTC)", standoff: 14 },
                automargin: true,
                tickformat: "%d/%m %H:%M",
                showgrid: false,
              },
              yaxis: {
                title: { text: "Close price", standoff: 14 },
                automargin: true,
                showgrid: true,
                tickformat: ",.0f",
              },
            }}
            config={{ responsive: true, displayModeBar: false }}
            style={{ width: "100%", height: "100%" }}
            useResizeHandler={true}
          />
        ) : (
          !isError && (
            <Box c="dimmed" component="div">
              Waiting for BTC candles.
            </Box>
          )
        )}
      </Box>
      {data && (
        <Text c="dimmed" fz=".75rem" mt="sm">
          Shaded: confirmed chop ({chopBars} of {points.length} bars in the last
          seven days). As of {moment.utc(data.as_of).format("DD/MM HH:mm")} UTC.
        </Text>
      )}
    </Card>
  );
};

export default BtcChopCard;
