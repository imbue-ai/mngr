// The desktop's platform adapter: every client reaches its server through
// the local backend.

import { electronBridge } from "../../electron-bridge";
import type { UiBootstrap } from "../../generated/ui";
import type { PlatformAdapter, StateFeed } from "../adapter";
import type { Capabilities } from "../capabilities";
import type { ConnectorClient } from "../connector/client";
import { DEVICE_ACCOUNT_ID } from "../deviceAccount";
import { createDesktopNotices } from "./notices";
import { startThroughLifecycle } from "../workspace/updateTracker";
import { createDesktopAccountClient } from "./account/client";
import { createDesktopBugReports } from "./bugReports";
import { createDesktopComputerClient } from "./computer/client";
import { createDesktopConnectorClient } from "./connector/client";
import { createDesktopErrorReports } from "./errorReports";
import { UiChannelClient } from "./feed/channel";
import { installProfiling, span } from "./profiling";
import { createDesktopLifecycleClient } from "./lifecycle/client";
import { createDesktopMachineClient } from "./machine/client";
import { browserDesktopTransport } from "./transport";
import { createDesktopWorkspaceClient } from "./workspace/client";
import type { DesktopTransport } from "./transport";

function desktopCapabilities(): Capabilities {
  // The shell's facilities are read when asked for, not when the adapter is
  // built: the bridge answers from the shell's own state.
  return {
    hasComputer: true,
    hasDeviceAccount: true,
    hasMultipleAccounts: true,
    hasAccountChoicePage: false,
    hasLocalProviders: true,
    hasBackupRestore: true,
    hasBackupServiceCheck: true,
    hasMachinePermissions: true,
    hasServiceSignIn: true,
    get hasAppUpdates() {
      return electronBridge.isDesktop;
    },
    hasOperationLogs: true,
    hasBackupDestinationChoice: true,
    hasPublishing: true,
    keepsClientPermissionsInAccount: false,
    hasTemplateChoice: true,
    hasCreateChannelChoice: false,
    hasKeyRememberChoice: false,
    hasAccountReportingChoice: false,
    hasBugReports: true,
    hasDesktopDownloadPage: false,
    get canQuitApp() {
      return electronBridge.canQuitApp;
    },
    get canRelaunchApp() {
      return electronBridge.canRelaunchApp;
    },
    get canPopOut() {
      return electronBridge.canPopOut;
    },
    get canConfigureShortcuts() {
      return electronBridge.canConfigureShortcuts;
    },
    get canOpenFullDiskAccessSettings() {
      return electronBridge.canOpenFullDiskAccessSettings;
    },
    get opensExternalLinks() {
      return electronBridge.opensExternalLinks;
    },
  };
}

/** What the page was served with: null for a page served with nothing, and
 * where there is no window to have been served one. */
function servedBootstrap(): UiBootstrap | null {
  if (typeof window === "undefined") return null;
  return window.__MINDS_BOOTSTRAP__ ?? null;
}

/** `forwardOrigin`, when given, answers the local forward's origin in place
 * of the one the page was served with. */
export function createDesktopAdapter(
  transport: DesktopTransport = browserDesktopTransport(),
  forwardOrigin?: () => string,
): PlatformAdapter {
  // Made when first asked for: an adapter built over a test's fake has no
  // socket to its backend.
  let feed: StateFeed | null = null;
  // One connector client for each account, made when first asked for: what
  // others share with an account is held between its calls.
  const connectorClients = new Map<string, ConnectorClient>();
  const connector = (accountId: string): ConnectorClient | null => {
    if (accountId === DEVICE_ACCOUNT_ID) return null;
    let client = connectorClients.get(accountId);
    if (client === undefined) {
      client = createDesktopConnectorClient(transport, accountId);
      connectorClients.set(accountId, client);
    }
    return client;
  };
  const account = createDesktopAccountClient(transport, connector);
  // The workspace client starts machines through the lifecycle client, so
  // that one is made first. What it is told of a machine it ran is the
  // workspace client's to read again, which is there by the time any start
  // has ended.
  const lifecycle = createDesktopLifecycleClient(
    transport,
    connector,
    (workspaceId) => workspace.readings.refresh(workspaceId),
  );
  const machine = createDesktopMachineClient(transport);
  const workspace = createDesktopWorkspaceClient(
    transport,
    {
      connector,
      startWorkspace: startThroughLifecycle(lifecycle.workspaces),
      machine,
    },
    forwardOrigin,
  );
  return {
    capabilities: desktopCapabilities(),
    connector,
    get feed() {
      feed ??= new UiChannelClient({
        relayShellEvent: (message) => electronBridge.sendShellEvent(message),
      });
      return feed;
    },
    workspace,
    machine,
    lifecycle,
    account,
    computer: createDesktopComputerClient(transport),
    // The app's own conditions reach the page as state, through the feed. What
    // the build itself lacks is known when the page is served, and never moves.
    notices: createDesktopNotices(servedBootstrap),
    errorReports: createDesktopErrorReports(transport),
    bugReports: createDesktopBugReports(transport),
    routePrefix: "",
    landingNotice: () => null,
    readBootstrap: servedBootstrap,
    startTracing: (bootstrap) => {
      if (bootstrap?.profiling?.is_enabled === true) installProfiling();
    },
    span,
  };
}
