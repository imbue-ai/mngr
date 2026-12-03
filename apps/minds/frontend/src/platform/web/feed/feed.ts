// The web's state feed. Nothing pushes state to a page the connector serves,
// so the feed produces it: it asks the connector and each workspace's share
// address, derives the frames the desktop's socket delivers, and hands them
// to the same stores.
//
// - accounts and providers: the connector's answer about the signed-in
//   account, at start and whenever a poll finds it changed.
// - workspaces and health: every 15 seconds while the page is visible, and
//   at once after anything that changed a workspace.
// - update facts: every 5 minutes while the page is visible, when the set of
//   workspaces this browser can ask changes, and after every update action.
//   A workspace with an update under way stays in them while it does not
//   answer: whatever reads the facts drops what it holds of a workspace they
//   no longer name, and an update takes a workspace's services down.
// - a workspace's apps and pictures: when the feed first finds it running,
//   and each time it is opened. Its row is given again when a read of them
//   ends, from what the last poll read.
// - the frame for a workspace that stopped: when the tab's own stop of it
//   ends.
// - pending permission requests, and a notification for each: on the poll of
//   the workspaces, from each workspace whose share gateway names a machine
//   origin; at once when a page asks for a request the stores do not hold;
//   whenever a page's own read of a machine's requests, or its verdict on
//   one, changes what is pending; and when the workspace in view changes,
//   which is the one whose requests are read ahead.
//
// What the card says of a workspace's backups, the storage a workspace
// awaits, and the mirror of its backup credentials into its record all come
// from the read of its backup state, which whatever reads its update state
// makes with it.

import type { RecoveryKind } from "../../../models/health";
import type { FeedHandlers, StateFeed } from "../../adapter";
import type {
  UiNotificationEntry,
  UiWorkspaceEntry,
} from "../../feed/messages";
import type { ClientResult } from "../../result";
import type { ResolvedAccountSettings } from "../account/settingsDocument";
import type { SessionAccount, WebSession } from "../account/session";
import type { WebSettingsDocument } from "../account/settingsDocument";
import type { WebWorkspaceRecords } from "../account/workspaceRecords";
import { readWebChannel } from "../channel";
import type { WebCreation } from "../lifecycle/creation";
import type { MachineRoutes } from "../lifecycle/machines";
import type { WorkspacePictures } from "../workspace/pictures";
import { MACHINE_SERVICE_NAME } from "../workspace/reach";
import type { WorkspaceReach, WorkspaceReachProbe } from "../workspace/reach";
import { accountsFrame, providersFrame, updateFactsFrame } from "./frames";
import type { RequestsProducer } from "./requests";
import { deriveWorkspaceRows, workspacesToProbe } from "./rows";
import type { RowHealth, WorkspaceRows } from "./rows";

/** How often the workspaces are read while the page is visible. */
export const WORKSPACES_POLL_INTERVAL_MS = 15_000;
/** How often the update facts are built again while the page is visible. */
export const UPDATE_FACTS_INTERVAL_MS = 5 * 60 * 1000;
/** How long a workspace's sign-in handoff is left alone after it was tried. */
export const HANDOFF_RETRY_INTERVAL_MS = 5 * 60 * 1000;
/** How long a poll waits for the machines to answer their pending requests,
 * and the catalogs that name them. A machine that takes longer is read as
 * unanswered by that poll, and what it goes on to answer reaches the stores
 * when it lands. */
export const REQUESTS_POLL_LIMIT_MS = 10_000;
/** How many polls in a row the connector may leave unanswered before the
 * page says it is reconnecting. */
const UNANSWERED_POLLS_BEFORE_RECONNECTING = 2;

