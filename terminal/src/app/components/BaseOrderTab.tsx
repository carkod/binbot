import { formGridBreakpoints } from "../../theme";
import {
  Box,
  Button,
  Grid,
  Group,
  Input,
  NativeSelect,
  SimpleGrid,
  Stack,
  Switch,
  Tabs,
  TextInput,
} from "@mantine/core";
import { DateTimePicker } from "@mantine/dates";
import moment from "moment";
import { type FC, useContext, useEffect, useRef, useState } from "react";
import { type FieldValues, useForm } from "react-hook-form";
import { useLocation, useParams } from "react-router";
import { useImmer } from "use-immer";
import { useGetSettingsQuery } from "../../features/autotradeApiSlice";
import { defaultRecoveryParams } from "../../features/bots/botInitialState";
import {
  focusOrderLine,
  selectBot,
  setField,
  setRecoveryParams,
  setToggle,
} from "../../features/bots/botSlice";
import { canEditConditionalEntry } from "../../utils/charting/editing";
import {
  BotPosition,
  BotStatus,
  EntryMode,
  MarketType,
  TabsKeys,
} from "../../utils/enums";
import { matchNewRoutes } from "../../utils/validations";
import { useAppDispatch, useAppSelector, useSymbolData } from "../hooks";
import { SpinnerContext } from "../spinner-context";
import { type AppDispatch } from "../store";
import { InputTooltip } from "./InputTooltip";
import SymbolSearch from "./SymbolSearch";

interface ErrorsState {
  pair?: string;
}

