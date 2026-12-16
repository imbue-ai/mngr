// The web's platform adapter: the page is one the connector serves, so every
// connector call goes to the page's own origin with the browser session's
// cookies, and every workspace is reached at its share address. There is no
// computer of the user's behind the page, and one account: the browser
// session's.

import { SIGNED_OUT_ROUTE } from "../account/access";
import type { PlatformAdapter } from "../adapter";
import type { Capabilities } from "../capabilities";
import { createConnectorApi } from "../connector/api";
import { createAuthSandboxes } from "../connector/authSandboxes";
import type { ConnectorClient } from "../connector/client";
import type { Machine } from "../connector/machines";
import { createConnectorSharedMethods } from "../connector/shared";
import { createSharedWithMe } from "../connector/sharedWithMe";
import type { SharedWithMe } from "../connector/sharedWithMe";
import { createConnectorClientPermissions } from "../connector/clientPermissions";
import { createShares } from "../connector/shares";
import type { LifecycleClient } from "../lifecycle/client";
import type { Schedule } from "../lifecycle/operation";
import type { PlatformNotice } from "../notices";
import { requestJson } from "../result";
import type { Fetcher } from "../result";
import { IN_FLIGHT_ACTIVITIES } from "../workspace/updateRecords";
import { startThroughLifecycle } from "../workspace/updateTracker";
import { createBackupMirror } from "./account/backupMirror";
import { createWebAccountClient } from "./account/client";
import { createDataKeyStore } from "./account/dataKey";
import { isImbueCloudProviderKind } from "./account/recordChanges";
import type {
  CheckedSealingKey,
  DataKeyStoreOptions,
  SealingKey,
} from "./account/dataKey";
import { createWebSession } from "./account/session";
import { createWebSettingsDocument } from "./account/settingsDocument";
import type { WebSettingsDocument } from "./account/settingsDocument";
import { createWebWorkspaceRecords } from "./account/workspaceRecords";
import type {
  WebWorkspaceRecords,
  WorkspaceRecord,
} from "./account/workspaceRecords";
import { createWebBugReports } from "./bugReports/reports";
import { createBugReportSender } from "./bugReports/sender";
import { builtDeployId, createDeployCheck } from "./deploy";
import {
  createChoiceRecord,
  memoryStorage,
  pageStorage,
} from "./errorReports/choiceRecord";
import { builtReporting } from "./errorReports/destination";
import type { BuiltReporting } from "./errorReports/destination";
import { createReportingQuestion } from "./errorReports/question";
import {
  NO_ERROR_REPORTS,
  createWebErrorReports,
  createWebReportingChoice,
  keepingWhatIsLearned,
  settleOwedRefusal,
} from "./errorReports/reports";
import { createWebFeed } from "./feed/feed";
import type { WebFeedDeps } from "./feed/feed";
import { createRequestsProducer } from "./feed/requests";
import { createWebLifecycleClient } from "./lifecycle/client";
import type { WebLifecycleDeps } from "./lifecycle/context";
import { DEFAULT_WORKSPACE_COLOR } from "./lifecycle/createColor";
import { createMachineRoutes } from "./lifecycle/machines";
import type { MachineRoutes } from "./lifecycle/machines";
import { createWebMachineClient } from "./machine/client";
import { createWorkspaceKeys } from "./machine/keys";
import { createPendingRequestsBook } from "./machine/requests";
import type { RequestWorkspace } from "./machine/requests";
import { createWebConnectorFetcher } from "./transport";
import { createWebWorkspaceClient } from "./workspace/client";
import { createWorkspacePictures } from "./workspace/pictures";
import type { WorkspacePicturesDeps } from "./workspace/pictures";
import {
  createWorkspaceReach,
  UNSUPPORTED_BROWSER_SENTENCE,
} from "./workspace/reach";
import type { WorkspaceReachDeps } from "./workspace/reach";
import { browserCallbackStorage } from "./signin/callbackEntries";
import type { CallbackStorage } from "./signin/callbackEntries";
import { finishSignInCallback } from "./signin/callbackPage";
import type { WebSignInDeps } from "./signin/flow";
import { createWebWorkspaceRoutes } from "./workspace/routes";

// Set by the web build's configuration: the path the connector serves the
// page under. A build made any other way defines nothing.
declare const __MINDS_ROUTE_PREFIX__: string | undefined;

