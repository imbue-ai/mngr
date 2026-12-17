import type { AccountSessions } from "../../account/sessions";
import { segment } from "../paths";
import { formPostInit, requestKeepingNoAnswerReason } from "../requests";
import type { DesktopTransport } from "../transport";

export function createDesktopSessions(
  transport: DesktopTransport,
): AccountSessions {
  return {
    signOut: (accountId) =>
      requestKeepingNoAnswerReason(
        transport,
        `/accounts/${segment(accountId)}/logout`,
        formPostInit({}),
      ),
    chooseAccountUrl: () => "",
    desktopDownloadUrl: () => "",
  };
}
