import type { ComputerMasterPasswordQuestion } from "../../computer/masterPasswordQuestion";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopMasterPasswordQuestion(
  transport: DesktopTransport,
): ComputerMasterPasswordQuestion {
  return {
    declineLocalBackups: (accountId) =>
      transport.json(
        `/ui/api/accounts/${segment(accountId)}/master-password/decline-local-backups`,
        { method: "POST" },
      ),
  };
}
