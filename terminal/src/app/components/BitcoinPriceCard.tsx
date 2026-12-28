import { Badge, Box, Card, Grid, Group, Text, Title } from "@mantine/core";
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

type BitcoinPriceCardProps = {
  btcCloseSeries: BtcCloseSeries;
};

const BitcoinPriceCard: FC<BitcoinPriceCardProps> = ({ btcCloseSeries }) => {
  const firstClose = btcCloseSeries.close.at(0);

  const latestClose = btcCloseSeries.close.at(-1);

  const percentChange =
    firstClose && latestClose !== undefined
      ? ((latestClose - firstClose) / firstClose) * 100
      : undefined;

  // Bars without six hours of candles before them, and the forming candle,
  // have no crossings count, so they are plotted but never shaded.
  const crossings = useMemo(
    () => priceCrossingsSeries(btcCloseSeries, Date.now()),
    [btcCloseSeries],
  );

  const crossingsByTimestamp = new Map(
    crossings.map((point) => [point.timestamp, point]),
  );

  const chopBars = crossings.filter((point) => point.chop).length;

  return (
    <Card mb="md">
      <Box mb="sm">
        <Grid>
          <Grid.Col span={{ base: 12, sm: 1 }}>
            <Box
              fz="1.875rem"
              c="warning.5"
              className="fa-brands fa-bitcoin"
              component="i"
            />
          </Grid.Col>

          <Grid.Col span={{ base: 12, sm: 11 }}>
            <Title
              order={5}
              mt={0}
              display="flex"
              style={{
                alignItems: "center",
                gap: 8,
              }}
            >
              <span>BTC Price Trend</span>

              {percentChange !== undefined && (
                <Badge
                  color={
                    percentChange > 0
                      ? "success"
                      : percentChange < 0
                        ? "danger"
                        : "secondary"
                  }
                  variant="light"
                >
                  {percentChange > 0 ? "+" : ""}
                  {percentChange.toFixed(1)}%
                </Badge>
              )}
            </Title>

            <Text>
              {btcCloseSeries.symbol} 15-minute candle closes over the past 7
              days, the same window as the gainers vs losers trend.
            </Text>
          </Grid.Col>
        </Grid>
      </Box>

      <Box>
        <PlotlyChart
          data={[
            {
              x: btcCloseSeries.timestamp,
              y: btcCloseSeries.close,
              type: "scatter",
              mode: "lines+markers",
              name: "BTC close",
              line: { color: "#f7931a", width: 2 },
              marker: { size: 5 },
              customdata: btcCloseSeries.timestamp.map((timestamp) => {
                const point = crossingsByTimestamp.get(timestamp);

                return point
                  ? [point.crossings, point.chop ? "Chop" : "—"]
                  : ["—", "—"];
              }),
              hovertemplate:
                "%{x|%d/%m %H:%M}<br>Close: %{y:,.2f}<br>Price crossings: %{customdata[0]}<br>%{customdata[1]}<extra>BTC</extra>",
            },
          ]}
          layout={{
            autosize: true,
            height: 380,
            margin: { t: 30, l: 85, r: 20, b: 60 },
            shapes: chopRuns(crossings).map((run) => ({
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
              title: { text: "Time", standoff: 14 },
              automargin: true,
              tickformat: "%d/%m %H:%M",
              showgrid: false,
            },
            yaxis: {
              title: { text: "Close price", standoff: 14 },
              automargin: true,
              showgrid: true,
              tickformat: ",.2f",
            },
            showlegend: false,
          }}
          config={{ responsive: true, displayModeBar: false }}
          style={{ width: "100%", height: "100%" }}
          useResizeHandler={true}
        />
      </Box>

      {crossings.length > 0 && (
        <Text c="dimmed" fz=".75rem" mt="sm">
          Shaded: {CHOP_CROSSING_THRESHOLD} or more price crossings in the
          previous {CHOP_LOOKBACK_HOURS}h ({chopBars} of {crossings.length}{" "}
          bars).
        </Text>
      )}

      <Group mt="sm" c="dimmed">
        <hr />

        {btcCloseSeries.timestamp.length > 0 && (
          <div>
            <i className="fa fa-check" /> Last updated{" "}
            {moment(btcCloseSeries.timestamp.at(-1)).format("DD/MM/YYYY HH:mm")}
          </div>
        )}
      </Group>
    </Card>
  );
};

export default BitcoinPriceCard;
