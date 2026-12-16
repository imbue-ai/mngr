// The connector, for one account.

import type { ConnectorBackupRepositories } from "./backupRepositories";
import type { ConnectorClientPermissions } from "./clientPermissions";
import type { ConnectorReferrals } from "./referrals";
import type { ConnectorMachines } from "./machines";
import type { ConnectorNotificationPreferences } from "./notificationPreferences";
import type { ConnectorPlan } from "./plan";
import type { ConnectorProfile } from "./profile";
import type { ConnectorShareGrants } from "./shareGrants";
import type { ConnectorShareInvitations } from "./shareInvitations";
import type { ConnectorShareStatus } from "./shareStatus";
import type { ConnectorSharedWithMe } from "./sharedWithMe";
import type { ConnectorShares } from "./shares";
import type { ConnectorUsers } from "./users";
import type { ConnectorWorkspaceKeys } from "./workspaceKeys";

export interface ConnectorClient {
  readonly backupRepositories: ConnectorBackupRepositories;
  /** What the account decided each workspace's pages may use of the user's
   * computer; null where the account keeps no such decisions (capability
   * `keepsClientPermissionsInAccount`). */
  readonly clientPermissions: ConnectorClientPermissions | null;
  readonly referrals: ConnectorReferrals;
  readonly machines: ConnectorMachines;
  readonly notificationPreferences: ConnectorNotificationPreferences;
  readonly plan: ConnectorPlan;
  readonly profile: ConnectorProfile;
  readonly shareGrants: ConnectorShareGrants;
  readonly shareInvitations: ConnectorShareInvitations;
  readonly shareStatus: ConnectorShareStatus;
  readonly sharedWithMe: ConnectorSharedWithMe;
  readonly shares: ConnectorShares;
  readonly users: ConnectorUsers;
  readonly workspaceKeys: ConnectorWorkspaceKeys;
}
