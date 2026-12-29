import {
  Box,
  Button,
  Card,
  Divider,
  SimpleGrid,
  Text,
  Title,
} from "@mantine/core";
import { useForm, type FieldValues } from "react-hook-form";
import type { AutotradeSettings } from "../../features/autotradeApiSlice";
import { useEditPaperSettingsMutation } from "../../features/paperTradingApiSlice";
import LightSwitch from "./LightSwitch";
import SettingsInput from "./SettingsInput";

const NUMBER_FIELDS = [
  "max_active_autotrade_bots",
  "base_order_size",
  "stop_loss",
  "take_profit",
  "trailing_deviation",
  "trailing_profit",
] as const;

type PaperSettingsFormProps = {
  settings: AutotradeSettings;
};

/** The autotrade settings that apply to paper bots. */
export default function PaperSettingsForm({
  settings,
}: PaperSettingsFormProps) {
  const [updateSettings, { isLoading }] = useEditPaperSettingsMutation();

  const { register, watch, handleSubmit } = useForm<FieldValues>({
    values: settings,
  });

  const trailing = watch("trailing", settings.trailing);

  const save = (form: FieldValues) =>
    updateSettings({
      ...settings,
      ...form,
      ...Object.fromEntries(
        NUMBER_FIELDS.map((field) => [field, Number(form[field])]),
      ),
    });

  return (
    <form onSubmit={handleSubmit(save)}>
      <Card mb="md">
        <Title order={4}>Paper autotrade</Title>

        <Text fz=".875rem" fw={300} mb="sm">
          Paper bots trade {settings.fiat} futures on a simulated Hyperliquid.
          No real orders are sent.
        </Text>

        <SimpleGrid cols={{ base: 1, md: 4 }}>
          <Box>
            <label htmlFor="autotrade">Autotrade?</label>

            <LightSwitch
              value={watch("autotrade", settings.autotrade)}
              name="autotrade"
              register={register}
            />
          </Box>

          <Box>
            <label htmlFor="telegram_signals">Send messages to telegram?</label>

            <LightSwitch
              value={watch("telegram_signals", settings.telegram_signals)}
              name="telegram_signals"
              register={register}
            />
          </Box>

          <SettingsInput
            value={settings.max_active_autotrade_bots}
            name="max_active_autotrade_bots"
            label="Max active autotrade bots"
            type="number"
            step={1}
            register={register}
          />

          <SettingsInput
            value={settings.base_order_size}
            name="base_order_size"
            label="Base order size (quantity)"
            rightSection={settings.fiat}
            rightSectionWidth={64}
            type="number"
            register={register}
          />
        </SimpleGrid>

        <Divider my="sm" />

        <SimpleGrid cols={{ base: 1, md: 4 }}>
          <SettingsInput
            value={settings.stop_loss}
            name="stop_loss"
            label="Stop loss"
            rightSection="%"
            type="number"
            register={register}
          />

          <Box>
            <label htmlFor="trailing">Trailing</label>

            <LightSwitch value={trailing} name="trailing" register={register} />
          </Box>

          {trailing ? (
            <>
              <SettingsInput
                value={settings.trailing_deviation}
                name="trailing_deviation"
                label="Trailing stop loss"
                rightSection="%"
                type="number"
                register={register}
              />

              <SettingsInput
                value={settings.trailing_profit}
                name="trailing_profit"
                label="Trail profit"
                rightSection="%"
                type="number"
                register={register}
              />
            </>
          ) : (
            <SettingsInput
              value={settings.take_profit}
              name="take_profit"
              label="Take profit"
              rightSection="%"
              type="number"
              register={register}
            />
          )}
        </SimpleGrid>
      </Card>

      <Button color="primary" type="submit" loading={isLoading} mb="md">
        Save
      </Button>
    </form>
  );
}