export interface WebFeedDeps {
  readonly session: Pick<WebSession, "read" | "current">;
  /** Whether this tab holds the account's data key. */
  readonly isUnlocked: () => boolean;
  readonly records: Pick<WebWorkspaceRecords, "list">;
  readonly machines: Pick<MachineRoutes, "list">;
  readonly reach: Pick<WorkspaceReach, "probe" | "ensureOwner">;
  readonly creation: Pick<WebCreation, "learnClaimed" | "isRunning">;
  readonly pictures: Pick<
    WorkspacePictures,
    "read" | "hasRead" | "hasReadApps" | "appsOf" | "wallpaperVersionOf"
  >;
  /** The rows of what others shared with the account. */
  readonly sharedRows: () => Promise<ClientResult<readonly UiWorkspaceEntry[]>>;
  readonly settings: Pick<WebSettingsDocument, "read">;
  readonly isDestroying: (workspaceId: string) => boolean;
  readonly isUpdating: (workspaceId: string) => boolean;
  /** Which of a start and a restart this tab is running on a workspace's
   * machine now, or null. */
  readonly bringingUp: (workspaceId: string) => RecoveryKind | null;
  /** Whether an update of a workspace is under way, in any part of it. */
  readonly isUpdateInFlight: (workspaceId: string) => boolean;
  /** The pending permission requests of the workspaces' machines. A feed
   * that is handed none produces no requests and no notifications. */
  readonly requests?: RequestsProducer;
  /** The release channel this browser is on. */
  readonly channel?: () => string;
  /** Calls `tick` after `milliseconds`, and answers how to call that off. */
  readonly schedule?: (tick: () => void, milliseconds: number) => () => void;
  /** Whether anyone can see the page: nothing is read while nobody can. */
  readonly isVisible?: () => boolean;
  /** Calls `listener` each time the page becomes visible or hidden. */
  readonly onVisibilityChange?: (listener: () => void) => () => void;
  readonly now?: () => number;
  /** Called after the stores were given something, so the page draws again. */
  readonly redraw?: () => void;
}

export interface WebFeed extends StateFeed {
  /** Read the workspaces again now: something changed one. */
  refresh(): void;
  /** Build the update facts again now: an update action was taken. */
  refreshUpdates(): void;
  /** Deliver the frame for a workspace that stopped. */
  noteStopped(workspaceId: string): void;
  /** Read everything once more, and resolve when a read that began after
   * this call has been given to the stores. */
  poll(): Promise<void>;
}

export function cancellableBrowserSchedule(
  tick: () => void,
  milliseconds: number,
): () => void {
  const timer = setTimeout(tick, milliseconds);
  return () => clearTimeout(timer);
}

export function pageIsVisible(): boolean {
  return (
    typeof document === "undefined" || document.visibilityState !== "hidden"
  );
}

export function onPageVisibilityChange(listener: () => void): () => void {
  if (typeof document === "undefined") return () => undefined;
  document.addEventListener("visibilitychange", listener);
  return () => document.removeEventListener("visibilitychange", listener);
}

