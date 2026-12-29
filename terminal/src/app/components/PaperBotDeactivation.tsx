import { VisuallyHidden } from "@mantine/core";
import { useDeactivatePaperBotMutation } from "../../features/paperTradingApiSlice";
import ConfirmModal from "./ConfirmModal";

type PaperBotDeactivationProps = {
  /** The bot to close, or null while nothing is asked. */
  botId: string | null;
  onClose: () => void;
};

export default function PaperBotDeactivation({
  botId,
  onClose,
}: PaperBotDeactivationProps) {
  const [deactivate] = useDeactivatePaperBotMutation();

  return (
    <ConfirmModal
      show={!!botId}
      onClose={onClose}
      handleActions={() => {
        // The mutation reports success or failure itself.
        deactivate(botId);
        onClose();
      }}
      primary={
        <>
          <i className="fa-solid fa-power-off" />

          <VisuallyHidden>Confirm deactivation</VisuallyHidden>
        </>
      }
    >
      This closes the paper bot&apos;s position on the simulated exchange.
    </ConfirmModal>
  );
}
