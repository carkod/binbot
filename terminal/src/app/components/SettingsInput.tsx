import { Input, Stack, TextInput } from "@mantine/core";
import type { ChangeEvent, FC, FocusEventHandler } from "react";

type SettingsInputProps = {
  value?: string | number;
  name?: string;
  label: string;
  handleChange?: (e: ChangeEvent<HTMLInputElement>) => void;
  handleBlur?: FocusEventHandler<HTMLInputElement>;
  errorMsg?: string;
  infoText?: string;
  type?: "text" | "number";
  step?: string | number;
  register?: any;
  required?: boolean;
  rightSection?: string;
  rightSectionWidth?: number;
};

const SettingsInput: FC<SettingsInputProps> = ({
  value,
  name,
  label,
  handleChange,
  handleBlur,
  errorMsg,
  infoText,
  register,
  type = "text",
  step,
  required = false,
  rightSection,
  rightSectionWidth,
}) => {
  const inputStep = step ?? (type === "number" ? "any" : undefined);

  return (
    <Stack gap={4} mb="sm">
      <Input.Label htmlFor={name}>{label}</Input.Label>

      <TextInput
        id={name}
        onChange={handleChange}
        defaultValue={type === "number" ? String(value) : value}
        type={type}
        step={inputStep}
        rightSection={rightSection}
        rightSectionWidth={rightSectionWidth}
        rightSectionPointerEvents="none"
        {...register(name, { required: required, onBlur: handleBlur })}
        error={!!errorMsg}
      />

      {errorMsg && <Input.Error>{errorMsg}</Input.Error>}

      {infoText && <Input.Description>{infoText}</Input.Description>}
    </Stack>
  );
};

export default SettingsInput;
