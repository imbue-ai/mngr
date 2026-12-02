import { createAccountPlan } from "../../account/plan";
import type { AccountPlan } from "../../account/plan";
import type { ConnectorClient } from "../../connector/client";
import { segment } from "../paths";
import { requestKeepingNoAnswerReason } from "../requests";
import type { DesktopTransport } from "../transport";

/** The shared plan read over an account's connector client. The local
 * backend adds what it alone knows: how a cleanup of the account's backups
 * stands, which it runs, and the tier's privacy policy. */
export function createDesktopPlan(
  transport: DesktopTransport,
  connector: (accountId: string) => ConnectorClient | null,
): AccountPlan {
  return createAccountPlan({
    source(accountId) {
      const client = connector(accountId);
      return client === null
        ? null
        : {
            account: () => client.plan.get(),
            backupUsage: () => client.plan.backupUsage(),
          };
    },
    context: (accountId) =>
      requestKeepingNoAnswerReason(
        transport,
        `/ui/api/accounts/${segment(accountId)}/plan-context`,
        { credentials: "same-origin" },
      ),
  });
}
