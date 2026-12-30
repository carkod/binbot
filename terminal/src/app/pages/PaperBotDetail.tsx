import { useContext, useEffect } from "react";
import { useParams } from "react-router";
import { selectBot, setBot } from "../../features/bots/botSlice";
import {
  paperBotActions,
  useGetPaperBotQuery,
} from "../../features/paperTradingApiSlice";
import { MarketType } from "../../utils/enums";
import BotDetailView from "../components/BotDetailView";
import { useAppDispatch, useAppSelector } from "../hooks";
import { SpinnerContext } from "../spinner-context";

/** The futures bot detail page on a paper bot and the paper routes. */
export default function PaperBotDetail() {
  const { id } = useParams();

  const dispatch = useAppDispatch();

  const { setSpinner } = useContext(SpinnerContext);

  const { data, isLoading } = useGetPaperBotQuery(id as string, {
    refetchOnMountOrArgChange: true,
  });

  // The detail components read the bot from the store.
  const { bot } = useAppSelector(selectBot);

  useEffect(() => {
    if (data) {
      dispatch(setBot({ bot: { ...data, market_type: MarketType.FUTURES } }));
    }
  }, [data, dispatch]);

  useEffect(() => {
    setSpinner(isLoading);
  }, [isLoading, setSpinner]);

  // Until this bot is loaded, the store still holds the last bot viewed.
  if (bot.id !== id) return null;

  return <BotDetailView actions={paperBotActions} />;
}