const BaseOrderTab: FC<{
  fiatAvailable?: number | undefined;
}> = ({ fiatAvailable = undefined }) => {
  const { symbol, id } = useParams();

  const { pathname } = useLocation();

  const isNewRoute = matchNewRoutes(pathname);

  const dispatch: AppDispatch = useAppDispatch();

  const { quoteAsset, baseAsset, futuresLeverage, updateQuoteBaseState } =
    useSymbolData();

  const { bot } = useAppSelector(selectBot);

  const recoveryEnabled = bot.recovery_params != null;

  const isBusyBot =
    bot.status === BotStatus.ACTIVE || bot.status === BotStatus.COMPLETED;

  const { data: autotradeSettings, isLoading: loadingSettings } =
    useGetSettingsQuery();

  const [currentPrice, setCurrentPrice] = useState<number>(0);

  const [errorsState, setErrorsState] = useImmer<ErrorsState>({});

  const entryPriceEditedRef = useRef(false);

  const fiatOrderSizeEditedRef = useRef(false);

  const initializedSymbolRef = useRef<string | null>(null);

  const {
    register,
    getValues,
    setValue,
    watch,
    reset,
    formState: { errors },
  } = useForm<FieldValues>({
    mode: "onTouched",
    reValidateMode: "onBlur",
    defaultValues: {
      pair: bot.pair,
      name: bot.name,
      position: bot.position,
      fiat_order_size: bot.fiat_order_size,
    },
  });

  const { setSpinner } = useContext(SpinnerContext);

  const handlePairSelection = (pair: string) => {
    // Only when selected not typed in
    // this way we avoid any errors
    if (pair) {
      dispatch(setField({ name: "pair", value: pair }));
      setErrorsState((draft) => {
        delete draft["pair"];
      });
      updateQuoteBaseState(pair);
    } else {
      setErrorsState((draft) => {
        draft["pair"] = "Please select a pair";
      });
    }
  };

  const addAvailableFiat = () => {
    if (fiatAvailable > 0) {
      fiatOrderSizeEditedRef.current = true;
      setValue("fiat_order_size", fiatAvailable, {
        shouldDirty: true,
        shouldTouch: true,
        shouldValidate: true,
      });
    }
  };

  useEffect(() => {
    const { unsubscribe } = watch((values, { name }) => {
      const value = name ? values[name] : undefined;

      if (
        !name ||
        value === undefined ||
        (typeof value === "number" && !Number.isFinite(value))
      ) {
        return;
      }
      if (typeof value === "boolean") {
        dispatch(setToggle({ name, value }));
      } else {
        dispatch(setField({ name, value }));
      }
    });

    return () => unsubscribe();
  }, [dispatch, watch]);
  useEffect(() => {
    if (
      bot.entry_mode === EntryMode.CONDITIONAL_LIMIT &&
      bot.entry_price == null &&
      !entryPriceEditedRef.current &&
      !isBusyBot &&
      bot.status !== BotStatus.PENDING &&
      bot.deal?.current_price > 0
    ) {
      dispatch(
        setField({ name: "entry_price", value: bot.deal.current_price }),
      );
    }
  }, [
    bot.entry_mode,
    bot.entry_price,
    bot.deal?.current_price,
    bot.status,
    dispatch,
    isBusyBot,
  ]);
  useEffect(() => {
    if (getValues("fiat_order_size") !== bot.fiat_order_size) {
      setValue("fiat_order_size", bot.fiat_order_size);
    }
  }, [bot.fiat_order_size, getValues, setValue]);
  useEffect(() => {
    if (!symbol || id) {
      initializedSymbolRef.current = null;
      return;
    }
    if (initializedSymbolRef.current === symbol) {
      return;
    }
    initializedSymbolRef.current = symbol;
    reset({
      ...bot,
      pair: symbol,
    });
    dispatch(setField({ name: "pair", value: symbol }));
    updateQuoteBaseState(symbol);
  }, [bot, dispatch, id, reset, symbol, updateQuoteBaseState]);
  useEffect(() => {
    if (
      bot.deal?.current_price !== currentPrice &&
      bot.deal?.closing_price === 0
    ) {
      setCurrentPrice(bot.deal.current_price);
    }
    if (!loadingSettings && autotradeSettings) {
      setSpinner(false);
    }
    if (quoteAsset && bot.quote_asset !== quoteAsset) {
      dispatch(setField({ name: "quote_asset", value: quoteAsset }));
    }
    if (
      !fiatOrderSizeEditedRef.current &&
      bot.fiat_order_size === 0 &&
      bot.status === BotStatus.INACTIVE &&
      isNewRoute
    ) {
      const defaultFiatOrderSize =
        fiatAvailable && fiatAvailable > 0
          ? fiatAvailable
          : autotradeSettings?.base_order_size;

      if (!defaultFiatOrderSize) {
        return;
      }
      dispatch(
        setField({
          name: "fiat_order_size",
          value: defaultFiatOrderSize,
        }),
      );
    }
    if (autotradeSettings?.fiat && bot.fiat !== autotradeSettings.fiat) {
      dispatch(setField({ name: "fiat", value: autotradeSettings.fiat }));
    }
  }, [
    autotradeSettings,
    bot.deal?.closing_price,
    bot.deal?.current_price,
    bot.fiat,
    bot.fiat_order_size,
    bot.quote_asset,
    bot.status,
    currentPrice,
    dispatch,
    fiatAvailable,
    isNewRoute,
    loadingSettings,
    quoteAsset,
    setSpinner,
  ]);
  return (
    <Tabs.Panel id="base-order-tab" value={TabsKeys.MAIN} pt="md" mb={16}>
      <Box w="100%">
        <SimpleGrid
          cols={{ base: 1, [formGridBreakpoints.md]: 2 }}
          type="container"
          my={16}
        >
          <SymbolSearch
            name="pair"
            label="Select pair"
            disabled={bot.status === BotStatus.COMPLETED}
            value={bot.pair}
            onChange={handlePairSelection}
            onBlur={(event) => handlePairSelection(event.target.value)}
            required
            errors={errorsState}
          />
          <Box>
            <Input.Label htmlFor="name">Name</Input.Label>
            <TextInput
              type="text"
              name="name"
              {...register("name")}
              id="name"
            />
          </Box>
        </SimpleGrid>
        <Grid type="container" breakpoints={formGridBreakpoints} my={16}>
          <Grid.Col span={{ base: 12, md: 6 }}>
            <Group gap="xs" wrap="nowrap" mb={4} className="field-row">
              <InputTooltip
                name="fiat_order_size"
                tooltip={
                  "This is the amount of fiat (Minimum USDC 15) you want to spend, while asset amount (quote asset) indicates the intermediary crypto used to buy, because it may not available in USDC"
                }
                label="Fiat order size"
                errors={errors}
                required={true}
              >
                <TextInput
                  type="number"
                  name="fiat_order_size"
                  rightSection={autotradeSettings?.fiat}
                  rightSectionWidth={64}
                  rightSectionPointerEvents="none"
                  autoComplete="off"
                  required
                  disabled={isBusyBot}
                  {...register("fiat_order_size", {
                    required: "Fiat order size is required",
                    valueAsNumber: true,
                    onChange: () => {
                      fiatOrderSizeEditedRef.current = true;
                    },
                    onBlur: (event) => {
                      const value = event.target.valueAsNumber;

                      dispatch(
                        setField({
                          name: "fiat_order_size",
                          value: Number.isFinite(value) ? value : 0,
                        }),
                      );
                    },
                  })}
                  id="fiat_order_size"
                />
                {errors.fiat_order_size && (
                  <Input.Error>
                    {errors.fiat_order_size.message as string}
                  </Input.Error>
                )}
                {fiatAvailable && fiatAvailable > 0 && !isBusyBot && (
                  <Button
                    name="max-fiat-available"
                    onClick={addAvailableFiat}
                    variant="outline"
                    color="primary"
                    type="button"
                  >
                    Max
                  </Button>
                )}
              </InputTooltip>
            </Group>
          </Grid.Col>
          <Grid.Col span={{ base: 12, md: 6 }}>
            <SimpleGrid cols={1} type="container">
              <Stack gap={4} mb="sm">
                <Input.Label htmlFor="position">Position</Input.Label>
                <NativeSelect
                  id="position"
                  name="position"
                  {...register("position", {
                    required: "Position is required",
                  })}
                >
                  <option value={BotPosition.LONG}>Long</option>
                  <option value={BotPosition.SHORT}>Margin short</option>
                </NativeSelect>
                {errors.position && (
                  <Input.Error>{errors.position.message as string}</Input.Error>
                )}
              </Stack>
            </SimpleGrid>
          </Grid.Col>
          {bot.pair && (
            <Grid.Col span={12}>
              <SimpleGrid
                cols={{ base: 1, [formGridBreakpoints.md]: 2 }}
                type="container"
              >
                <InputTooltip
                  name="base_order_size"
                  tooltip={"Notional size (position size * leverage)"}
                  label={
                    bot.market_type === MarketType.FUTURES
                      ? "Contract size"
                      : "Base order size"
                  }
                  errors={errors}
                >
                  <TextInput
                    type="number"
                    name="base_order_size"
                    rightSection={
                      bot.market_type === MarketType.FUTURES
                        ? baseAsset
                        : quoteAsset
                    }
                    rightSectionWidth={64}
                    rightSectionPointerEvents="none"
                    autoComplete="off"
                    disabled={true}
                    value={bot.deal.base_order_size}
                    id="base_order_size"
                  />
                </InputTooltip>
                <Box>
                  {bot.market_type === MarketType.FUTURES ? (
                    <>
                      <Stack gap={4} mb="sm">
                        <Input.Label htmlFor="entry_mode">Entry</Input.Label>
                        <NativeSelect
                          value={bot.entry_mode ?? EntryMode.IMMEDIATE}
                          disabled={
                            isBusyBot || bot.status === BotStatus.PENDING
                          }
                          onChange={(event) => {
                            const entryMode = event.target.value as EntryMode;

                            dispatch(
                              setField({
                                name: "entry_mode",
                                value: entryMode,
                              }),
                            );
                            if (entryMode === EntryMode.IMMEDIATE) {
                              entryPriceEditedRef.current = false;
                              dispatch(
                                setField({ name: "entry_price", value: null }),
                              );
                            }
                            if (
                              entryMode === EntryMode.CONDITIONAL_LIMIT &&
                              bot.entry_expires_at == null
                            ) {
                              dispatch(
                                setField({
                                  name: "entry_expires_at",
                                  value: Date.now() + 15 * 60 * 1000,
                                }),
                              );
                            }
                          }}
                          id="entry_mode"
                        >
                          <option value={EntryMode.IMMEDIATE}>Immediate</option>
                          <option value={EntryMode.CONDITIONAL_LIMIT}>
                            Conditional limit
                          </option>
                        </NativeSelect>
                      </Stack>
                      <Stack gap={4} mb="sm">
                        <Input.Label htmlFor="futures_leverage">
                          Leverage
                        </Input.Label>
                        <NativeSelect
                          name="futures_leverage"
                          value={bot.futures_leverage ?? futuresLeverage}
                          disabled={
                            isBusyBot || bot.status === BotStatus.PENDING
                          }
                          onChange={(event) =>
                            dispatch(
                              setField({
                                name: "futures_leverage",
                                value: Number(event.target.value),
                              }),
                            )
                          }
                          id="futures_leverage"
                        >
                          {[1, 2, 3, 4, 5].map((leverage) => (
                            <option key={leverage} value={leverage}>
                              {leverage}x
                            </option>
                          ))}
                        </NativeSelect>
                      </Stack>
                    </>
                  ) : (
                    <>
                      <InputTooltip
                        name="total_asset_amount"
                        tooltip={"Amount of asset to trade"}
                        label="Asset amount"
                        errors={errors}
                      >
                        <TextInput
                          type="number"
                          name="total_asset_amount"
                          rightSection={baseAsset}
                          rightSectionWidth={64}
                          rightSectionPointerEvents="none"
                          autoComplete="off"
                          disabled={true}
                          value={bot.deal.base_order_size * currentPrice}
                          id="total_asset_amount"
                        />
                      </InputTooltip>
                    </>
                  )}
                </Box>
              </SimpleGrid>
            </Grid.Col>
          )}
        </Grid>
        {bot.market_type === MarketType.FUTURES &&
          bot.entry_mode === EntryMode.CONDITIONAL_LIMIT && (
            <SimpleGrid
              cols={{ base: 1, [formGridBreakpoints.md]: 2 }}
              type="container"
              my={16}
            >
              <Stack gap={4} mb="sm">
                <Input.Label htmlFor="entry_price">
                  Entry limit price
                </Input.Label>
                <TextInput
                  type="number"
                  min="0"
                  step="any"
                  required
                  value={bot.entry_price ?? ""}
                  onFocus={() => dispatch(focusOrderLine("entry_price"))}
                  disabled={!canEditConditionalEntry(bot)}
                  onChange={(event) => {
                    entryPriceEditedRef.current = true;
                    dispatch(
                      setField({
                        name: "entry_price",
                        value:
                          event.target.value === ""
                            ? null
                            : Number(event.target.value),
                      }),
                    );
                  }}
                  id="entry_price"
                />
                <Input.Description>
                  Drag the entry line on the chart to update this price.
                </Input.Description>
              </Stack>
              <Stack gap={4} mb="sm" data-chart-field="entry_expires_at">
                <Input.Label htmlFor="entry_expires_at">
                  Entry expires at
                </Input.Label>
                <DateTimePicker
                  withSeconds
                  timePickerProps={{
                    hoursInputLabel: "Expiry hours",
                    minutesInputLabel: "Expiry minutes",
                    secondsInputLabel: "Expiry seconds",
                  }}
                  submitButtonProps={{ "aria-label": "Apply entry expiry" }}
                  required
                  clearable
                  clearButtonProps={{ "aria-label": "Clear entry expiry" }}
                  valueFormat="DD/MM/YYYY HH:mm:ss"
                  popoverProps={{ withinPortal: false }}
                  onFocus={() => dispatch(focusOrderLine("entry_expires_at"))}
                  value={
                    bot.entry_expires_at == null
                      ? null
                      : moment(bot.entry_expires_at).format(
                          "YYYY-MM-DD HH:mm:ss",
                        )
                  }
                  disabled={!canEditConditionalEntry(bot)}
                  onChange={(value) =>
                    dispatch(
                      setField({
                        name: "entry_expires_at",
                        value:
                          value === null
                            ? null
                            : moment(
                                value,
                                "YYYY-MM-DD HH:mm:ss",
                                true,
                              ).valueOf(),
                      }),
                    )
                  }
                  id="entry_expires_at"
                />
                <Input.Description>
                  Local time. Defaults to 15 minutes from now. Focus this field
                  to drag the expiry line on the chart.
                </Input.Description>
              </Stack>
            </SimpleGrid>
          )}
        <SimpleGrid
          cols={{ base: 1, [formGridBreakpoints.md]: 2 }}
          type="container"
          my={16}
        >
          <Stack gap={4} mb="sm">
            <Input.Label labelElement="div">Recovery mode</Input.Label>
            <br />
            <Group gap="xs">
              <Switch
                id="recovery_mode"
                name="recovery_mode"
                aria-label={`Recovery mode ${recoveryEnabled ? "On" : "Off"}`}
                checked={recoveryEnabled}
                disabled={bot.dynamic_position_sizing}
                onChange={() =>
                  dispatch(
                    setRecoveryParams(
                      recoveryEnabled ? null : { ...defaultRecoveryParams },
                    ),
                  )
                }
                label={recoveryEnabled ? "On" : "Off"}
              />
            </Group>
            {bot.dynamic_position_sizing && (
              <Input.Description display="block">
                Recovery is unavailable while position sizing is enabled.
              </Input.Description>
            )}
          </Stack>
          {bot.market_type === MarketType.FUTURES && (
            <Stack gap={4} mb="sm">
              <Input.Label labelElement="div">
                Dynamic position sizing
              </Input.Label>
              <br />
              <Group gap="xs">
                <Switch
                  id="dynamic_position_sizing"
                  name="dynamic_position_sizing"
                  aria-label={`Dynamic position sizing ${bot.dynamic_position_sizing ? "On" : "Off"}`}
                  checked={bot.dynamic_position_sizing}
                  disabled={
                    recoveryEnabled ||
                    isBusyBot ||
                    bot.status === BotStatus.PENDING
                  }
                  onChange={() => {
                    const enabled = !bot.dynamic_position_sizing;

                    dispatch(
                      setToggle({
                        name: "dynamic_position_sizing",
                        value: enabled,
                      }),
                    );
                    // Scale-ins only run inside the trailing logic.
                    if (enabled) {
                      dispatch(setToggle({ name: "trailing", value: true }));
                    }
                  }}
                  label={bot.dynamic_position_sizing ? "On" : "Off"}
                />
              </Group>
              <Input.Description display="block">
                {recoveryEnabled
                  ? "Unavailable while recovery mode is enabled."
                  : "Adds contracts (25% by default) each time price moves trailing profit in your favour. Turns trailing on."}
              </Input.Description>
            </Stack>
          )}
        </SimpleGrid>
      </Box>
    </Tabs.Panel>
  );
};

export default BaseOrderTab;