export function createWebFeed(deps: WebFeedDeps): WebFeed {
  const schedule = deps.schedule ?? cancellableBrowserSchedule;
  const isVisible = deps.isVisible ?? pageIsVisible;
  const now = deps.now ?? Date.now;
  const redraw = deps.redraw ?? (() => undefined);

  let handlers: FeedHandlers | null = null;
  let isConnected = false;
  let unansweredPollCount = 0;
  let cancelTick: (() => void) | null = null;
  let stopWatchingVisibility: (() => void) | null = null;
  let running: Promise<void> | null = null;
  let isPollOwed = false;
  let isFirstPoll = true;
  // What the stores were last given, so that a poll that found nothing new
  // gives them nothing.
  let lastAccounts = "";
  let lastProviders = "";
  let lastWorkspaces = "";
  let lastFacts = "";
  // The rows of what others shared with the account, as last read. A row
  // that leaves the list takes the page of its open workspace with it, so a
  // read that failed keeps them.
  let lastShared: readonly UiWorkspaceEntry[] = [];
  // Whether a read of them has ever succeeded: until one has, there being
  // none says nothing of what is shared with the account.
  let hasReadShared = false;
  // The workspaces whose apps nothing is waited for of, though none were
  // read: a read of them went unanswered, or the sign-in handoff left this
  // browser without the owner's session there.
  const unansweredAppsIds = new Set<string>();
  const failedHandoffIds = new Set<string>();
  // Gives the rows again as the last poll read them, for what changes a row
  // between two polls with nothing read of the connector. Null until a poll
  // has asked the workspaces how they are.
  let giveLastRows: (() => void) | null = null;
  // How many rows of the account's own the stores were last given.
  let lastOwnRowCount = 0;
  // What each row's health was last said to be, with the recovery it named.
  const lastHealth = new Map<
    string,
    { status: RowHealth; kind: RecoveryKind | null }
  >();
  let remoteIds: ReadonlySet<string> = new Set();
  // The workspaces the update facts name.
  let factIds: readonly string[] = [];
  let factsBuiltAt = 0;
  let isFactsOwed = false;
  const handoffTriedAt = new Map<string, number>();
  // The requests and the notifications the stores were last given.
  let lastRequests = "";
  let lastNotifications: string | null = null;
  // The machines whose requests the stores were last given, and those
  // requests. A request is news only when its machine had been given before
  // without it: what a machine holds when it is first given was waiting.
  let givenMachineIds: ReadonlySet<string> = new Set();
  let givenRequestIds: ReadonlySet<string> = new Set();
  // The workspace the page shows, whose requests are the ones read ahead.
  let viewedWorkspaceId: string | null = null;
  let stopWatchingRequests: (() => void) | null = null;
  let stopWatchingTitles: (() => void) | null = null;

  function answered(isAnswered: boolean): void {
    isConnected = isAnswered;
    unansweredPollCount = isAnswered ? 0 : unansweredPollCount + 1;
  }

  function giveAccount(account: SessionAccount | null, rowCount: number): void {
    if (handlers === null) return;
    const accounts = accountsFrame(account, rowCount);
    const accountsText = JSON.stringify(accounts);
    if (accountsText !== lastAccounts) {
      lastAccounts = accountsText;
      handlers.stores.accounts.applyAccountsMessage(accounts);
    }
    const isUnlocked = deps.isUnlocked();
    const providersKey = JSON.stringify([account, isUnlocked]);
    if (providersKey !== lastProviders) {
      lastProviders = providersKey;
      handlers.stores.providers.applyProvidersMessage(
        providersFrame(account, isUnlocked, new Date(now()).toISOString()),
      );
    }
  }

  function giveHealth(
    health: ReadonlyMap<string, RowHealth>,
    recoveryKinds: ReadonlyMap<string, RecoveryKind>,
    unreadIds: ReadonlySet<string>,
  ): void {
    if (handlers === null) return;
    for (const [workspaceId, status] of health) {
      const kind = recoveryKinds.get(workspaceId) ?? null;
      const last = lastHealth.get(workspaceId);
      if (last?.status === status && last.kind === kind) continue;
      // A workspace first seen healthy has nothing to say.
      const isNews = last !== undefined || status !== "healthy";
      lastHealth.set(workspaceId, { status, kind });
      if (!isNews) continue;
      const message = {
        type: "health" as const,
        agent_id: workspaceId,
        status,
        recovery_kind: kind,
        is_snapshot: isFirstPoll,
      };
      handlers.stores.health.applyHealthMessage(message);
      handlers.onHealthChanged?.(message);
    }
    for (const workspaceId of [...lastHealth.keys()]) {
      if (health.has(workspaceId) || unreadIds.has(workspaceId)) continue;
      // A row with no verdict any more is not known to be unwell.
      if (lastHealth.get(workspaceId)?.status !== "healthy") {
        const message = {
          type: "health" as const,
          agent_id: workspaceId,
          status: "healthy" as const,
          is_snapshot: false,
        };
        handlers.stores.health.applyHealthMessage(message);
        handlers.onHealthChanged?.(message);
      }
      lastHealth.delete(workspaceId);
    }
  }

  /** Make this browser the owner at each workspace that answers without the
   * account's session, so that its row does not read as one for good. */
  function runHandoffs(handoffDueIds: readonly string[]): void {
    for (const workspaceId of handoffDueIds) {
      const triedAt = handoffTriedAt.get(workspaceId);
      if (triedAt !== undefined && now() - triedAt < HANDOFF_RETRY_INTERVAL_MS)
        continue;
      handoffTriedAt.set(workspaceId, now());
      void deps.reach.ensureOwner(workspaceId).then((reached) => {
        if (reached.isOwner) {
          refresh();
          return;
        }
        failedHandoffIds.add(workspaceId);
        giveRowsAgain();
      });
    }
  }

  /** Give the rows again from what the last poll read, and draw them. */
  function giveRowsAgain(): void {
    if (giveLastRows === null) return;
    giveLastRows();
    redraw();
  }

  /** Read the apps and pictures of each workspace this browser is the owner
   * at that has yet to answer for them, and give its row again when the
   * read ends: a row waits for its apps until then. */
  function readPictures(ownerIds: readonly string[]): void {
    for (const workspaceId of ownerIds) {
      // One that has answered is left alone, and a read under way is
      // joined, not begun again.
      if (
        deps.pictures.hasRead(workspaceId) &&
        deps.pictures.hasReadApps(workspaceId)
      )
        continue;
      void deps.pictures.read(workspaceId).then(() => {
        if (!deps.pictures.hasReadApps(workspaceId))
          unansweredAppsIds.add(workspaceId);
        giveRowsAgain();
      });
    }
  }

  /** Give the stores the pending requests as they are held now. Only the
   * requests of the workspace on screen are read ahead: reading one costs
   * its machine a signed round trip. */
  function giveRequests(): void {
    if (handlers === null || deps.requests === undefined) return;
    const frames = deps.requests.frames();
    // A first frame that holds no request, while one awaits its name, says
    // nothing the frame that request comes in will not.
    if (
      lastNotifications === null &&
      frames.requests.count === 0 &&
      frames.machineIdsAwaitingNames.length > 0
    )
      return;
    const warmIds = frames.requests.request_ids.filter(
      (id) => frames.workspaceIdByRequestId[id] === viewedWorkspaceId,
    );
    // The machines are given with the requests: one that left the set while
    // its machine went unread is not known to have a verdict.
    const requestsText = JSON.stringify([
      frames.requests,
      warmIds,
      frames.machineIds,
    ]);
    if (requestsText !== lastRequests) {
      lastRequests = requestsText;
      handlers.stores.requests.applyRequestsMessage(
        frames.requests,
        warmIds,
        frames.machineIds,
      );
    }
    const entries = frames.notifications.entries;
    const notificationsText = JSON.stringify(entries);
    if (notificationsText !== lastNotifications) {
      const restated = entries.filter(
        (entry) =>
          givenRequestIds.has(entry.id) ||
          !givenMachineIds.has(entry.workspace_agent_id),
      );
      const hasNews = restated.length < entries.length;
      // What a machine first read was holding goes ahead of the news of the
      // others, so that it is not announced with it.
      if (hasNews && restated.some((entry) => !givenRequestIds.has(entry.id)))
        giveNotifications(restated, true);
      giveNotifications(entries, !hasNews);
      lastNotifications = notificationsText;
    }
    // A machine one of whose requests awaits its name counts as given once
    // that request is, so that what it first held is restated with it.
    const awaitingNames = new Set(frames.machineIdsAwaitingNames);
    givenMachineIds = new Set(
      frames.machineIds.filter(
        (id) => givenMachineIds.has(id) || !awaitingNames.has(id),
      ),
    );
    givenRequestIds = new Set(entries.map((entry) => entry.id));
  }

  /** Give the notifications store one frame of pending requests, as news or
   * as a restatement of what was already waiting. */
  function giveNotifications(
    entries: readonly UiNotificationEntry[],
    isSnapshot: boolean,
  ): void {
    if (handlers === null) return;
    const message = {
      type: "notifications" as const,
      entries: [...entries],
      unresolved_count: entries.length,
      is_snapshot: isSnapshot,
    };
    handlers.stores.notifications.applyNotificationsMessage(message);
    handlers.onNotificationsChanged?.(message);
  }

  /** Give the stores the pending requests that are named as they will be,
   * and have the catalogs read that name the others, each of which is given
   * once its own is read. */
  function giveNamedRequests(): void {
    const requests = deps.requests;
    if (requests === undefined) return;
    void requests.readTitles();
    giveRequests();
    redraw();
  }

  /** Read the pending requests of the machines a poll found, giving the
   * machines `REQUESTS_POLL_LIMIT_MS` to answer. */
  async function produceRequests(machineIds: readonly string[]): Promise<void> {
    const requests = deps.requests;
    if (requests === undefined) return;
    if (machineIds.length === 0) {
      requests.pollEnded(new Set());
      giveNamedRequests();
      return;
    }
    const answered = new Set<string>();
    let cancelLimit: () => void = () => undefined;
    const limit = new Promise<void>((resolve) => {
      cancelLimit = schedule(resolve, REQUESTS_POLL_LIMIT_MS);
    });
    const reads = Promise.all(
      machineIds.map(async (workspaceId) => {
        if ((await requests.read([workspaceId])).has(workspaceId))
          answered.add(workspaceId);
      }),
    );
    await Promise.race([reads, limit]);
    requests.pollEnded(answered);
    // The poll does not wait on a catalog past its limit: a request named
    // later is given when its catalog's read ends.
    await Promise.race([requests.readTitles(), limit]);
    cancelLimit();
    giveRequests();
  }

  function giveFacts(settings: ResolvedAccountSettings): void {
    if (handlers === null) return;
    const fingerprint = JSON.stringify([
      settings,
      (deps.channel ?? readWebChannel)(),
    ]);
    const facts = updateFactsFrame(factIds, settings, fingerprint);
    const factsText = JSON.stringify(facts);
    factsBuiltAt = now();
    if (factsText === lastFacts) return;
    lastFacts = factsText;
    handlers.stores.updates.applyUpdateFactsMessage(facts);
  }

  async function produceFacts(): Promise<void> {
    const isDue =
      isFactsOwed ||
      factsBuiltAt === 0 ||
      now() - factsBuiltAt >= UPDATE_FACTS_INTERVAL_MS;
    if (!isDue) return;
    // Taken before the read: facts asked for while it is in flight are owed
    // a read of their own, since this one may have been answered before
    // whatever they were asked for landed.
    isFactsOwed = false;
    const settings = await deps.settings.read();
    if (settings.ok) giveFacts(settings.body);
    else isFactsOwed = true;
  }

  async function pollOnce(): Promise<void> {
    if (handlers === null) return;
    const session = await deps.session.read();
    if (session.kind === "UNREACHABLE") {
      answered(false);
      return;
    }
    if (session.kind === "SIGNED_OUT") {
      answered(true);
      lastShared = [];
      hasReadShared = false;
      giveLastRows = null;
      lastOwnRowCount = 0;
      giveAccount(null, 0);
      return;
    }
    const account = session.account;
    const [records, machines, shared] = await Promise.all([
      deps.records.list(),
      deps.machines.list(),
      deps.sharedRows(),
    ]);
    if (!records.ok || !machines.ok) {
      const unanswered =
        (!records.ok &&
          records.failure.kind === "REQUEST_FAILED" &&
          records.failure.outcome.status === 0) ||
        (!machines.ok && machines.status === 0);
      // The poll is counted once: a count reset by the account's answer
      // would never reach the number that says the page is reconnecting.
      answered(!unanswered);
      giveAccount(account, lastOwnRowCount);
      return;
    }
    answered(true);
    if (shared.ok) {
      lastShared = shared.body;
      hasReadShared = true;
    }
    deps.creation.learnClaimed(machines.body);
    const toProbe = workspacesToProbe({
      records: records.value,
      machines: machines.body,
      isCreating: deps.creation.isRunning,
    });
    const rowsWith = (probes: ReadonlyMap<string, WorkspaceReachProbe>) =>
      deriveWorkspaceRows({
        account: { userId: account.user_id, email: account.email },
        records: records.value,
        machines: machines.body,
        probes,
        shared: lastShared,
        isSharedListingRead: hasReadShared,
        isCreating: deps.creation.isRunning,
        isDestroying: deps.isDestroying,
        wasRemote: (id) => remoteIds.has(id),
        isUpdating: deps.isUpdating,
        bringingUp: deps.bringingUp,
        appsOf: deps.pictures.appsOf,
        hasReadApps: deps.pictures.hasReadApps,
        hasUnansweredAppsRead: (id) => unansweredAppsIds.has(id),
        hasFailedHandoff: (id) => failedHandoffIds.has(id),
        wallpaperVersionOf: deps.pictures.wallpaperVersionOf,
      });
    const giveRows = (message: WorkspaceRows["message"]): void => {
      if (handlers === null) return;
      lastOwnRowCount = message.workspaces.length - lastShared.length;
      giveAccount(account, lastOwnRowCount);
      const workspacesText = JSON.stringify(message);
      if (workspacesText === lastWorkspaces) return;
      lastWorkspaces = workspacesText;
      handlers.stores.workspaces.applyWorkspacesMessage(message);
    };
    // The first poll draws the rows before any workspace is asked how it
    // is: a workspace that does not answer holds its probe for the probe's
    // whole limit, and a page with no rows reads as an account with none.
    if (isFirstPoll) {
      giveRows(rowsWith(new Map()).message);
      redraw();
    }
    const probed = await Promise.all(
      toProbe.map(async (id): Promise<[string, WorkspaceReachProbe]> => [
        id,
        await deps.reach.probe(id),
      ]),
    );
    const probes = new Map(probed);
    const rows = rowsWith(probes);
    if (handlers === null) return;
    remoteIds = new Set(Object.keys(rows.message.remote_workspace_states));
    giveRows(rows.message);
    giveLastRows = () => giveRows(rowsWith(probes).message);
    const unreadIds = new Set(rows.unreadIds);
    giveHealth(rows.health, rows.recoveryKinds, unreadIds);
    isFirstPoll = false;
    runHandoffs(rows.handoffDueIds);
    readPictures(rows.ownerIds);
    const ownerIds = new Set(rows.ownerIds);
    const namedIds = new Set(factIds);
    const nextFactIds = rows.actableIds.filter(
      (id) =>
        ownerIds.has(id) ||
        (namedIds.has(id) && (unreadIds.has(id) || deps.isUpdateInFlight(id))),
    );
    if (JSON.stringify(nextFactIds) !== JSON.stringify(factIds)) {
      factIds = nextFactIds;
      isFactsOwed = true;
    }
    await produceFacts();
    // Drawn before the machines are read: one that does not answer holds
    // the poll for its whole limit.
    redraw();
    await produceRequests(
      rows.ownerIds.filter(
        (id) => probes.get(id)?.serviceLabels[MACHINE_SERVICE_NAME] !== undefined,
      ),
    );
  }

  function poll(): Promise<void> {
    if (running !== null) {
      // Whatever asked may have changed something the running poll has
      // already read, so one more follows it, and the caller waits on that.
      isPollOwed = true;
      return running.then(() => running ?? undefined);
    }
    running = pollOnce()
      .catch((thrown: unknown) => {
        console.error("The web's state feed stopped on an error", thrown);
      })
      .finally(() => {
        running = null;
        redraw();
        if (isPollOwed) {
          isPollOwed = false;
          void poll();
        }
      });
    return running;
  }

  function refresh(): void {
    if (handlers !== null) void poll();
  }

  function keepTicking(): void {
    cancelTick?.();
    cancelTick = null;
    if (handlers === null || !isVisible()) return;
    cancelTick = schedule(() => {
      cancelTick = null;
      void poll().then(keepTicking);
    }, WORKSPACES_POLL_INTERVAL_MS);
  }

  return {
    start(given) {
      handlers = given;
      // The account the page was opened for is known before anything is
      // read, so the first draw is that account's and not a signed-out one's.
      const opened = deps.session.current();
      if (opened !== null) giveAccount(opened, 0);
      // A page's own read of a machine's requests, or its verdict on one,
      // changes what is pending between two polls.
      stopWatchingRequests =
        deps.requests?.onChange(giveNamedRequests) ?? null;
      stopWatchingTitles =
        deps.requests?.onTitled(() => {
          giveRequests();
          redraw();
        }) ?? null;
      stopWatchingVisibility = (
        deps.onVisibilityChange ?? onPageVisibilityChange
      )(() => {
        // A page that comes back into view is brought current at once.
        if (isVisible()) void poll();
        keepTicking();
      });
      void poll().then(keepTicking);
    },
    stop() {
      handlers = null;
      cancelTick?.();
      cancelTick = null;
      stopWatchingVisibility?.();
      stopWatchingVisibility = null;
      stopWatchingRequests?.();
      stopWatchingRequests = null;
      stopWatchingTitles?.();
      stopWatchingTitles = null;
    },
    // The producers read for the one account the browser session is for.
    // Which workspace the page shows decides only whose pending requests
    // are read ahead.
    setClientState(_route, workspaceAgentId) {
      if (workspaceAgentId === viewedWorkspaceId) return;
      viewedWorkspaceId = workspaceAgentId;
      giveNamedRequests();
    },
    resendClientState: () => undefined,
    async readPendingRequestsNow(workspaceId) {
      const requests = deps.requests;
      if (handlers === null || requests === undefined) return;
      // A page waits on this before it opens a request, so a machine is
      // given no longer than a poll gives it. What it goes on to answer
      // reaches the stores as a poll's late answer does.
      let cancelLimit: () => void = () => undefined;
      const limit = new Promise<void>((resolve) => {
        cancelLimit = schedule(resolve, REQUESTS_POLL_LIMIT_MS);
      });
      const read = requests
        .readAnew(workspaceId)
        .then(() => requests.readTitles([workspaceId]));
      await Promise.race([read, limit]);
      cancelLimit();
      giveNamedRequests();
    },
    clientId: "web",
    get isConnected() {
      return isConnected;
    },
    get isVisiblyReconnecting() {
      return unansweredPollCount >= UNANSWERED_POLLS_BEFORE_RECONNECTING;
    },
    refresh,
    refreshUpdates() {
      isFactsOwed = true;
      refresh();
    },
    noteStopped(workspaceId) {
      handlers?.onWorkspaceStopped?.({
        type: "workspace_stopped",
        agent_id: workspaceId,
      });
    },
    poll,
  };
}
