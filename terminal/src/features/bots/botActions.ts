import {
  useActivateBotMutation,
  useCreateBotMutation,
  useDeactivateBotMutation,
  useEditBotMutation,
} from "./botsApiSlice";
import { MarketType } from "../../utils/enums";

/**
 * The server actions of a bot detail page. Live and paper bots share the page,
 * and each passes its own, so one can never write to the other.
 */
export type BotActions = {
  useCreateBot: typeof useCreateBotMutation;
  useEditBot: typeof useEditBotMutation;
  useActivateBot: typeof useActivateBotMutation;
  useDeactivateBot: typeof useDeactivateBotMutation;
  editPath: (botId: string, marketType: MarketType) => string;
};

export const liveBotActions: BotActions = {
  useCreateBot: useCreateBotMutation,
  useEditBot: useEditBotMutation,
  useActivateBot: useActivateBotMutation,
  useDeactivateBot: useDeactivateBotMutation,
  editPath: (botId, marketType) =>
    marketType === MarketType.FUTURES
      ? `/bots/futures/edit/${botId}`
      : `/bots/edit/${botId}`,
};