// Where the page tells the connector that its account is the one a shared
// workspace opens as (apps/remote_service_connector: browser_session_handoff.py).
const SHARE_CONFIRM_PATH = "/share/confirm";

const BEHIND_SENTENCE =
  "A newer version of this page is available. Reload to keep changing your workspaces from here.";

// What every page the connector serves can do. Whether a bug report can be
// filed is the build's to say: it names where its tier reports to, or
// nowhere.
const WEB_CAPABILITIES: Omit<Capabilities, "hasBugReports"> = {
  hasComputer: false,
  hasDeviceAccount: false,
  hasMultipleAccounts: false,
  hasAccountChoicePage: true,
  hasLocalProviders: false,
  hasBackupRestore: false,
  hasBackupServiceCheck: false,
  hasMachinePermissions: true,
  hasServiceSignIn: true,
  hasAppUpdates: false,
  hasOperationLogs: false,
  hasBackupDestinationChoice: false,
  hasPublishing: false,
  keepsClientPermissionsInAccount: true,
  hasTemplateChoice: false,
  hasCreateChannelChoice: true,
  hasKeyRememberChoice: true,
  hasAccountReportingChoice: true,
  canQuitApp: false,
  canRelaunchApp: false,
  canPopOut: false,
  canConfigureShortcuts: false,
  canOpenFullDiskAccessSettings: false,
  opensExternalLinks: false,
};

/** What a test, or anything else that is not the running page, supplies in
 * place of the browser's own. */
export interface WebAdapterOptions {
  /** How the page reaches its own origin. */
  readonly fetch?: Fetcher;
  readonly fetchWorkspace?: WorkspaceReachDeps["fetchWorkspace"];
  readonly openHiddenFrame?: WorkspaceReachDeps["openHiddenFrame"];
  /** How a request reaches a sign-in sandbox, at an address of its own. */
  readonly fetchAddress?: WebSignInDeps["fetchAddress"];
  /** What every wait runs on when its caller hands no scheduler. */
  readonly schedule?: Schedule;
  readonly now?: () => number;
  readonly deployId?: string;
  readonly routePrefix?: string;
  /** The path and query of the page, which a sign-in comes back to. */
  readonly currentAddress?: () => string;
  /** Where the tab's and the device's copies of the data key are kept. */
  readonly dataKey?: DataKeyStoreOptions;
  /** Where a create's id is kept for as long as the tab lives. */
  readonly tabStorage?: WebLifecycleDeps["tabStorage"];
  readonly generateSshKey?: WebLifecycleDeps["generateSshKey"];
  /** The zone a new workspace is created in. */
  readonly timezone?: WebLifecycleDeps["timezone"];
  /** Makes a local address of a wallpaper's bytes, and gives one up. */
  readonly createObjectUrl?: WorkspacePicturesDeps["createObjectUrl"];
  readonly revokeObjectUrl?: WorkspacePicturesDeps["revokeObjectUrl"];
  readonly channel?: () => string;
  readonly writeChannel?: WebLifecycleDeps["writeChannel"];
  readonly isVisible?: () => boolean;
  readonly onVisibilityChange?: WebFeedDeps["onVisibilityChange"];
  /** Where the callback of a sign-in in the owner's own browser waits for
   * the tab that takes it, or null for a browser that keeps none. */
  readonly callbackStorage?: CallbackStorage | null;
  readonly onCallbackStored?: WebSignInDeps["onCallbackStored"];
  /** Draws the page again after something it shows has changed. */
  readonly redraw?: () => void;
  /** Loads the page again, which is how the web starts over: signed out, or
   * on the build the connector now serves. */
  readonly reloadPage?: () => void;
  /** Takes the browser to another page of the connector's. */
  readonly leaveFor?: (url: string) => void;
  /** Where this build reports its errors to: null for one that names
   * nowhere, and the build's own when left out. */
  readonly builtReporting?: BuiltReporting | null;
  /** The tab's hold on the browser's storage, where what the browser keeps
   * about reporting lives: null for a browser that keeps nothing for the
   * page, and the page's own when left out. */
  readonly reportingStorage?: ReturnType<typeof pageStorage>;
  /** The query string of the page's address. */
  readonly search?: () => string;
  /** How a bug report reaches Sentry: the page's own `fetch` when left
   * out. */
  readonly fetchSentry?: typeof fetch;
  /** The browser's user agent, which a bug report names. */
  readonly userAgent?: string;
}

