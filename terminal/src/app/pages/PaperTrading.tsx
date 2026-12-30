import {
  Badge,
  Box,
  Flex,
  NativeSelect,
  SimpleGrid,
  Tabs,
  VisuallyHidden,
} from "@mantine/core";
import { useContext, useEffect, useState } from "react";
import { computeNetPnl } from "../../features/bots/profits";
import {
  useGetPaperBotsQuery,
  useGetPaperSettingsQuery,
} from "../../features/paperTradingApiSlice";
import { BotStatus } from "../../utils/enums";
import { roundDecimals } from "../../utils/math";
import PaperBotCard from "../components/PaperBotCard";
import PaperBotDeactivation from "../components/PaperBotDeactivation";
import PaperSettingsForm from "../components/PaperSettingsForm";
import { SpinnerContext } from "../spinner-context";

const STATUS_FILTERS = [
  BotStatus.ALL,
  BotStatus.ACTIVE,
  BotStatus.PENDING,
  BotStatus.COMPLETED,
];

export default function PaperTradingPage() {
  const [status, setStatus] = useState(BotStatus.ALL);

  const [botToDeactivate, setBotToDeactivate] = useState<string | null>(null);

  const { data: bots = [], isLoading } = useGetPaperBotsQuery(status, {
    refetchOnFocus: true,
    refetchOnMountOrArgChange: true,
  });

  const { data: settings } = useGetPaperSettingsQuery();

  const { setSpinner } = useContext(SpinnerContext);

  useEffect(() => {
    setSpinner(isLoading);
  }, [isLoading, setSpinner]);

  const netPnl = bots
    .filter((bot) => bot.status === BotStatus.COMPLETED)
    .reduce((total, bot) => total + (computeNetPnl(bot)?.amount ?? 0), 0);

  return (
    <Tabs defaultValue="bots" w="100%">
      <Tabs.List mb="md">
        <Tabs.Tab value="bots">Paper bots</Tabs.Tab>

        <Tabs.Tab value="settings">Settings</Tabs.Tab>
      </Tabs.List>

      <Tabs.Panel value="bots">
        <Flex gap="md" wrap="wrap" align="end" mb="md">
          <NativeSelect
            aria-label="Filter by status"
            value={status}
            onChange={(event) => setStatus(event.target.value as BotStatus)}
            data={STATUS_FILTERS}
          />

          <Badge
            size="xl"
            h={36}
            leftSection={
              <i className="fa-solid fa-dollar-sign" aria-hidden="true" />
            }
            title="Sum over the closed bots in this list, after fees and funding"
            color={netPnl < 0 ? "danger" : "success"}
          >
            <VisuallyHidden>Net P&L</VisuallyHidden>

            {`${roundDecimals(netPnl, 4)} ${settings?.fiat ?? ""}`}
          </Badge>
        </Flex>

        <SimpleGrid cols={{ base: 1, md: 3, lg: 4 }}>
          {bots.map((bot) => (
            <Box key={bot.id}>
              <PaperBotCard bot={bot} handleDeactivate={setBotToDeactivate} />
            </Box>
          ))}
        </SimpleGrid>

        <PaperBotDeactivation
          botId={botToDeactivate}
          onClose={() => setBotToDeactivate(null)}
        />
      </Tabs.Panel>

      <Tabs.Panel value="settings">
        {settings && <PaperSettingsForm settings={settings} />}
      </Tabs.Panel>
    </Tabs>
  );
}
