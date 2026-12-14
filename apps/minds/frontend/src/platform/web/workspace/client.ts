// The workspace client on the web: every request goes from the page to the
// workspace at its share address, with the workspace's session cookie.

import type { AccountClient } from "../../account/client";
import type { ConnectorClient } from "../../connector/client";
import type { Schedule } from "../../lifecycle/operation";
import { createAccountConnectors } from "../../workspace/accountConnectors";
import { oneSupplyAtATime, supplyBackupStorage } from "../../workspace/backups";
import { createRouteChatMessages } from "../../workspace/chatMessages";
import type { WorkspaceClient } from "../../workspace/client";
import { createHeldSettings } from "../../workspace/heldSettings";
import type { WorkspaceRoutes } from "../../workspace/routes";
import { unlessNewerWorkspace } from "../../workspace/sharingFailures";
import { createSuggestionSettings } from "../../workspace/suggestionSettings";
import { WorkspaceUpdateTracker } from "../../workspace/updateTracker";
import type { UpdateTrackerDeps } from "../../workspace/updateTracker";
import { createGatewayVisitingAgents } from "../../workspace/visitingAgents";
import { notOffered } from "../notOffered";
import { createWebAddresses } from "./addresses";
import { createWebBackupBrowser } from "./backupBrowser";
import type { WebBackupBrowserDeps } from "./backupBrowser";
import { createWebBackupService } from "./backupService";
import type { WorkspacePictures } from "./pictures";
import type { WorkspaceReach } from "./reach";
import { createRouteOnly } from "./routeOnly";
import { createWebWorkspaceSettings } from "./settingsOptions";
import type { WebWorkspaceSettingsDeps } from "./settingsOptions";
import { createWebSharing } from "./sharing";
import { createWebUpdates } from "./updates";

export interface WebWorkspaceClientDeps {
  readonly reach: WorkspaceReach;
  /** The workspace's routes, one for the tab: it keeps what each workspace
   * says it serves. */
  readonly routes: WorkspaceRoutes;
  readonly pictures: WorkspacePictures;
  /** The path the app's own pages are served under. */
  readonly routePrefix: string;
  readonly account: AccountClient;
  readonly records: WebWorkspaceSettingsDeps["records"];
  readonly session: WebWorkspaceSettingsDeps["session"];
  readonly connector: (accountId: string) => ConnectorClient | null;
  /** The signed-in account's id, or "" when none is. */
  readonly accountId: () => string;
  readonly isMasterPasswordNeededForOwnStorage: WebBackupBrowserDeps["isMasterPasswordNeededForOwnStorage"];
  readonly startWorkspace: UpdateTrackerDeps["startWorkspace"];
  /** The machine client, for what a workspace's machine says of its own software. */
  readonly machine: NonNullable<UpdateTrackerDeps["machine"]>;
  /** An update action was taken on some workspace. */
  readonly onUpdateAction: () => void;
  /** Whether anyone can see the page. */
  readonly isVisible?: () => boolean;
  /** Calls `tick` after `milliseconds`, and answers how to call that off. */
  readonly schedule?: UpdateTrackerDeps["schedule"];
  readonly now?: () => number;
}

export function createWebWorkspaceClient(
  deps: WebWorkspaceClientDeps,
): WorkspaceClient {
  const { reach, routes, account, schedule, now } = deps;
  const routeOnly = createRouteOnly(routes);
  const heldSettings = createHeldSettings(
    routes,
    account.heldSettings.forWorkspace,
  );
  const wait: Schedule | undefined =
    schedule === undefined
      ? undefined
      : (callback, milliseconds) => void schedule(callback, milliseconds);
  // A workspace the web acts on is the signed-in account's, so its storage
  // is asked for as that account.
  const supplyStorage = oneSupplyAtATime((workspaceId) => {
    const accountId = deps.accountId();
    const connector = accountId === "" ? null : deps.connector(accountId);
    return supplyBackupStorage(
      {
        routes,
        repositories: connector?.backupRepositories ?? null,
        ...(wait === undefined ? {} : { schedule: wait }),
      },
      workspaceId,
    );
  });
  const tracker = new WorkspaceUpdateTracker({
    routes,
    heldSettings,
    startWorkspace: deps.startWorkspace,
    supplyStorage,
    machine: deps.machine,
    ...(deps.isVisible === undefined ? {} : { isVisible: deps.isVisible }),
    ...(schedule === undefined ? {} : { schedule }),
    ...(now === undefined ? {} : { now: () => new Date(now()) }),
  });
  const gatewayAgents = createGatewayVisitingAgents((workspaceId) =>
    reach.addresses.get(workspaceId) === null
      ? null
      : {
          fetcher: reach.gatewayFetcher(workspaceId),
          // Read once the request has learned it: an invite names the
          // origin an agent joins at only after the gateway answered.
          get authOrigin() {
            return reach.gatewayOriginOf(workspaceId) ?? "";
          },
        },
  );
  return {
    accountConnectors: createAccountConnectors(routes),
    addresses: createWebAddresses(
      reach.addresses,
      deps.routePrefix,
      reach.browser,
      deps.accountId,
    ),
    backupBrowser: createWebBackupBrowser({
      routes,
      routeOnly,
      reach,
      isMasterPasswordNeededForOwnStorage:
        deps.isMasterPasswordNeededForOwnStorage,
    }),
    backupService: createWebBackupService({
      routes,
      routeOnly,
      supplyStorage,
      onChanged: (workspaceId) => tracker.refresh(workspaceId),
    }),
    // The chat app admits a request from no other site, so a message goes
    // through the workspace's own routes, whose shell passes it on.
    chatMessages: createRouteChatMessages(routes),
    heldSettings,
    images: deps.pictures.images,
    readings: tracker,
    routes,
    settings: createWebWorkspaceSettings({
      records: deps.records,
      session: deps.session,
      addresses: reach.addresses,
    }),
    sharing: createWebSharing(routes, routeOnly, deps.connector, deps.pictures),
    // The switches are read and written through the workspace's own routes.
    // A workspace from before them has only its chat app's, which admit a
    // request from no other site, so the web names no way to that app.
    suggestionSettings: createSuggestionSettings(routes),
    updates: createWebUpdates(tracker, heldSettings, deps.onUpdateAction),
    visitingAgents: {
      list: (workspaceId) =>
        unlessNewerWorkspace(routes, workspaceId, () =>
          gatewayAgents.list(workspaceId),
        ),
      invite: (workspaceId, scope) =>
        unlessNewerWorkspace(routes, workspaceId, () =>
          gatewayAgents.invite(workspaceId, scope),
        ),
      revoke: (workspaceId, agentId) =>
        unlessNewerWorkspace(routes, workspaceId, () =>
          gatewayAgents.revoke(workspaceId, agentId),
        ),
      editApps: (workspaceId, agentId, change) =>
        unlessNewerWorkspace(routes, workspaceId, () =>
          gatewayAgents.editApps(workspaceId, agentId, change),
        ),
      listInvites: (workspaceId) =>
        unlessNewerWorkspace(routes, workspaceId, () =>
          gatewayAgents.listInvites(workspaceId),
        ),
      cancelInvite: (workspaceId, inviteId) =>
        unlessNewerWorkspace(routes, workspaceId, () =>
          gatewayAgents.cancelInvite(workspaceId, inviteId),
        ),
    },
    // What the desktop records of the cover lifting is kept by its backend.
    welcomeChat: {
      recordLanding: () => Promise.resolve(notOffered()),
    },
  };
}
