// Signing in and out, an account's keys, and the workspace records they
// protect: the part of the adapter that holds what an account's data key
// opens.

import type { AccountAccessGate } from "./access";
import type { AccountAiKeys } from "./aiKeys";
import type { AccountDestroyedWorkspaces } from "./destroyedWorkspaces";
import type { AccountHeldSettings } from "./heldSettings";
import type { AccountMasterPassword } from "./masterPassword";
import type { AccountPlan } from "./plan";
import type { AccountProfile } from "./profile";
import type { AccountReportingChoice } from "./reportingChoice";
import type { AccountSessions } from "./sessions";
import type { AccountSettingsDocument } from "./settingsDocument";
import type { AccountWebLogin } from "./webLogin";
import type { AccountWorkspaceRecords } from "./workspaceRecords";

export interface AccountClient {
  /** What stands between the page and its account. */
  readonly access: AccountAccessGate;
  readonly aiKeys: AccountAiKeys;
  readonly destroyedWorkspaces: AccountDestroyedWorkspaces;
  readonly heldSettings: AccountHeldSettings;
  readonly masterPassword: AccountMasterPassword;
  readonly plan: AccountPlan;
  /** The account's own display name and profile picture. */
  readonly profile: AccountProfile;
  /** Null on a platform where the choice is not the account's
   * (`hasAccountReportingChoice`). */
  readonly reportingChoice: AccountReportingChoice | null;
  readonly sessions: AccountSessions;
  readonly settingsDocument: AccountSettingsDocument;
  readonly webLogin: AccountWebLogin;
  readonly workspaceRecords: AccountWorkspaceRecords;
}
