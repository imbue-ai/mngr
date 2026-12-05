import { createAccountProfile } from "../../account/profile";
import type { AccountProfile } from "../../account/profile";
import type { ConnectorClient } from "../../connector/client";
import { segment } from "../paths";
import { requestKeepingNoAnswerReason } from "../requests";
import type { DesktopTransport } from "../transport";

/** The shared profile changes over an account's connector client. The local
 * backend holds the account's name and picture as the plugin's session file
 * has them, so it is told to read them again after a change. */
export function createDesktopProfile(
  transport: DesktopTransport,
  connector: (accountId: string) => ConnectorClient | null,
): AccountProfile {
  return createAccountProfile({
    connector: (accountId) => connector(accountId)?.profile ?? null,
    identityChanged: async (accountId) => {
      const refreshed = await requestKeepingNoAnswerReason(
        transport,
        `/ui/api/accounts/${segment(accountId)}/identity/refresh`,
        { method: "POST", credentials: "same-origin" },
      );
      // The shared changes log a read that rejects, and a request never does.
      if (!refreshed.ok) {
        throw new Error(`The identity refresh was answered with status ${refreshed.status}`, { cause: refreshed });
      }
    },
  });
}
