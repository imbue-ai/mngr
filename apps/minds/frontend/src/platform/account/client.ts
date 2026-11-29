// Signing in and out, an account's keys, and the workspace records they
// protect: the part of the adapter that holds what an account's data key
// opens.

import type { AccountAccessGate } from "./access";
import type { AccountAiKeys } from "./aiKeys";
import type { AccountDestroyedWorkspaces } from "./destroyedWorkspaces";
import type { AccountHeldSettings } from "./heldSettings";
import type { AccountLockedAccounts } from "./lockedAccounts";
import type { AccountMasterPassword } from "./masterPassword";
import type { AccountPlan } from "./plan";
import type { AccountSessions } from "./sessions";
import type { AccountSettingsDocument } from "./settingsDocument";
import type { AccountWebLogin } from "./webLogin";
import type { AccountWorkspaceRecords } from "./workspaceRecords";

export interface AccountClient {
  /** What stands between the page and its account, and what opens it. */
  readonly access: AccountAccessGate;
  readonly aiKeys: AccountAiKeys;
  readonly destroyedWorkspaces: AccountDestroyedWorkspaces;
  readonly heldSettings: AccountHeldSettings;
  readonly lockedAccounts: AccountLockedAccounts;
  readonly masterPassword: AccountMasterPassword;
  readonly plan: AccountPlan;
  readonly sessions: AccountSessions;
  readonly settingsDocument: AccountSettingsDocument;
  readonly webLogin: AccountWebLogin;
  readonly workspaceRecords: AccountWorkspaceRecords;
}
