import { Grid, Text } from "@mantine/core";
import type { Bot } from "../../features/bots/botInitialState";
import { computeNetPnl } from "../../features/bots/profits";
import { BotStatus } from "../../utils/enums";
import { roundDecimals } from "../../utils/math";
import BotCard from "./BotCard";

type PaperBotCardProps = {
  bot: Bot;
  botIndex: number;
  selectedCards: string[];
  handleSelection: (id: string) => void;
  handleDeactivate: (id: string) => void;
};

/** A bot card with the P&L of a closed trade net of fees and funding. */
export default function PaperBotCard({
  bot,
  botIndex,
  selectedCards,
  handleSelection,
  handleDeactivate,
}: PaperBotCardProps) {
  const netPnl =
    bot.status === BotStatus.COMPLETED ? computeNetPnl(bot) : undefined;

  return (
    <BotCard
      bot={bot}
      botIndex={botIndex}
      selectedCards={selectedCards}
      handleSelection={handleSelection}
      detailPath={`/paper-trading/${bot.id}`}
      handleDeactivate={handleDeactivate}
      profit={netPnl?.percent}
    >
      {netPnl &&
        [
          ["Net P&L", netPnl.amount],
          ["Fees", bot.deal.total_commissions],
          ["Funding", bot.deal.total_funding ?? 0],
        ].map(([label, value]) => (
          <Grid key={label}>
            <Grid.Col span={{ base: 7, md: 6 }}>
              <Text>{label}</Text>
            </Grid.Col>

            <Grid.Col span={{ base: 5, md: 6 }}>
              <Text>{`${roundDecimals(Number(value), 4)} ${bot.fiat}`}</Text>
            </Grid.Col>
          </Grid>
        ))}
    </BotCard>
  );
}
