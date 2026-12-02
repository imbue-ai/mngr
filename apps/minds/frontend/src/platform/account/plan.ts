// An account's plan and usage, read from the connector and put in the shape
// the accounts page draws: the same code on every platform. A platform
// supplies how the connector is asked, and what it alone knows of the
// section.

import type { AccountPlanView, TrimStatus } from "../../models/accountsDetail";
import {
  connectorFailureOf,
  connectorReadFailureKindOf,
} from "../connector/failure";
import type { ConnectorReadFailureKind } from "../connector/failure";
import type { AccountInfo, BackupUsage } from "../connector/plan";
import { TextResponseBody } from "../result";
import type { ClientResult, RequestResult } from "../result";
import { isLoginLapsed } from "../workspace/refusals";
import { accountPlanViewOf, withBackupStorageUsage } from "./planView";

/** Why the connector did not answer an account's plan. */
export interface AccountPlanFailure {
  readonly kind: ConnectorReadFailureKind;
  /** The connector's own sentence, or the status it answered with. */
  readonly detail: string;
}

/** What a platform itself knows of an account's plan section. */
export interface AccountPlanContext {
  /** How a cleanup of the account's backups stands; null when none ran. */
  readonly trim_status: TrimStatus | null;
  /** The privacy policy the plan choice links to; "" when it is not known. */
  readonly privacy_policy_url: string;
}

export interface AccountPlanAnswer extends AccountPlanContext {
  /** The plan and its usage; null when the connector did not answer them. */
  readonly plan_view: AccountPlanView | null;
  /** Why `plan_view` is null. */
  readonly failure?: AccountPlanFailure;
}

/** The plan an account is on. */
export interface AccountPlan {
  /** The plan, what the account has used of it, and how a backup cleanup
   * for the account stands. */
  get(accountId: string): Promise<RequestResult>;
}

/** The connector reads the section is built from. */
export interface AccountPlanSource {
  account(): Promise<ClientResult<AccountInfo>>;
  backupUsage(): Promise<ClientResult<BackupUsage>>;
}

export interface AccountPlanDeps {
  /** How the connector is asked about an account; null for an account that
   * has no session with it. */
  readonly source: (accountId: string) => AccountPlanSource | null;
  /** What the platform alone knows of the section, answered as an
   * `AccountPlanContext`. A platform that knows nothing more gives none. */
  readonly context?: (accountId: string) => Promise<RequestResult>;
}

const NO_CONTEXT: AccountPlanContext = {
  trim_status: null,
  privacy_policy_url: "",
};

const NO_SESSION: AccountPlanFailure = {
  kind: "NOT_SIGNED_IN",
  detail:
    "The account is not in this computer's account list, or the list could not be read.",
};

function isUnreadable(body: unknown): boolean {
  return (
    body === null ||
    typeof body !== "object" ||
    body instanceof TextResponseBody
  );
}

function isBackupUsage(body: unknown): body is BackupUsage {
  const { used_bytes, quota_bytes } = (body ?? {}) as Partial<BackupUsage>;
  return typeof used_bytes === "number" && typeof quota_bytes === "number";
}

function contextOf(body: unknown): AccountPlanContext {
  const { trim_status, privacy_policy_url } =
    body as Partial<AccountPlanContext>;
  return {
    trim_status: trim_status ?? null,
    privacy_policy_url:
      typeof privacy_policy_url === "string" ? privacy_policy_url : "",
  };
}

export function createAccountPlan(deps: AccountPlanDeps): AccountPlan {
  return {
    async get(accountId) {
      const source = deps.source(accountId);
      const [context, account, stored] = await Promise.all([
        deps.context?.(accountId) ?? null,
        source?.account() ?? null,
        source?.backupUsage() ?? null,
      ]);
      // A platform that could not say its own part has not answered the
      // section: its failure is the read's.
      if (context !== null && (!context.ok || isUnreadable(context.body)))
        return context;
      const known = context === null ? NO_CONTEXT : contextOf(context.body);
      const answer = (
        body: Pick<AccountPlanAnswer, "plan_view" | "failure">,
      ): ClientResult<AccountPlanAnswer> => ({
        ok: true,
        status: 200,
        body: { ...body, ...known },
      });
      if (account === null)
        return answer({ plan_view: null, failure: NO_SESSION });
      if (!account.ok) {
        // Nothing reached the connector: a page words that as its own
        // platform's trouble, and not as an answer about the account.
        if (account.status === 0 || isLoginLapsed(account)) return account;
        return answer({
          plan_view: null,
          failure: {
            kind: connectorReadFailureKindOf(account),
            detail:
              connectorFailureOf(account).message || `HTTP ${account.status}`,
          },
        });
      }
      // The account's answer alone, when the store did not say.
      const info =
        stored?.ok === true && isBackupUsage(stored.body)
          ? withBackupStorageUsage(account.body, stored.body)
          : account.body;
      return answer({ plan_view: accountPlanViewOf(info) });
    },
  };
}
