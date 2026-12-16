// The platform adapter: everything that differs between the platforms the
// front end runs on. Each call the front end makes goes on the client of
// whatever owns the state it touches, and the adapter decides how that
// client's requests travel.

import type { AppStores } from "../models/boot";
import type { AccountClient } from "./account/client";
import type { PlatformBugReports } from "./bugReports/platform";
import type { Capabilities } from "./capabilities";
import type { ComputerClient } from "./computer/client";
import type { ConnectorClient } from "./connector/client";
import type { PlatformErrorReports } from "./errorReports/platform";
import type {
  UiBootstrap,
  UiBringAppToFrontMessage,
  UiHealthMessage,
  UiNotificationsMessage,
  UiOpenHelpMessage,
  UiWorkspaceRefreshMessage,
  UiWorkspaceStoppedMessage,
} from "./feed/messages";
import type { LifecycleClient } from "./lifecycle/client";
import type { MachineClient } from "./machine/client";
import type { PlatformNotices } from "./notices";
import type { ClientResult } from "./result";
import type { WorkspaceClient } from "./workspace/client";

/** What a feed keeps current, and what it calls for the messages that are
 * events for the shell to act on and not state for a store to hold. */
export interface FeedHandlers {
  stores: AppStores;
  /** The schema version of the state the stores were seeded with, which a
   * feed compares its source's against. Null when they were seeded with none,
   * so there is nothing to compare. */
  expectedSchemaVersion: number | null;
  onWorkspaceStopped?: (message: UiWorkspaceStoppedMessage) => void;
  onOpenHelp?: (message: UiOpenHelpMessage) => void;
  onWorkspaceRefresh?: (message: UiWorkspaceRefreshMessage) => void;
  /** A provider sign-in finished in the browser; raise the window showing its workspace. */
  onBringAppToFront?: (message: UiBringAppToFrontMessage) => void;
  /** Called after each health message lands. The message's own ``is_snapshot``
   * tells a restatement of current state apart from a live edge. */
  onHealthChanged?: (message: UiHealthMessage) => void;
  /** Called after each notifications message lands (the store already holds
   * it), with the same ``is_snapshot`` convention as health. */
  onNotificationsChanged?: (message: UiNotificationsMessage) => void;
  /** The feed is about to restate everything: the per-workspace health and
   * update state have just been cleared. */
  onSnapshotStart?: () => void;
}

/** The part of the adapter that keeps the stores current. */
export interface StateFeed {
  start(handlers: FeedHandlers): void;
  stop(): void;
  /** What this window shows, which the feed's source may need to scope what it sends. */
  setClientState(
    route: string,
    workspaceAgentId: string | null,
    accountId: string,
  ): void;
  /** Report the window's state again after something the source reads beside
   * it has changed: the window's focus, or the screen's lock. */
  resendClientState(): void;
  /** Read the pending permission requests of one workspace now, and resolve
   * once the stores hold what was read, or once the time a read is given
   * has passed. A page calls it when it is asked for a request the stores do
   * not hold. Left out by a feed whose source delivers each request as it is
   * filed. */
  readPendingRequestsNow?(workspaceId: string): Promise<void>;
  readonly clientId: string;
  readonly isConnected: boolean;
  readonly isVisiblyReconnecting: boolean;
}

/** What a span records beside its name and its time: identifiers, counts,
 * booleans and paths without query strings, never a secret or a body. */
export type SpanArgs = Record<string, string | number | boolean | null>;

export interface PlatformAdapter {
  readonly capabilities: Capabilities;
  readonly feed: StateFeed;
  /** Null for the device's own account, which has no session with the connector. */
  connector(accountId: string): ConnectorClient | null;
  readonly workspace: WorkspaceClient;
  readonly machine: MachineClient;
  readonly lifecycle: LifecycleClient;
  readonly account: AccountClient;
  /** Null on a platform with no computer of the user's behind it. */
  readonly computer: ComputerClient | null;
  /** What the platform itself has to tell whoever is at the page. */
  readonly notices: PlatformNotices;
  /** What the page's error reporting asks of the platform: whose choice
   * governs a report, and where a report goes. */
  readonly errorReports: PlatformErrorReports;
  /** What a bug report a person files by hand is filed with. */
  readonly bugReports: PlatformBugReports;
  /** The path every route of the app is under on the page's origin: "" where
   * the app is served at the root. */
  readonly routePrefix: string;
  /** The sentence the page shows in place of the app, at an address that
   * asks for none of it: one a redirect ends at, in a tab nobody uses the app
   * in. Null at every other address. Asked once as the page loads, before
   * any account is opened, and the platform acts on such an address as it
   * answers. */
  landingNotice(): string | null;
  /** The state the page was served with, or null when it was served with none. */
  readBootstrap(): UiBootstrap | null;
  /** Start the page's own trace when the state it was served with asks for
   * one. Called once, before anything is requested. */
  startTracing(bootstrap: UiBootstrap | null): void;
  /** Run `fn` as a named span of that trace. Just calls `fn` on a platform,
   * or a page load, that keeps no trace. */
  span<T>(name: string, fn: () => T, args?: SpanArgs): T;
}

export class MissingComputerError extends Error {
  constructor() {
    super(
      "This platform has no computer client; the feature that asked for one must not be offered here.",
    );
  }
}

/** The computer client of a platform that is known to have one. Only the
 * platform's own code and the tests may ask this way: everything else takes
 * the client behind the capability that hides its feature (`computerFor`). */
export function requireComputer(adapter: PlatformAdapter): ComputerClient {
  if (adapter.computer === null) throw new MissingComputerError();
  return adapter.computer;
}

/** The computer client for a feature that `capability` hides: null on a
 * platform that lacks the capability, where the caller leaves the feature out. */
export function computerFor(
  adapter: PlatformAdapter,
  capability: keyof Capabilities,
): ComputerClient | null {
  return adapter.capabilities[capability] ? adapter.computer : null;
}

/** Ask the computer client for something a feature behind `capability`
 * needs. On a platform that lacks the capability nothing is sent, and the
 * answer is that of a request nobody answered, which every caller already
 * reads. */
export async function askComputer<T>(
  adapter: PlatformAdapter,
  capability: keyof Capabilities,
  ask: (computer: ComputerClient) => Promise<ClientResult<T>>,
): Promise<ClientResult<T>> {
  const computer = computerFor(adapter, capability);
  if (computer === null)
    return { ok: false, status: 0, body: null, answeredBy: "nobody" };
  return ask(computer);
}
