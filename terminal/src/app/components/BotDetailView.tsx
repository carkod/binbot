import { Box, Card, Grid } from "@mantine/core";
import type { ReactNode } from "react";
import { useParams, useSearchParams } from "react-router";
import type { BotActions } from "../../features/bots/botActions";
import { selectBot, setCurrentPrice } from "../../features/bots/botSlice";
import { MarketType, TabsKeys } from "../../utils/enums";
import { useAppSelector } from "../hooks";
import { SymbolProvider } from "../providers/SymbolProvider";
import BotChartTabs from "./BotChartTabs";
import BotDetailTabs from "./BotDetailTabs";
import BotInfo from "./BotInfo";
import LogsInfo from "./LogsInfo";
import PnlAnalysis from "./PnlAnalysis";

type BotDetailViewProps = {
  /** Where the page saves and trades; live bots when omitted. */
  actions?: BotActions;
  fiatAvailable?: number;
  /** Shown under the estimated PnL. */
  aside?: ReactNode;
};

/** The futures bot detail page: chart, bot information, settings and PnL. */
export default function BotDetailView({
  actions,
  fiatAvailable,
  aside,
}: BotDetailViewProps) {
  const { id } = useParams();

  const [searchParams, setSearchParams] = useSearchParams();

  const { bot } = useAppSelector(selectBot);

  const chartTab =
    searchParams.get("chartTab") === "analysis" ? "analysis" : "chart";

  const settingsTab =
    Object.values(TabsKeys).find(
      (tab) => tab === searchParams.get("settingsTab"),
    ) ?? TabsKeys.MAIN;

  const infoTab = searchParams.get("infoTab") === "deal" ? "deal" : "orders";

  const setTab = (key: string, value: string | null, defaultValue: string) => {
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);

        if (value === null || value === defaultValue) next.delete(key);
        else next.set(key, value);

        return next;
      },
      { replace: true },
    );
  };

  return (
    <SymbolProvider marketType={MarketType.FUTURES}>
      <div className="content">
        <Box w="100%">
          <BotChartTabs
            bot={bot}
            setCurrentPrice={setCurrentPrice}
            marketType={MarketType.FUTURES}
            depthWindowMinutes={15}
            activeTab={chartTab}
            onTabChange={(tab) => setTab("chartTab", tab, "chart")}
          />

          {bot && id && (
            <Grid>
              <Grid.Col span={{ base: 12, md: 7 }}>
                <BotInfo
                  bot={bot}
                  activeTab={infoTab}
                  onTabChange={(tab) => setTab("infoTab", tab, "orders")}
                />
              </Grid.Col>

              <Grid.Col span={{ base: 12, md: 5 }}>
                {bot.logs?.length > 0 && <LogsInfo events={bot.logs} />}
              </Grid.Col>
            </Grid>
          )}

          <Grid>
            <Grid.Col span={{ base: 12, md: 7 }}>
              <Card mb="md">
                <Box>
                  <BotDetailTabs
                    actions={actions}
                    marketType={MarketType.FUTURES}
                    fiatAvailable={fiatAvailable}
                    activeTab={settingsTab}
                    onTabChange={(tab) =>
                      setTab("settingsTab", tab, TabsKeys.MAIN)
                    }
                  />
                </Box>
              </Card>
            </Grid.Col>

            <Grid.Col span={{ base: 12, md: 5 }}>
              <PnlAnalysis />

              {aside}
            </Grid.Col>
          </Grid>
        </Box>
      </div>
    </SymbolProvider>
  );
}
