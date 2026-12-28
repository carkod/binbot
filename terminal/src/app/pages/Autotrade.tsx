import {
  Box,
  Button,
  Card,
  Divider,
  Group,
  Input,
  NativeSelect,
  SimpleGrid,
  Stack,
  Switch,
  Text,
  Title,
} from "@mantine/core";
import { useEffect, type FC } from "react";
import { useForm, type FieldValues } from "react-hook-form";
import {
  AUTOTRADE_FIATS,
  useEditSettingsMutation,
  useGetSettingsQuery,
} from "../../features/autotradeApiSlice";
import {
  selectSettings,
  setSettings,
  setSettingsField,
  setSettingsToggle,
} from "../../features/autotradeSlice";
import LightSwitch from "../components/LightSwitch";
import SettingsInput from "../components/SettingsInput";
import { useAppDispatch, useAppSelector } from "../hooks";
import { type AppDispatch } from "../store";

const GRID_PERCENTAGE_FIELDS = new Set([
  "grid_allocation_pct",
  "grid_cash_reserve_pct",
  "max_margin_per_ladder_pct",
]);

export const AutotradePage: FC<{}> = () => {
  const { data } = useGetSettingsQuery();

  const dispatch: AppDispatch = useAppDispatch();

  const { settings } = useAppSelector(selectSettings);

  const [updateSettings] = useEditSettingsMutation();

  const {
    register,
    watch,
    setValue,
    reset,
    handleSubmit,
    formState: { errors },
  } = useForm<FieldValues>({
    mode: "onTouched",
    reValidateMode: "onBlur",
    defaultValues: {
      autotrade: settings.autotrade,
      max_active_autotrade_bots: settings.max_active_autotrade_bots,
      base_order_size: settings.base_order_size,
      fiat: settings.fiat,
      stop_loss: settings.stop_loss,
      take_profit: settings.take_profit,
      trailing: settings.trailing,
      trailing_deviation: settings.trailing_deviation,
      trailing_profit: settings.trailing_profit,
      telegram_signals: settings.telegram_signals,
      autoswitch: settings.autoswitch,
      exchange_id: settings.exchange_id,
      grid_allocation_pct: settings.grid_allocation_pct * 100,
      grid_cash_reserve_pct: settings.grid_cash_reserve_pct * 100,
      grid_total_margin: settings.grid_total_margin,
      grid_level_count: settings.grid_level_count,
      grid_max_active_ladders: settings.grid_max_active_ladders,
      max_margin_per_ladder_pct: settings.max_margin_per_ladder_pct * 100,
      enable_grid_ladders: settings.enable_grid_ladders,
    },
  });

  const handleBlur = (e) => {
    const { name, value } = e.target;

    if (name && value) {
      if (typeof value === "string") {
        dispatch(
          setSettingsField({
            name,
            value: GRID_PERCENTAGE_FIELDS.has(name)
              ? Number(value) / 100
              : value,
          }),
        );
      } else {
        dispatch(setSettingsToggle({ name, value }));
      }
    }
  };

  const saveSettings = async (formData) => {
    if (!data) return;

    await updateSettings({
      ...settings,
      ...formData,
      grid_allocation_pct: Number(formData.grid_allocation_pct) / 100,
      grid_cash_reserve_pct: Number(formData.grid_cash_reserve_pct) / 100,
      max_margin_per_ladder_pct:
        Number(formData.max_margin_per_ladder_pct) / 100,
    }).unwrap();
  };

  useEffect(() => {
    if (data) {
      dispatch(setSettings(data));
    }
  }, [data]);

  useEffect(() => {
    const { unsubscribe } = watch((v, { name }) => {
      if (v && v?.[name] && !GRID_PERCENTAGE_FIELDS.has(name)) {
        if (typeof v[name] === "boolean") {
          dispatch(setSettingsToggle({ name, value: v[name] }));
        } else {
          dispatch(
            setSettingsField({ name, value: v[name] as number | string }),
          );
        }
      }
    });

    if (settings) {
      reset({
        autotrade: settings.autotrade,
        max_active_autotrade_bots: settings.max_active_autotrade_bots,
        base_order_size: settings.base_order_size,
        fiat: settings.fiat,
        stop_loss: settings.stop_loss,
        take_profit: settings.take_profit,
        trailing: settings.trailing,
        trailing_deviation: settings.trailing_deviation,
        trailing_profit: settings.trailing_profit,
        telegram_signals: settings.telegram_signals,
        autoswitch: settings.autoswitch,
        exchange_id: settings.exchange_id,
        grid_allocation_pct: settings.grid_allocation_pct * 100,
        grid_cash_reserve_pct: settings.grid_cash_reserve_pct * 100,
        grid_total_margin: settings.grid_total_margin,
        grid_level_count: settings.grid_level_count,
        grid_max_active_ladders: settings.grid_max_active_ladders,
        max_margin_per_ladder_pct: settings.max_margin_per_ladder_pct * 100,
        enable_grid_ladders: settings.enable_grid_ladders,
      });
    }

    return () => unsubscribe();
  }, [dispatch, settings]);

  return (
    <Box w="100%">
      <form onSubmit={handleSubmit(saveSettings)}>
        <Card mb="md" mt={16}>
          <Box mb="sm">
            <Box>
              <Title order={4}>General bot autotrade</Title>

              <Text fz=".875rem" fw={300} lh={1}>
                These settings trigger Bots automatically given the parameters.
                They use the same services and endpoints as Bots.
              </Text>

              <Text fz=".875rem" fw={300} lh={1}>
                Bots that are autotrade will be set with mode: autotrade
              </Text>
            </Box>
          </Box>

          <Box>
            <Box w="100%">
              <Box>
                <SimpleGrid cols={{ base: 1, md: 4 }}>
                  <Stack gap={4} mb="sm">
                    <Input.Label htmlFor="exchange_id">
                      Select Exchange
                    </Input.Label>

                    <NativeSelect
                      id="exchange_id"
                      name="exchange_id"
                      {...register("exchange_id", {
                        required: true,
                        onBlur: handleBlur,
                        onChange: (e) => {
                          const fiats = AUTOTRADE_FIATS[e.target.value];

                          if (!fiats.includes(settings.fiat)) {
                            setValue("fiat", fiats[0]);
                          }
                        },
                      })}
                    >
                      {Object.keys(AUTOTRADE_FIATS).map((exchange) => (
                        <option key={exchange} value={exchange}>
                          {exchange}
                        </option>
                      ))}
                    </NativeSelect>

                    {errors.exchange_id && (
                      <Input.Error>
                        {errors.exchange_id.message as string}
                      </Input.Error>
                    )}

                    <Input.Description>
                      <strong>Attention:</strong> Critical setting. If this is
                      changed bots, balances, symbols/charts will be set to use
                      this exchange&apos;s data
                    </Input.Description>
                  </Stack>

                  <Box>
                    <label htmlFor="telegram_signals">
                      Send messages to telegram?
                    </label>

                    <br />

                    <LightSwitch
                      value={settings.telegram_signals}
                      name="telegram_signals"
                      register={register}
                      toggle={(name, value) => {
                        setValue(name, !value);

                        dispatch(
                          setSettingsToggle({
                            name: name,
                            value: !value,
                          }),
                        );
                      }}
                    />
                  </Box>

                  <Box></Box>
                </SimpleGrid>

                <SimpleGrid cols={{ base: 1, md: 4 }}>
                  <Box>
                    <label htmlFor="autotrade">Autotrade?</label>

                    <br />

                    <Group gap="xs">
                      <Switch
                        id="autotrade"
                        checked={settings.autotrade}
                        onChange={() => {
                          dispatch(
                            setSettingsToggle({
                              name: "autotrade",
                              value: !settings.autotrade,
                            }),
                          );
                        }}
                        label={settings.autotrade ? "On" : "Off"}
                      />
                    </Group>
                  </Box>

                  <SettingsInput
                    value={settings.max_active_autotrade_bots}
                    name={"max_active_autotrade_bots"}
                    label={"Max active autotrade bots"}
                    handleBlur={handleBlur}
                    register={register}
                  />
                </SimpleGrid>

                <SimpleGrid cols={{ base: 1, md: 4 }}>
                  <SettingsInput
                    value={settings.base_order_size}
                    name={"base_order_size"}
                    label={"Base order size (quantity)"}
                    rightSection={settings.fiat}
                    rightSectionWidth={64}
                    type="text"
                    register={register}
                  />

                  <Stack gap={4} mb="sm">
                    <Input.Label htmlFor="fiat">
                      Fiat currency to use for trading
                    </Input.Label>

                    <NativeSelect
                      id="fiat"
                      {...register("fiat", {
                        required: true,
                        onBlur: handleBlur,
                      })}
                    >
                      {(AUTOTRADE_FIATS[settings.exchange_id] ?? []).map(
                        (fiat) => (
                          <option key={fiat} value={fiat}>
                            {fiat}
                          </option>
                        ),
                      )}
                    </NativeSelect>

                    <Input.Description>
                      Careful! This is a global change of everything, from
                      candlesticks to charts and bots as well as Binquant
                      analytics
                    </Input.Description>
                  </Stack>
                </SimpleGrid>

                <Divider my="sm" />

                <SimpleGrid cols={{ base: 1, md: 4 }}>
                  <SettingsInput
                    value={settings.stop_loss}
                    name={"stop_loss"}
                    label={"Stop loss"}
                    rightSection="%"
                    type="number"
                    register={register}
                  />

                  <Box>
                    <label htmlFor="autoswitch">Autoswitch?</label>

                    <br />

                    <Group gap="xs">
                      <Switch
                        id="autoswitch"
                        checked={settings.autoswitch}
                        onChange={() => {
                          dispatch(
                            setSettingsToggle({
                              name: "autoswitch",
                              value: !settings.autoswitch,
                            }),
                          );
                        }}
                        label={settings.autoswitch ? "On" : "Off"}
                      />
                    </Group>
                  </Box>
                </SimpleGrid>

                <Divider my="sm" />

                <SimpleGrid cols={{ base: 1, md: 4 }}>
                  <Box>
                    <label htmlFor="trailing">Trailing</label>

                    <br />

                    <LightSwitch
                      value={settings.trailing}
                      name="trailing"
                      register={register}
                      toggle={(name, value) => {
                        setValue("trailing", !value);

                        dispatch(
                          setSettingsToggle({
                            name: name,
                            value: !value,
                          }),
                        );
                      }}
                    />
                  </Box>
                </SimpleGrid>

                {settings.trailing ? (
                  <SimpleGrid cols={{ base: 1, md: 4 }}>
                    <SettingsInput
                      value={settings.trailing_deviation}
                      name={"trailing_deviation"}
                      label={"Trailing stop loss"}
                      rightSection="%"
                      type="number"
                      infoText="Should be kept as small as possible as this will increase funds needed to start base_order_size"
                      register={register}
                    />

                    <SettingsInput
                      value={settings.trailing_profit}
                      name={"trailing_profit"}
                      label={"Trail profit"}
                      rightSection="%"
                      type="number"
                      register={register}
                    />
                  </SimpleGrid>
                ) : (
                  <SimpleGrid cols={{ base: 1, md: 4 }}>
                    <SettingsInput
                      value={settings.take_profit}
                      name={"take_profit"}
                      label={"Take profit"}
                      rightSection="%"
                      type="number"
                      register={register}
                    />
                  </SimpleGrid>
                )}
              </Box>
            </Box>
          </Box>
        </Card>

        <Card mb="md" mt={16}>
          <Box mb="sm">
            <Box>
              <Title order={4}>Grid trading</Title>

              <Text fz=".875rem" fw={300} lh={1}>
                Allocation and ladder limits for automatic futures grid
                deployments.
              </Text>
            </Box>
          </Box>

          <Box>
            <Box w="100%">
              <SimpleGrid cols={{ base: 1, md: 4 }}>
                <Box>
                  <label htmlFor="enable_grid_ladders">
                    Enable grid ladders?
                  </label>

                  <br />

                  <Group gap="xs">
                    <Switch
                      id="enable_grid_ladders"
                      checked={settings.enable_grid_ladders}
                      onChange={() => {
                        dispatch(
                          setSettingsToggle({
                            name: "enable_grid_ladders",
                            value: !settings.enable_grid_ladders,
                          }),
                        );
                      }}
                      label={settings.enable_grid_ladders ? "On" : "Off"}
                    />
                  </Group>
                </Box>
              </SimpleGrid>

              {settings.enable_grid_ladders && (
                <>
                  <Divider my="sm" />

                  <SimpleGrid cols={{ base: 1, md: 4 }}>
                    <SettingsInput
                      value={settings.grid_allocation_pct}
                      name={"grid_allocation_pct"}
                      handleBlur={handleBlur}
                      label={"Grid allocation pct"}
                      rightSection="%"
                      type="number"
                      register={register}
                    />

                    <SettingsInput
                      value={settings.grid_cash_reserve_pct}
                      name={"grid_cash_reserve_pct"}
                      handleBlur={handleBlur}
                      label={"Grid cash reserve pct"}
                      rightSection="%"
                      type="number"
                      register={register}
                    />

                    <SettingsInput
                      value={settings.grid_total_margin}
                      name={"grid_total_margin"}
                      label={"Grid total margin"}
                      rightSection={settings.fiat}
                      rightSectionWidth={64}
                      type="number"
                      register={register}
                    />
                  </SimpleGrid>

                  <SimpleGrid cols={{ base: 1, md: 4 }}>
                    <SettingsInput
                      value={settings.grid_level_count}
                      name={"grid_level_count"}
                      label={"Grid level count"}
                      type="number"
                      step={1}
                      register={register}
                    />

                    <SettingsInput
                      value={settings.grid_max_active_ladders}
                      name={"grid_max_active_ladders"}
                      label={"Grid max active ladders"}
                      type="number"
                      step={1}
                      register={register}
                    />

                    <SettingsInput
                      value={settings.max_margin_per_ladder_pct}
                      name={"max_margin_per_ladder_pct"}
                      handleBlur={handleBlur}
                      label={"Max margin per ladder pct"}
                      rightSection="%"
                      type="number"
                      register={register}
                    />
                  </SimpleGrid>
                </>
              )}
            </Box>
          </Box>
        </Card>

        <SimpleGrid cols={1} mt={16} mb={16}>
          <Box>
            <Button color="primary" type="submit" disabled={!data}>
              Save
            </Button>{" "}
          </Box>
        </SimpleGrid>
      </form>
    </Box>
  );
};

export default AutotradePage;
