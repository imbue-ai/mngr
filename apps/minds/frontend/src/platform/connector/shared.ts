// The connector client's shared methods: written against the connector's own
// routes, and the same code on every platform. The adapter supplies the
// fetcher, which decides how a request reaches the connector.

import type { Fetcher } from "../result";
import { createConnectorApi } from "./api";
import { createBackupRepositories } from "./backupRepositories";
import type { ConnectorBackupRepositories } from "./backupRepositories";
import { createReferrals } from "./referrals";
import type { ConnectorReferrals } from "./referrals";
import { createMachines } from "./machines";
import type { ConnectorMachines } from "./machines";
import { createNotificationPreferences } from "./notificationPreferences";
import type { ConnectorNotificationPreferences } from "./notificationPreferences";
import { createPlan } from "./plan";
import type { ConnectorPlan } from "./plan";
import { createProfile } from "./profile";
import type { ConnectorProfile } from "./profile";
import { createShareGrants } from "./shareGrants";
import type { ConnectorShareGrants } from "./shareGrants";
import { createShareInvitations } from "./shareInvitations";
import type { ConnectorShareInvitations } from "./shareInvitations";
import { createShareStatus } from "./shareStatus";
import type { ConnectorShareStatus } from "./shareStatus";
import { createUsers } from "./users";
import type { ConnectorUsers } from "./users";
import { createWorkspaceKeys } from "./workspaceKeys";
import type { ConnectorWorkspaceKeys } from "./workspaceKeys";

export interface ConnectorSharedMethods {
  readonly backupRepositories: ConnectorBackupRepositories;
  readonly referrals: ConnectorReferrals;
  readonly machines: ConnectorMachines;
  readonly notificationPreferences: ConnectorNotificationPreferences;
  readonly plan: ConnectorPlan;
  readonly profile: ConnectorProfile;
  readonly shareGrants: ConnectorShareGrants;
  readonly shareInvitations: ConnectorShareInvitations;
  readonly shareStatus: ConnectorShareStatus;
  readonly users: ConnectorUsers;
  readonly workspaceKeys: ConnectorWorkspaceKeys;
}

export function createConnectorSharedMethods(
  fetcher: Fetcher,
): ConnectorSharedMethods {
  const api = createConnectorApi(fetcher);
  return {
    backupRepositories: createBackupRepositories(api),
    referrals: createReferrals(api),
    machines: createMachines(api),
    notificationPreferences: createNotificationPreferences(api),
    plan: createPlan(api),
    profile: createProfile(api, fetcher),
    shareGrants: createShareGrants(api),
    shareInvitations: createShareInvitations(api),
    shareStatus: createShareStatus(api),
    users: createUsers(api),
    workspaceKeys: createWorkspaceKeys(api),
  };
}
