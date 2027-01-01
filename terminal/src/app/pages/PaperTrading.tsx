import {
  Badge,
  Box,
  Button,
  Flex,
  NativeSelect,
  SimpleGrid,
  Tabs,
  VisuallyHidden,
} from "@mantine/core";
import { useContext, useEffect, useState } from "react";
import {
  computeBotNetCount,
  computePaperBotProfit,
  computeTotalProfit,
} from "../../features/bots/profits";
import {
  useDeletePaperBotsMutation,
  useGetPaperBotsQuery,
  useGetPaperSettingsQuery,
} from "../../features/paperTradingApiSlice";
import { BotStatus } from "../../utils/enums";
import BotsActions, { BulkAction } from "../components/BotsActions";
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

  const [selectedCards, setSelectedCards] = useState<string[]>([]);

  const [bulkActions, setBulkActions] = useState<BulkAction>(BulkAction.NONE);

  const [deleteBots] = useDeletePaperBotsMutation();

  const [botToDeactivate, setBotToDeactivate] = useState<string | null>(null);

  const { data: bots = [], isLoading } = useGetPaperBotsQuery(status, {
    refetchOnFocus: true,
    refetchOnMountOrArgChange: true,
  });

  const { data: settings } = useGetPaperSettingsQuery();

  const { setSpinner } = useContext(SpinnerContext);

  // A bulk action must not reach bots that the filter hides.
  const filterByStatus = (newStatus: BotStatus) => {
    setSelectedCards([]);
    setStatus(newStatus);
  };

  const handleSelection = (id: string) => {
    setSelectedCards((ids) =>
      ids.includes(id) ? ids.filter((x) => x !== id) : ids.concat(id),
    );
  };

  const onSubmitBulkAction = async () => {
    switch (bulkActions) {
      case BulkAction.DELETE: {
        // The mutation reports success or failure itself.
        const { error } = await deleteBots(selectedCards);

        if (!error) {
          setSelectedCards([]);
        }

        break;
      }

      case BulkAction.SELECT_ALL:
        setSelectedCards(bots.map((bot) => bot.id));
        break;
      case BulkAction.COMPLETED:
        filterByStatus(BotStatus.COMPLETED);
        break;
      case BulkAction.ACTIVE:
        filterByStatus(BotStatus.ACTIVE);
        break;
      case BulkAction.UNSELECT_ALL:
        setSelectedCards([]);
        break;
      default:
        break;
    }
  };

  useEffect(() => {
    setSpinner(isLoading);
  }, [isLoading, setSpinner]);

  const totalProfit = computeTotalProfit(bots, computePaperBotProfit);

  const botNetCount = computeBotNetCount(bots, computePaperBotProfit);

  return (
    <Tabs defaultValue="bots" w="100%">
      <Tabs.List mb="md">
        <Tabs.Tab value="bots">Paper bots</Tabs.Tab>

        <Tabs.Tab value="settings">Settings</Tabs.Tab>
      </Tabs.List>

      <Tabs.Panel value="bots">
        <Flex id="bot-profits" gap="md" wrap="wrap" align="end" mb="md">
          {bots.length > 0 && (
            <>
              <Badge
                size="xl"
                h={36}
                leftSection={
                  <i className="fa-solid fa-dollar-sign" aria-hidden="true" />
                }
                title="Sum of the profit shown on each bot card in this list"
                color={totalProfit > 0 ? "success" : "danger"}
              >
                <VisuallyHidden>Total bot profit</VisuallyHidden>

                {`${totalProfit}%`}
              </Badge>

              <Badge
                size="xl"
                h={36}
                leftSection={
                  <i className="fa-solid fa-trophy" aria-hidden="true" />
                }
                title="Winning bots minus losing bots in this list"
                color={botNetCount > 0 ? "success" : "danger"}
              >
                <VisuallyHidden>Winning bots minus losing bots</VisuallyHidden>

                {botNetCount}
              </Badge>
            </>
          )}
        </Flex>

        <Flex id="filters" w="100%" wrap="wrap" gap="md" align="end" mb="lg">
          <BotsActions
            defaultValue={bulkActions}
            handleChange={(e) => setBulkActions(e.target.value as BulkAction)}
          />

          <Button onClick={onSubmitBulkAction} mb="sm">
            Apply bulk action
          </Button>

          <NativeSelect
            aria-label="Filter by status"
            value={status}
            onChange={(event) =>
              filterByStatus(event.target.value as BotStatus)
            }
            data={STATUS_FILTERS}
            mb="sm"
          />
        </Flex>

        <SimpleGrid cols={{ base: 1, md: 3, lg: 4 }}>
          {bots.map((bot, i) => (
            <Box key={bot.id}>
              <PaperBotCard
                bot={bot}
                botIndex={i}
                selectedCards={selectedCards}
                handleSelection={handleSelection}
                handleDeactivate={setBotToDeactivate}
              />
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
