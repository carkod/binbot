import { Grid } from "@mantine/core";
import { useState } from "react";
import { useParams } from "react-router";
import { useGetPaperBotQuery } from "../../features/paperTradingApiSlice";
import BotInfo from "../components/BotInfo";
import LogsInfo from "../components/LogsInfo";
import PaperBotCard from "../components/PaperBotCard";
import PaperBotDeactivation from "../components/PaperBotDeactivation";

/** Read-only view of a paper bot: its summary, orders, deal and logs. */
export default function PaperBotDetail() {
  const { id } = useParams();

  const { data: bot } = useGetPaperBotQuery(id as string, {
    refetchOnFocus: true,
    refetchOnMountOrArgChange: true,
  });

  const [botToDeactivate, setBotToDeactivate] = useState<string | null>(null);

  if (!bot) return null;

  return (
    <Grid key={bot.id}>
      <Grid.Col span={{ base: 12, md: 4, lg: 3 }}>
        <PaperBotCard bot={bot} handleDeactivate={setBotToDeactivate} />
      </Grid.Col>

      <Grid.Col span={{ base: 12, md: 8, lg: 9 }}>
        <BotInfo bot={bot} />

        {bot.logs?.length > 0 && <LogsInfo events={bot.logs} />}
      </Grid.Col>

      <PaperBotDeactivation
        botId={botToDeactivate}
        onClose={() => setBotToDeactivate(null)}
      />
    </Grid>
  );
}
