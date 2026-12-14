import type { components } from "../../generated/connector";
import { TextResponseBody } from "../result";
import type { ClientResult, RequestOutcome } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";
import { connectorFailureOf } from "./failure";

export type PlanSwitched = components["schemas"]["SetPlanResponse"];
export type AccountInfo = components["schemas"]["AccountInfoWithTunnelFields"];
export type BackupUsage = components["schemas"]["BackupUsage"];

/** The plan the account is on. */
export interface ConnectorPlan {
  /** The plan, what it allows, and what the account has used of it. */
  get(): Promise<ClientResult<AccountInfo>>;
  /** What the account's backups hold, and the limit on that, as the backup
   * store itself counts them. */
  backupUsage(): Promise<ClientResult<BackupUsage>>;
  /** Switch the account to a plan; re-selecting its own plan changes nothing. */
  set(plan: string): Promise<ClientResult<PlanSwitched>>;
}

export function createPlan(api: ConnectorApi): ConnectorPlan {
  return {
    get: () => connectorResult(api.GET("/account")),
    backupUsage: () => connectorResult(api.GET("/backups/usage")),
    set: (plan) =>
      connectorResult(api.POST("/account/plan", { body: { plan } })),
  };
}

const REFUSAL_STATUS = 403;
// 'waitlisted' and 'waitlist' here are legacy synonyms for 'is a guest account'.
const GUEST_REFUSAL_CODE = "waitlisted";
const GUEST_REFUSAL_FALLBACK_REASON = "This account is on the waitlist.";

/** The connector's own sentence for why it refused a plan switch, which
 * trying again does not change; null when the failure states none (any other
 * failure, a refusal for a quota included). */
export function planSwitchRefusalReasonOf(
  outcome: RequestOutcome,
): string | null {
  if (outcome.answeredBy !== "upstream" || outcome.status !== REFUSAL_STATUS)
    return null;
  const body = outcome.body;
  if (body === null || body instanceof TextResponseBody) return null;
  const detail = body["detail"];
  if (typeof detail === "string") return detail === "" ? null : detail;
  if (detail === null || typeof detail !== "object") return null;
  const { code, message } = connectorFailureOf(outcome);
  return code === GUEST_REFUSAL_CODE
    ? message || GUEST_REFUSAL_FALLBACK_REASON
    : null;
}
