import { type RefObject, useContext, useEffect } from "react";
import { useGetSettingsQuery } from "../../features/autotradeApiSlice";
import { selectBot, setField } from "../../features/bots/botSlice";
import { BotStatus, EntryMode } from "../../utils/enums";
import { SpinnerContext } from "../spinner-context";
import { type AppDispatch } from "../store";
import { useAppDispatch, useAppSelector } from "../hooks";

type BotDefaultsParams = {
  quoteAsset: string;
  maxLeverage: number;
  fiatAvailable: number | undefined;
  isNewRoute: boolean;
  entryPriceEditedRef: RefObject<boolean>;
  fiatOrderSizeEditedRef: RefObject<boolean>;
};

/** Fills the bot in the store with values that arrive after the first render. */
export function useBotDefaults({
  quoteAsset,
  maxLeverage,
  fiatAvailable,
  isNewRoute,
  entryPriceEditedRef,
  fiatOrderSizeEditedRef,
}: BotDefaultsParams) {
  const dispatch: AppDispatch = useAppDispatch();

  const { bot } = useAppSelector(selectBot);

  const { setSpinner } = useContext(SpinnerContext);

  const { data: autotradeSettings } = useGetSettingsQuery();

  const isEditable =
    bot.status !== BotStatus.ACTIVE &&
    bot.status !== BotStatus.COMPLETED &&
    bot.status !== BotStatus.PENDING;

  // Settings and symbol data
  useEffect(() => {
    if (autotradeSettings) {
      setSpinner(false);
    }

    if (quoteAsset && bot.quote_asset !== quoteAsset) {
      dispatch(setField({ name: "quote_asset", value: quoteAsset }));
    }

    if (autotradeSettings?.fiat && bot.fiat !== autotradeSettings.fiat) {
      dispatch(setField({ name: "fiat", value: autotradeSettings.fiat }));
    }

    const defaultFiatOrderSize =
      fiatAvailable && fiatAvailable > 0
        ? fiatAvailable
        : autotradeSettings?.base_order_size;

    if (
      isNewRoute &&
      bot.status === BotStatus.INACTIVE &&
      bot.fiat_order_size === 0 &&
      !fiatOrderSizeEditedRef.current &&
      defaultFiatOrderSize
    ) {
      dispatch(
        setField({ name: "fiat_order_size", value: defaultFiatOrderSize }),
      );
    }
  }, [
    autotradeSettings,
    bot.fiat,
    bot.fiat_order_size,
    bot.quote_asset,
    bot.status,
    dispatch,
    fiatAvailable,
    fiatOrderSizeEditedRef,
    isNewRoute,
    quoteAsset,
    setSpinner,
  ]);

  // Entry limit price starts at the current price
  useEffect(() => {
    if (
      isEditable &&
      bot.entry_mode === EntryMode.CONDITIONAL_LIMIT &&
      bot.entry_price == null &&
      !entryPriceEditedRef.current &&
      bot.deal?.current_price > 0
    ) {
      dispatch(
        setField({ name: "entry_price", value: bot.deal.current_price }),
      );
    }
  }, [
    bot.deal?.current_price,
    bot.entry_mode,
    bot.entry_price,
    dispatch,
    entryPriceEditedRef,
    isEditable,
  ]);

  // Leverage cannot exceed the exchange limit
  useEffect(() => {
    if (isEditable && bot.futures_leverage > maxLeverage) {
      dispatch(setField({ name: "futures_leverage", value: maxLeverage }));
    }
  }, [bot.futures_leverage, dispatch, isEditable, maxLeverage]);
}
