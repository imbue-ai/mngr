import type { ComputerBackupTrim } from "../../computer/backupTrim";
import { segment } from "../paths";
import { formPostInit, requestKeepingNoAnswerReason } from "../requests";
import type { DesktopTransport } from "../transport";

export function createDesktopBackupTrim(
  transport: DesktopTransport,
): ComputerBackupTrim {
  return {
    start: (accountId) =>
      requestKeepingNoAnswerReason(
        transport,
        `/accounts/${segment(accountId)}/trim-backups`,
        formPostInit({}),
      ),
  };
}
