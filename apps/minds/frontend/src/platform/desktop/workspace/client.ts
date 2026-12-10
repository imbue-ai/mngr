import type { ConnectorClient } from "../../connector/client";
import { createAccountConnectors } from "../../workspace/accountConnectors";
import { createChatMessages } from "../../workspace/chatMessages";
import type { WorkspaceClient } from "../../workspace/client";
import { createHeldSettings } from "../../workspace/heldSettings";
import { createSuggestionSettings } from "../../workspace/suggestionSettings";
import type { WorkspaceServiceFetcher } from "../../workspace/suggestionSettings";
import { WorkspaceUpdateTracker } from "../../workspace/updateTracker";
import type { UpdateTrackerDeps } from "../../workspace/updateTracker";
import { createDesktopHeldSettings } from "../account/heldSettings";
import { createDesktopBackups } from "../computer/backups";
import type { DesktopTransport } from "../transport";
import { workspaceServiceFetcher } from "../transport";
import { createDesktopAddresses } from "./addresses";
import { createDesktopBackupBrowser } from "./backupBrowser";
import { createDesktopBackupService } from "./backupService";
import { createDesktopBackupStorageSupply } from "./backupStorage";
import { createDesktopImages } from "./images";
import {
  createDesktopWorkspaceRoutes,
  desktopCarriersOwnAnswer,
} from "./routes";
import { createDesktopWorkspaceSettings } from "./settingsOptions";
import { createDesktopSharing } from "./sharing";
import { createDesktopUpdates, createRunWatch } from "./updates";
import { createDesktopVisitingAgents } from "./visitingAgents";
import { createDesktopWelcomeChat } from "./welcomeChat";

/** What the workspace client takes of the adapter's other clients: the
 * connector for the operations that reach it, how a stopped workspace's
 * machine is started, for an update asked of one, and the machine client,
 * for what a workspace's machine says of its own software. */
export interface DesktopWorkspaceClientDeps {
  readonly connector: (accountId: string) => ConnectorClient | null;
  readonly startWorkspace: UpdateTrackerDeps["startWorkspace"];
  readonly machine: NonNullable<UpdateTrackerDeps["machine"]>;
}

/** `forwardOrigin`, when given, answers the local forward's origin in place
 * of the one the page was served with. */
export function createDesktopWorkspaceClient(
  transport: DesktopTransport,
  deps: DesktopWorkspaceClientDeps,
  forwardOrigin?: () => string,
): WorkspaceClient {
  // One for the client: it keeps what each workspace says it serves.
  const routes = createDesktopWorkspaceRoutes(transport);
  const heldSettings = createHeldSettings(
    routes,
    createDesktopHeldSettings(transport).forWorkspace,
  );
  const settings = createDesktopWorkspaceSettings(transport);
  const serviceFetcher: WorkspaceServiceFetcher = (workspaceId, serviceName) =>
    workspaceServiceFetcher(transport.raw, workspaceId, serviceName);
  const supplyStorage = createDesktopBackupStorageSupply(transport, {
    routes,
    settings,
    connector: deps.connector,
  });
  const tracker = new WorkspaceUpdateTracker({
    routes,
    heldSettings,
    startWorkspace: deps.startWorkspace,
    supplyStorage,
    onRunUnderWay: createRunWatch(transport),
    machine: deps.machine,
  });
  return {
    accountConnectors: createAccountConnectors(routes),
    addresses: createDesktopAddresses(forwardOrigin),
    backupBrowser: createDesktopBackupBrowser(
      routes,
      createDesktopBackups(transport),
    ),
    backupService: createDesktopBackupService(transport, {
      routes,
      // A page's attempt is the window's own: the read `onChanged` asks for
      // then supplies nothing more.
      supplyStorage: tracker.countingSupplies(supplyStorage),
      onChanged: (workspaceId) => tracker.refresh(workspaceId),
    }),
    chatMessages: createChatMessages(serviceFetcher, desktopCarriersOwnAnswer),
    heldSettings: tracker.readingAfterWrites(heldSettings),
    images: createDesktopImages(transport),
    readings: tracker,
    routes,
    settings,
    sharing: createDesktopSharing(transport, routes, deps.connector),
    suggestionSettings: createSuggestionSettings(routes, serviceFetcher),
    updates: createDesktopUpdates(transport, tracker, heldSettings),
    visitingAgents: createDesktopVisitingAgents(transport, routes),
    welcomeChat: createDesktopWelcomeChat(transport),
  };
}
