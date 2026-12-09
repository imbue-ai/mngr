// A workspace's own state: what its container owns and serves.

import type { WorkspaceAccountConnectors } from "./accountConnectors";
import type { WorkspaceAddresses } from "./addresses";
import type { WorkspaceBackupBrowser } from "./backupBrowser";
import type { WorkspaceBackupService } from "./backupService";
import type { WorkspaceChatMessages } from "./chatMessages";
import type { WorkspaceHeldSettings } from "./heldSettings";
import type { WorkspaceImages } from "./images";
import type { WorkspaceReadings } from "./readings";
import type { WorkspaceRoutes } from "./routes";
import type { WorkspaceSettings } from "./settingsOptions";
import type { WorkspaceSharing } from "./sharing";
import type { WorkspaceSuggestionSettings } from "./suggestionSettings";
import type { WorkspaceUpdates } from "./updates";
import type { WorkspaceVisitingAgents } from "./visitingAgents";
import type { WorkspaceWelcomeChat } from "./welcomeChat";

export interface WorkspaceClient {
  /** Whether the workspace's agents load the connectors of their own AI
   * accounts. */
  readonly accountConnectors: WorkspaceAccountConnectors;
  readonly addresses: WorkspaceAddresses;
  /** The backups a workspace's repository holds: listing and downloading. */
  readonly backupBrowser: WorkspaceBackupBrowser;
  readonly backupService: WorkspaceBackupService;
  readonly chatMessages: WorkspaceChatMessages;
  /** What the workspace holds of its owning account's settings. */
  readonly heldSettings: WorkspaceHeldSettings;
  readonly images: WorkspaceImages;
  /** What was last read of each workspace, and when it is read again. */
  readonly readings: WorkspaceReadings;
  /** The workspace's own routes, which every shared method calls through. */
  readonly routes: WorkspaceRoutes;
  /** What the workspace's pages in Settings show and offer. */
  readonly settings: WorkspaceSettings;
  readonly sharing: WorkspaceSharing;
  readonly suggestionSettings: WorkspaceSuggestionSettings;
  readonly updates: WorkspaceUpdates;
  readonly visitingAgents: WorkspaceVisitingAgents;
  readonly welcomeChat: WorkspaceWelcomeChat;
}