function routePrefixOfBuild(): string {
  return typeof __MINDS_ROUTE_PREFIX__ === "string"
    ? __MINDS_ROUTE_PREFIX__
    : "";
}

export function createWebAdapter(
  options: WebAdapterOptions = {},
): PlatformAdapter {
  const redraw = options.redraw ?? (() => undefined);
  const reloadPage = options.reloadPage ?? (() => window.location.reload());
  const leaveFor =
    options.leaveFor ?? ((url: string) => window.location.assign(url));
  const now = options.now ?? Date.now;
  const deployId = options.deployId ?? builtDeployId();

  const connectorFetcher = createWebConnectorFetcher({
    fetch: options.fetch,
    deployId,
    // An account that was open in this page has been signed out of the
    // browser: the page starts over, at the sign-in it is then shown. A page
    // that finds no session as it loads is already there.
    onSessionGone: () => {
      if (wasSignedIn()) reloadPage();
    },
    // The gate let this page open, and would not now: the page starts over,
    // at the gate, which says what stands in the way. A page the gate has
    // not opened is already there, and so is one already starting over.
    onDesktopUpdateRequired: () => {
      if (!isAccountOpen) return;
      isAccountOpen = false;
      reloadPage();
    },
  });
  let isAccountOpen = false;
  const routePrefix = options.routePrefix ?? routePrefixOfBuild();
  const callbackStorage =
    options.callbackStorage === undefined ? browserCallbackStorage() : options.callbackStorage;
  const session = createWebSession(connectorFetcher, {
    currentAddress: options.currentAddress,
    signedOutLandingPath: `${routePrefix}${SIGNED_OUT_ROUTE}`,
    // The page was opened for one account, and everything it holds is that
    // account's: it starts over, at the gate, for the one now signed in.
    onAccountReplaced: reloadPage,
  });
  function wasSignedIn(): boolean {
    return session.current() !== null;
  }
  // A wait that can be called off, on whatever the waits run on.
  const cancellableSchedule =
    options.schedule === undefined
      ? undefined
      : (tick: () => void, milliseconds: number): (() => void) => {
          let isCalledOff = false;
          options.schedule?.(() => {
            if (!isCalledOff) tick();
          }, milliseconds);
          return () => {
            isCalledOff = true;
          };
        };
  const dataKey = createDataKeyStore(connectorFetcher, options.dataKey);
  // The signed-in account's key, and never one the tab still holds for an
  // account that was signed in before it.
  const heldKey = (): Uint8Array | null =>
    dataKey.currentFor(session.accountId());
  // Asked before a change to a record is sealed, and by a create whose claim
  // the connector refused for its key: the read drops a key that is no longer
  // the account's. An account that is then locked under the open page has
  // the page start over, at the gate, which asks for its master password.
  const sealingKey: SealingKey = async () => {
    const accountId = session.accountId();
    if (accountId === "") return { ok: true, status: 200, body: null };
    const checked = await dataKey.sealingKeyFor(accountId);
    if (checked.ok && checked.body === null) reloadPage();
    return checked;
  };
  // The connector refused a write for the key it names: the account's key
  // state is read anew, with nothing the tab holds taken as current.
  const checkKeyAtOnce = async (): Promise<void> => {
    const accountId = session.accountId();
    if (accountId === "") return;
    const loaded = await dataKey.loadForAccount(accountId);
    if (loaded.ok && loaded.body.key === null) reloadPage();
  };
  // A part did not open under the default key the tab holds, which a
  // rotation of the connector's secret replaces: the account's key state is
  // read anew, its default key included.
  const defaultKeyReadAgain = async (): Promise<Uint8Array | null> => {
    const accountId = session.accountId();
    if (accountId === "" || dataKey.keyStateFor(accountId) !== "DEFAULT")
      return null;
    const loaded = await dataKey.loadForAccount(accountId);
    if (!loaded.ok) return null;
    if (loaded.body.key === null) reloadPage();
    return loaded.body.keyState === "DEFAULT" ? loaded.body.key : null;
  };
  // What a create seals under: the key the tab holds, with nothing read. An
  // account the tab hands out no key for is locked under the open page, which
  // starts over at the gate.
  const heldSealingKey = async (): Promise<CheckedSealingKey | null> => {
    const accountId = session.accountId();
    if (accountId === "") return null;
    const held = await dataKey.heldSealingKeyFor(accountId);
    if (held === null) reloadPage();
    return held;
  };
  // What the browser keeps of the account's answer on reporting, which every
  // read and write of the settings document brings up to date.
  const reportingStorage =
    options.reportingStorage === undefined
      ? pageStorage()
      : options.reportingStorage;
  const reportingRecord = createChoiceRecord({
    ...(reportingStorage ?? { storage: memoryStorage() }),
    now,
  });
  const reportingQuestion = createReportingQuestion({
    record: reportingRecord,
    session,
  });
  const storedSettings = createWebSettingsDocument(connectorFetcher, {
    now,
    onReportingChoiceLearned: keepingWhatIsLearned(
      reportingRecord,
      session.accountId,
      reportingQuestion,
    ),
  });
  session.onChanged(() => {
    const signedIn = session.current();
    if (signedIn === null) {
      reportingRecord.forget();
      return;
    }
    // A no this browser asked for, and was closed before it heard back on,
    // is stored now.
    void settleOwedRefusal(
      { settings: storedSettings, record: reportingRecord },
      signedIn.user_id,
    );
  });
  const built =
    options.builtReporting === undefined
      ? builtReporting()
      : options.builtReporting;
  const errorReports =
    reportingStorage === null
      ? NO_ERROR_REPORTS
      : createWebErrorReports({
          built,
          deployId,
          session,
          settings: storedSettings,
          record: reportingRecord,
          question: reportingQuestion,
          storage: reportingStorage.storage,
          now,
          search:
            options.search ??
            (() =>
              typeof window === "undefined" ? "" : window.location.search),
        });
  // The machines as last listed, which a create checks its name against
  // without waiting. Null until they have been listed once.
  let machinesAsLastListed: readonly Machine[] | null = null;
  const plainMachines = createMachineRoutes(connectorFetcher);
  const machines: MachineRoutes = {
    ...plainMachines,
    async list() {
      const listed = await plainMachines.list();
      if (listed.ok) machinesAsLastListed = listed.body;
      return listed;
    },
  };
  const deployCheck = createDeployCheck(connectorFetcher, deployId);

  // The records as last listed, by workspace, which are read without
  // waiting.
  const recordByWorkspaceId = new Map<string, WorkspaceRecord>();
  // The same records as one list, which is null until they have been listed
  // once.
  let recordsAsLastListed: readonly WorkspaceRecord[] | null = null;
  const plainRecords = createWebWorkspaceRecords(
    connectorFetcher,
    () => dataKey.heldKeyFor(session.accountId()),
    sealingKey,
    {
      defaultKeyReadAgain,
      onKeyNotCurrent: checkKeyAtOnce,
    },
  );
  const records: WebWorkspaceRecords = {
    ...plainRecords,
    async list() {
      const listed = await plainRecords.list();
      if (listed.ok) {
        recordsAsLastListed = listed.value;
        for (const record of listed.value)
          recordByWorkspaceId.set(record.agent_id, record);
      }
      return listed;
    },
    async applyChange(workspaceId, change) {
      const applied = await plainRecords.applyChange(workspaceId, change);
      if (applied.ok) {
        const changed = applied.value.record;
        recordByWorkspaceId.set(workspaceId, changed);
        recordsAsLastListed =
          recordsAsLastListed?.map((record) =>
            record.agent_id === workspaceId ? changed : record,
          ) ?? null;
      }
      return applied;
    },
  };

  // A bug report is filed by the page itself, to where the build reports
  // to, whatever the account said about reports of the page's own failures.
  const bugReports = createWebBugReports({
    built,
    deployId,
    session,
    storage: reportingStorage?.storage ?? null,
    recordOf: (workspaceId) => recordByWorkspaceId.get(workspaceId) ?? null,
    send: createBugReportSender({
      userAgent:
        options.userAgent ??
        (typeof navigator === "undefined" ? "" : navigator.userAgent),
      fetch: options.fetchSentry,
      schedule: options.schedule,
    }),
  });

  async function hostIdOf(workspaceId: string): Promise<string | null> {
    if (!recordByWorkspaceId.has(workspaceId)) await records.list();
    return recordByWorkspaceId.get(workspaceId)?.host_id ?? null;
  }

  const reach = createWorkspaceReach({
    connector: connectorFetcher,
    hostIdOf,
    accountId: session.accountId,
    fetchWorkspace: options.fetchWorkspace,
    openHiddenFrame: options.openHiddenFrame,
    schedule: options.schedule,
    now,
  });

  // A workspace's machine is reached with the keys its record holds, through
  // the machine origin of its share gateway.
  const requestWorkspaceOf = (workspaceId: string): RequestWorkspace => {
    const record = recordByWorkspaceId.get(workspaceId);
    return {
      name: record?.display_name ?? "",
      accent: record?.color || DEFAULT_WORKSPACE_COLOR,
    };
  };
  const pendingRequests = createPendingRequestsBook();
  const machine = createWebMachineClient({
    machineFetcher: reach.machineFetcher,
    findMachineOrigin: reach.findMachineOrigin,
    keys: createWorkspaceKeys({
      async recordOf(workspaceId, { isFresh }) {
        if (isFresh || !recordByWorkspaceId.has(workspaceId))
          await records.list();
        return recordByWorkspaceId.get(workspaceId) ?? null;
      },
      secretsOf: records.secretsOf,
    }),
    book: pendingRequests,
    workspaceOf: requestWorkspaceOf,
    now,
    sandboxes: createAuthSandboxes(createConnectorApi(connectorFetcher)),
    signIn: {
      hostIdOf,
      fetchAddress: options.fetchAddress,
      timezone: options.timezone,
      channel: options.channel,
      schedule: cancellableSchedule,
      isVisible: options.isVisible,
      onVisibilityChange: options.onVisibilityChange,
      callbackStorage,
      onCallbackStored: options.onCallbackStored,
      redraw,
    },
  });

  // The feed is made last, and everything before it only calls it later.
  const later = {
    refresh: (): void => undefined,
    refreshUpdates: (): void => undefined,
    noteStopped: (_workspaceId: string): void => undefined,
  };

  // The update facts are built from the account's settings, so a change this
  // tab makes to them is shown at once.
  const settings: WebSettingsDocument = {
    ...storedSettings,
    async put(accountId, write) {
      const written = await storedSettings.put(accountId, write);
      if (written.ok) later.refreshUpdates();
      return written;
    },
  };

  const account = createWebAccountClient({
    connector: connectorFetcher,
    session,
    dataKey,
    records,
    settings,
    reportingChoice: createWebReportingChoice({
      session,
      settings: storedSettings,
      record: reportingRecord,
      question: reportingQuestion,
    }),
    channel: options.channel,
    now,
    onSignedOut: reloadPage,
    leaveFor,
    onAccessRead: (access) => {
      isAccountOpen = access.kind === "OPEN";
    },
    onRecordsChanged: () => later.refresh(),
    onIdentityChanged: () => later.refresh(),
  });

  // One connector client for the signed-in account, made when first asked
  // for: what others share with the account is held between its calls.
  let connectorClient: {
    accountId: string;
    email: string;
    client: ConnectorClient;
    sharedWithMe: SharedWithMe;
  } | null = null;
  function connectorOf(accountId: string): typeof connectorClient {
    const signedIn = session.current();
    if (signedIn === null || accountId !== signedIn.user_id) return null;
    if (connectorClient?.accountId === accountId) return connectorClient;
    const identity = { userId: signedIn.user_id, email: signedIn.email };
    // The browser holds the account's session with the connector, so a
    // share's frame is signed in by the share's own handoff, and the page
    // itself asks a pasted link's address.
    const sharedWithMe = createSharedWithMe(connectorFetcher, accountId, {
      now,
      onChanged: () => later.refresh(),
      // A share gateway that reads the account the frame's address names
      // (expectedUser.ts) asks the frame's visitor nothing; an older one
      // asks unless the connector was told here. An open the connector was
      // not told of still loads.
      // CLEANUP: drop this, the connector's POST /share/confirm and
      // confirm_share_for_web_client_frame once every shared workspace runs
      // a share gateway that reads `imbue_expected_user_id` (the first
      // template release that carries default-workspace-template#1331).
      confirmAccountFor: async (link) => {
        const confirmed = await requestJson(
          connectorFetcher,
          SHARE_CONFIRM_PATH,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ link }),
          },
        );
        if (!confirmed.ok)
          console.warn(
            `Imbue Studio was not told which account a shared workspace opens as (HTTP ${confirmed.status})`,
          );
      },
    });
    // A browser runs no workspace, so every removal is the connector's.
    const shares = createShares(connectorFetcher, { now });
    const clientPermissions = createConnectorClientPermissions(connectorFetcher, now);
    connectorClient = {
      accountId,
      email: signedIn.email,
      sharedWithMe,
      client: {
        ...createConnectorSharedMethods(connectorFetcher),
        clientPermissions,
        sharedWithMe,
        shares: {
          list: () => shares.list(identity),
          remove: shares.remove,
        },
      },
    };
    return connectorClient;
  }
  const connector = (accountId: string): ConnectorClient | null =>
    connectorOf(accountId)?.client ?? null;

  const destroyingIds = new Set<string>();

  // One for the tab: it keeps what each workspace says it serves. Each
  // answer a workspace gives of its backup state is what its record's
  // backup credentials are mirrored against.
  const routes = createWebWorkspaceRoutes(
    reach,
    {
      onNewerWorkspace: deployCheck.noteBehind,
      onBackupsRead: (workspaceId, state) =>
        void mirror.workspaceAnswered(workspaceId, state),
    },
    now,
  );
  const mirror = createBackupMirror({
    routes,
    records,
    recordOf: (workspaceId) => recordByWorkspaceId.get(workspaceId) ?? null,
    heldKeyState: () => dataKey.keyStateFor(session.accountId()),
  });
  const pictures = createWorkspacePictures({
    routes,
    shellFetcher: reach.shellFetcher,
    createObjectUrl: options.createObjectUrl,
    revokeObjectUrl: options.revokeObjectUrl,
    onChanged: () => later.refresh(),
  });

  const lifecycleClient = createWebLifecycleClient({
    machines,
    records,
    reach,
    routes,
    settings,
    session,
    dataKey: heldKey,
    sealingKey,
    heldSealingKey,
    heldLists: () =>
      recordsAsLastListed !== null && machinesAsLastListed !== null
        ? { records: recordsAsLastListed, machines: machinesAsLastListed }
        : null,
    onKeyNotCurrent: checkKeyAtOnce,
    timezone: options.timezone,
    channel: options.channel,
    writeChannel: options.writeChannel,
    generateSshKey: options.generateSshKey,
    onChanged(workspaceId, change) {
      if (change === "stopped") later.noteStopped(workspaceId);
      if (change === "destroyed") pictures.forget(workspaceId);
      later.refresh();
    },
    // A machine this tab was bringing up reads as being brought up until
    // then, so its row is read again once it no longer is.
    onOperationEnded: () => later.refresh(),
    workspaceNameOf: (workspaceId) =>
      recordByWorkspaceId.get(workspaceId)?.display_name ?? null,
    schedule: options.schedule,
    now,
    tabStorage: options.tabStorage,
  });
  const lifecycle: LifecycleClient = {
    ...lifecycleClient,
    workspaces: {
      ...lifecycleClient.workspaces,
      // The home page names a workspace that is being removed, so the tab
      // keeps which ones it is removing.
      async destroy(workspaceId, destroyOptions) {
        const started = await lifecycleClient.workspaces.destroy(
          workspaceId,
          destroyOptions,
        );
        if (started.ok) {
          destroyingIds.add(workspaceId);
          later.refresh();
          void started.body.result.then(() => {
            destroyingIds.delete(workspaceId);
            later.refresh();
          });
        }
        return started;
      },
    },
  };

  const workspace = createWebWorkspaceClient({
    reach,
    routes,
    pictures,
    routePrefix,
    account,
    records,
    session,
    connector,
    accountId: session.accountId,
    // A record the account's key state excludes from sealing is not written
    // by this tab at all, so only an Imbue Cloud record is in question: an
    // account with no master password seals its part under the default key.
    isMasterPasswordNeededForOwnStorage: async (workspaceId) => {
      if (!recordByWorkspaceId.has(workspaceId)) await records.list();
      const record = recordByWorkspaceId.get(workspaceId);
      return (
        record !== undefined &&
        isImbueCloudProviderKind(record.provider_kind) &&
        dataKey.keyStateFor(session.accountId()) !== "PROTECTED"
      );
    },
    startWorkspace: startThroughLifecycle(lifecycle.workspaces),
    machine,
    onUpdateAction: () => later.refreshUpdates(),
    isVisible: options.isVisible,
    schedule: cancellableSchedule,
    now,
  });

  const feed = createWebFeed({
    session,
    isUnlocked: () => heldKey() !== null,
    records,
    machines,
    reach,
    creation: lifecycleClient.creation,
    pictures,
    sharedRows: () => {
      const signedIn = connectorOf(session.accountId());
      return signedIn === null
        ? Promise.resolve({ ok: true, status: 200, body: [] })
        : signedIn.sharedWithMe.rows(signedIn.email);
    },
    settings,
    isDestroying: (workspaceId) => destroyingIds.has(workspaceId),
    bringingUp: lifecycleClient.bringingUp,
    isUpdating(workspaceId) {
      const activity =
        workspace.updates.rows.current().updates?.[workspaceId]?.activity;
      return activity === "APPLYING" || activity === "FINISHING";
    },
    isUpdateInFlight(workspaceId) {
      const activity =
        workspace.updates.rows.current().updates?.[workspaceId]?.activity;
      return activity !== undefined && IN_FLIGHT_ACTIVITIES.has(activity);
    },
    requests: createRequestsProducer({
      book: pendingRequests,
      read: async (workspaceId) =>
        (await machine.requests.listKept(workspaceId)).ok,
      workspaceOf: requestWorkspaceOf,
      catalogOf: async (workspaceId) => {
        const catalog = await machine.state.catalog(workspaceId);
        return catalog.ok ? catalog.body : null;
      },
    }),
    channel: options.channel,
    schedule: cancellableSchedule,
    isVisible: options.isVisible,
    onVisibilityChange: options.onVisibilityChange,
    now,
    redraw,
  });
  later.refresh = feed.refresh;
  later.refreshUpdates = feed.refreshUpdates;
  later.noteStopped = feed.noteStopped;

  // The tab's own notices. The page being behind stands until it is loaded
  // again; the browser check's is taken back once a workspace answers this
  // browser as its owner after all.
  reach.browser.onUnsupported(redraw);
  deployCheck.onBehind(redraw);
  let stopDeployCheck: (() => void) | null = null;
  const notices = (): PlatformNotice[] => [
    ...(deployCheck.isBehind()
      ? [
          {
            key: "page-behind",
            variant: "warn" as const,
            message: BEHIND_SENTENCE,
            action: { label: "Reload", run: reloadPage },
          },
        ]
      : []),
    ...(reach.browser.isUnsupported()
      ? [
          {
            key: "browser-unsupported",
            variant: "warn" as const,
            message: UNSUPPORTED_BROWSER_SENTENCE,
            action: null,
          },
        ]
      : []),
  ];

  return {
    capabilities: { ...WEB_CAPABILITIES, hasBugReports: built !== null },
    feed: {
      ...feed,
      get isConnected() {
        return feed.isConnected;
      },
      get isVisiblyReconnecting() {
        return feed.isVisiblyReconnecting;
      },
      start(handlers) {
        // A tab is checked against the connector's deploy for as long as it
        // keeps its state current.
        stopDeployCheck ??= deployCheck.start(
          options.schedule ??
            ((callback, delayMs) => void setTimeout(callback, delayMs)),
        );
        feed.start(handlers);
      },
      stop() {
        stopDeployCheck?.();
        stopDeployCheck = null;
        feed.stop();
      },
    },
    connector,
    workspace,
    machine,
    lifecycle,
    account,
    computer: null,
    notices: { current: notices },
    errorReports,
    bugReports,
    routePrefix,
    landingNotice: () =>
      finishSignInCallback({
        routePrefix,
        path: window.location.pathname,
        fragment: window.location.hash,
        storage: callbackStorage,
        now,
        removeFragment: () =>
          window.history.replaceState(null, "", window.location.pathname + window.location.search),
        closeTab: () => window.close(),
      }),
    // The connector inlines no state: the stores start empty, and the feed
    // fills them.
    readBootstrap: () => null,
    startTracing: () => undefined,
    span: (_name, fn) => fn(),
  };
}
