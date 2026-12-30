import { useContext, useEffect, type FC } from "react";
import { useParams } from "react-router";
import { useGetBalanceQuery } from "../../features/balanceApiSlice";
import { useGetSingleBotQuery } from "../../features/bots/botsApiSlice";
import { resetBot, setBot } from "../../features/bots/botSlice";
import { MarketType } from "../../utils/enums";
import BalanceAnalysis from "../components/BalanceAnalysis";
import BotDetailView from "../components/BotDetailView";
import { useAppDispatch } from "../hooks";
import { SpinnerContext } from "../spinner-context";

export const FuturesBotDetail: FC<{}> = () => {
  const { id, symbol } = useParams();

  const isNewBot = !id;

  const dispatch = useAppDispatch();

  const { data, isLoading: loadingBot } = useGetSingleBotQuery(id as string, {
    skip: Boolean(!id),
  });

  const { data: accountData, isLoading: loadingEstimates } =
    useGetBalanceQuery();

  const { setSpinner } = useContext(SpinnerContext);

  useEffect(() => {
    if (isNewBot) {
      dispatch(
        resetBot({
          market_type: MarketType.FUTURES,
          pair: symbol ?? "",
        }),
      );
    } else if (data?.bot) {
      dispatch(
        setBot({
          bot: { ...data.bot, market_type: MarketType.FUTURES },
        }),
      );
    } else {
      dispatch(
        resetBot({
          market_type: MarketType.FUTURES,
          pair: symbol ?? "",
        }),
      );
    }

    if (!loadingBot && !loadingEstimates) {
      setSpinner(false);
    } else {
      setSpinner(true);
    }
  }, [
    data,
    isNewBot,
    dispatch,
    loadingBot,
    loadingEstimates,
    setSpinner,
    symbol,
  ]);

  return (
    <BotDetailView
      fiatAvailable={accountData?.fiat_available}
      aside={accountData && <BalanceAnalysis accountData={accountData} />}
    />
  );
};

export default FuturesBotDetail;
