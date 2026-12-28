import { Badge, Box, Card, Grid, SimpleGrid, Text, Title } from "@mantine/core";
import moment from "moment";
import { useMemo, type FC } from "react";
import type { BtcCloseSeries } from "../../features/kucoinApiSlice";
import { CHOP_SHADE, chopRuns } from "../../utils/chopRuns";
import {
  CHOP_CROSSING_THRESHOLD,
  CHOP_LOOKBACK_HOURS,
  priceCrossingsSeries,
} from "../../utils/priceCrossings";
import PlotlyChart from "./PlotlyChart";

type BtcPriceCrossingsCardProps = {
  btcCloseSeries: BtcCloseSeries;
};

const BtcPriceCrossingsCard: FC<BtcPriceCrossingsCardProps> = ({
  btcCloseSeries,
}) => {
  const points = useMemo(
    () => priceCrossingsSeries(btcCloseSeries, Date.now()),
    [btcCloseSeries],
  );

  const latest = points.at(-1);

  const chopBars = points.filter((point) => point.chop).length;

  return (
    <Card mb="md">
      <Box mb="sm">
        <Grid>
          <Grid.Col span={{ base: 12, sm: 1 }}>
            <Box
              fz="1.875rem"
              c="warning.5"
              className="fa-solid fa-arrows-left-right"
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
              <span>BTC Price Crossings</span>

              {latest && (
                <Badge
                  color={latest.chop ? "warning" : "success"}
                  variant="light"
                >
                  {latest.chop ? "Chop" : "No chop"}
                </Badge>
              )}
            </Title>

            <Text mb={0}>
              How many completed XBTUSDTM 15-minute candles in the previous six
              hours crossed the close of each bar. This is the same price
              crossings count that closes top gainer short bots.
            </Text>
          </Grid.Col>
        </Grid>
      </Box>

      {latest && (
        <SimpleGrid cols={1} mb="sm">
          <Box>
            <Text c="dimmed" fz=".75rem">
              Price crossings ({CHOP_LOOKBACK_HOURS}h)
            </Text>

            <Text fw={600} className={latest.chop ? "tone-warning" : undefined}>
              {latest.crossings}{" "}
              <Text span c="dimmed" fz=".75rem" fw={400}>
                (≥ {CHOP_CROSSING_THRESHOLD})
              </Text>
            </Text>
          </Box>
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
                  point.chop ? "Chop" : "—",
                ]),
                hovertemplate:
                  "%{x|%d/%m %H:%M}<br>Close: %{y:,.1f}<br>Price crossings: %{customdata[0]}<br>%{customdata[1]}<extra></extra>",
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
          <Box c="dimmed" component="div">
            Not enough contiguous BTC candles to count crossings.
          </Box>
        )}
      </Box>

      {latest && (
        <Text c="dimmed" fz=".75rem" mt="sm">
          Shaded: {CHOP_CROSSING_THRESHOLD} or more price crossings ({chopBars}{" "}
          of {points.length} bars). As of{" "}
          {moment.utc(latest.timestamp).format("DD/MM HH:mm")} UTC.
        </Text>
      )}
    </Card>
  );
};

export default BtcPriceCrossingsCard;
