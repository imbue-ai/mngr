import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  PathSync,
  SharedPath,
  WorkspacePermissionsView,
} from "../machine/views";
import {
  awsCatalogService,
  catalogService,
  machineCatalog,
  machineSnapshot,
  permissionRequest,
} from "../platform/machine/fixtures.testing";
import {
  CANCEL_SIGN_IN,
  WITHDRAW_ROUTE_AGREEMENT,
  gatewayNotRunningNotice,
  machineFailure,
} from "../machine/wording";
import type { Capabilities } from "../platform/capabilities";
import type { SnapshotOwnPermission } from "../platform/machine/operations";
import {
  doorwayStatusResponse,
  forwardedResponse,
  isMachineStatusRequest,
  jsonResponse,
  noDoorwayResponse,
  platformOverFetch,
  platformOverJson,
  settle,
  withCapabilities,
} from "../testing";
import type { ErrorDialogRequest } from "./errorDialog";
import type { RequestResult, ResponseBody } from "./errors";
import { bodyFromText } from "./errors";
import {
  forgetWarmedPermissionsOverview,
  readWarmedPermissionsOverview,
  warmPermissionsOverview,
} from "./permissionsPrefetch";
import {
  forgetWarmedRequestDetails,
  readWarmedRequestDetail,
  warmRequestDetail,
} from "./requestDetailPrefetch";
import {
  BROWSER_SIGN_IN,
  answerPaneRead,
  awsAvailable,
  awsConnection,
  browserAvailable,
  credentialsSignIn,
  desktopEgress,
  githubAvailable,
  githubConnection,
  paneRoutes,
  pathSync,
  permissionsView,
  presentShownView,
  sharedPath,
  slackConnection,
  slackConnectionUnderWildcard,
  snapshotShowing,
  thisComputerAnswer,
  tokenSignIn,
} from "./workspacePermissions.testing";
import type { PaneReads } from "./workspacePermissions.testing";
import {
  ADD_CONNECTION_SECTION,
  FILE_SHARING_ACCESSES,
  FOLDER_SYNC_CONFLICTS,
  WAITING_SECTION,
  LOCAL_FILES_SECTION,
  PermissionsModel,
  connectActionFor,
  connectCredentialsRowKey,
  connectServiceRowKey,
  connectionSectionId,
  connectorToggleRowKey,
  desktopEgressRowKey,
  disconnectRowKey,
  fileSharingAccessLabel,
  folderSyncConflictLabel,
  hasCredentialAlternative,
  isCredentialFormComplete,
  folderSyncMirrorWarning,
  isPathSyncLive,
  isPathSyncOn,
  pathAccessRowKey,
  pathRemoveRowKey,
  folderSyncToggleRowKey,
  resolvePermissionsSection,
  revokeAllRowKey,
  selfToggleRowKey,
} from "./workspacePermissions";

const AGENT_ID = "agent-" + "a".repeat(8);
const ROUTES = paneRoutes(AGENT_ID);
/** What an open of the pane reads, in the order the backend sees it: the
 * machine's own state goes out behind the question of what answers for the
 * machine, its catalog once the snapshot has named the version, and this
 * computer's folder syncs once the snapshot has said which folders are shared. */
const LOAD_READS = [
  ROUTES.thisComputer,
  ROUTES.deviceGrants,
  ROUTES.requests,
  ROUTES.snapshot,
  ROUTES.catalog,
  ROUTES.folderSyncs,
];
/** What a re-read of a pane already on screen reads, in the same order. */
const REFRESH_READS = [
  ROUTES.deviceGrants,
  ROUTES.requests,
  ROUTES.snapshot,
  ROUTES.folderSyncs,
];

interface RecordedRequest {
  url: string;
  method: string;
  body: unknown;
}

type StubResponse = RequestResult;

/** What the machine answers: a read of its snapshot, and every write. The
 * pane's other reads are answered from `ModelOptions.reads`. */
type Responder = (
  url: string,
  init?: RequestInit,
) => StubResponse | Promise<StubResponse>;

interface ModelOptions {
  /** What the pane's other reads answer. Read on every request, so a test
   * changes a member to change what the next read says. */
  reads?: PaneReads;
  /** Whether the view is computed from what was read, for the behaviours the
   * model works out of its own inputs. Otherwise the view is the one the
   * snapshot was made to show (`snapshotShowing`). */
  isViewComputed?: boolean;
  /** Answers the pane's request to go ahead, in place of `window.confirm`. */
  confirm?: (message: string) => boolean;
}

function makeModel(
  responder: Responder,
  { reads = {}, isViewComputed = false, confirm }: ModelOptions = {},
): {
  model: PermissionsModel;
  requests: RecordedRequest[];
  redrawCount: () => number;
  shownDialogs: ErrorDialogRequest[];
} {
  const requests: RecordedRequest[] = [];
  const shownDialogs: ErrorDialogRequest[] = [];
  let redraws = 0;
  const model = new PermissionsModel(AGENT_ID, {
    platform: platformOverJson((url: string, init?: RequestInit) => {
      requests.push({
        url,
        method: init?.method ?? "GET",
        body:
          typeof init?.body === "string"
            ? (JSON.parse(init.body) as unknown)
            : null,
      });
      return Promise.resolve(
        answerPaneRead(url, AGENT_ID, reads) ?? responder(url, init),
      );
    }),
    redraw: () => {
      redraws += 1;
    },
    errorDialogs: { show: (request) => void shownDialogs.push(request) },
    ...(isViewComputed ? {} : { present: presentShownView }),
    ...(confirm === undefined ? {} : { confirm }),
  });
  return { model, requests, redrawCount: () => redraws, shownDialogs };
}

function okWith(body: unknown): StubResponse {
  return { ok: true, status: 200, body };
}

function refused(status: number, body: ResponseBody): StubResponse {
  return { ok: false, status, body };
}

/** The answer to a read of the snapshot of a machine the pane is to show `view` for. */
function snapshotOf(view: WorkspacePermissionsView): StubResponse {
  return okWith(snapshotShowing(view));
}

/** The answer of a write that left the machine showing `view`. A write of a
 * computer's own grants says beside it that the machine's policy holds them. */
function leaving(view: WorkspacePermissionsView): StubResponse {
  return okWith({ snapshot: snapshotShowing(view), own_permissions: null });
}

/** The answer of a write that says nothing of how things stand, so everything is read again. */
const SAYING_NOTHING: StubResponse = okWith({
  snapshot: null,
  own_permissions: null,
});

/** The answer of a browser sign-in that left the machine showing `view`. */
function signedIn(view: WorkspacePermissionsView, account = ""): StubResponse {
  return okWith({ snapshot: snapshotShowing(view), account });
}

/** A machine that shows `view` whatever is asked of it: on a read of its
 * snapshot, and after every write. */
function machineShowing(
  view: WorkspacePermissionsView = permissionsView(),
): Responder {
  return (_url, init) =>
    init?.method === "POST" ? leaving(view) : snapshotOf(view);
}

/** A view told apart from every other by `mark`, for a test that asks which answer is on screen. */
function viewMarked(mark: string): WorkspacePermissionsView {
  return permissionsView({
    available_connections: [browserAvailable(mark, mark)],
  });
}

function markOf(model: PermissionsModel): string | undefined {
  return model.data?.available_connections[0]?.service_name;
}

function urlsOf(requests: readonly RecordedRequest[]): string[] {
  return requests.map((request) => request.url);
}

function postsOf(requests: readonly RecordedRequest[]): RecordedRequest[] {
  return requests.filter((request) => request.method === "POST");
}

/** Point at the key that opens the pane: start the warm of a machine that shows `view`. */
function warmShowing(view: WorkspacePermissionsView): void {
  warmPermissionsOverview(
    AGENT_ID,
    platformOverJson(
      async (url) => answerPaneRead(url, AGENT_ID) ?? snapshotOf(view),
    ),
  );
}

const NOTES_PATH = "/home/me/notes";

/** A machine whose policy shares ~/notes of this computer, read-only. */
const SHARING_NOTES = machineSnapshot({
  own_permissions: [
    {
      name: `minds-file-server-read-host-here:${NOTES_PATH}`,
      is_granted: true,
      is_defined: true,
    },
  ],
});

/** The computer whose ~/notes the machine's policy shares. */
const THIS_COMPUTER = thisComputerAnswer({
  device_id: "host-here",
  home_dir: "/home/me",
});

/** What this computer answers of its folder syncs while ~/notes stands at `sync`. */
function notesSyncs(
  sync: PathSync | null,
  overlapWarning = "",
): NonNullable<PaneReads["folderSyncs"]> {
  return {
    rows: [{ path: NOTES_PATH, sync, overlap_warning: overlapWarning }],
  };
}

/** The folder-syncs read of a pane that shares ~/notes: it names the path. */
const NOTES_SYNCS_READ = `${ROUTES.folderSyncs}?shared_path=${encodeURIComponent(NOTES_PATH)}`;

/** A folder-syncs write of a pane that shares ~/notes: it names the path, as the read does. */
function notesSyncsWrite(change: "toggle" | "retry"): string {
  return `${ROUTES.folderSyncs}/${change}?shared_path=${encodeURIComponent(NOTES_PATH)}`;
}

afterEach(() => {
  forgetWarmedPermissionsOverview();
  forgetWarmedRequestDetails();
});

describe("resolvePermissionsSection", () => {
  it("keeps Waiting on you selected while something is waiting", () => {
    const view = permissionsView({
      connections: [slackConnection()],
      waiting_requests: [
        {
          id: "evt-1",
          title: "Read messages",
          reason: "",
          service_name: "slack",
        },
      ],
    });

    expect(resolvePermissionsSection(view, WAITING_SECTION)).toBe(
      WAITING_SECTION,
    );
  });

  it("leads with it when nothing else was asked for", () => {
    // A pending request is the one thing in the pane waiting on an answer.
    const view = permissionsView({
      connections: [slackConnection()],
      waiting_requests: [
        {
          id: "evt-1",
          title: "Read messages",
          reason: "",
          service_name: "slack",
        },
      ],
    });

    expect(resolvePermissionsSection(view, null)).toBe(WAITING_SECTION);
  });

  it("gives it up once the last request has been answered", () => {
    // Answering the last one has to leave, not sit on an empty list -- which
    // is what a section that stayed valid with nothing in it would do.
    const view = permissionsView({
      connections: [slackConnection()],
      waiting_requests: [],
    });

    expect(resolvePermissionsSection(view, WAITING_SECTION)).not.toBe(
      WAITING_SECTION,
    );
  });
});

describe("PermissionsModel loading", () => {
  it("reads the machine, this computer and the pending requests, and holds the view", async () => {
    const view = permissionsView();
    const { model, requests, redrawCount } = makeModel(machineShowing(view));

    await model.load();

    expect(requests).toEqual(
      LOAD_READS.map((url) => ({ url, method: "GET", body: null })),
    );
    expect(model.status).toBe("ready");
    expect(model.data).toEqual(view);
    expect(model.loadError).toBeNull();
    expect(redrawCount()).toBeGreaterThan(0);
  });

  it("joins what this computer says of itself with what the machine holds", async () => {
    const { model } = makeModel(() => okWith(SHARING_NOTES), {
      isViewComputed: true,
      reads: {
        thisComputer: {
          ...THIS_COMPUTER,
          is_folder_sync_supported: false,
          is_command_execution_enabled: true,
        },
        folderSyncs: notesSyncs(null),
      },
    });

    await model.load();

    // The grant names this computer's device id, and its path is drawn from this computer's home.
    expect(model.data?.can_share_files).toBe(true);
    expect(model.data?.shared_paths).toMatchObject([
      { path: NOTES_PATH, path_label: "~/notes", access: "READ" },
    ]);
    expect(model.data?.is_sync_supported).toBe(false);
    expect(model.data?.is_remote_execution_enabled).toBe(true);
  });

  it("opens on a warmed machine without reading it again", async () => {
    // Pointing at the key starts this read; the open spends it rather than
    // starting a second one and watching "Loading permissions..." again.
    const view = viewMarked("warmed");
    const { model, requests } = makeModel(machineShowing(viewMarked("read")));
    warmShowing(view);

    await model.load();

    expect(model.status).toBe("ready");
    expect(model.data).toEqual(view);
    // No read of the machine of its own: the warm answered. What the warm
    // does not cover is this computer's and the pending requests.
    expect(urlsOf(requests)).toEqual([
      ROUTES.thisComputer,
      ROUTES.deviceGrants,
      ROUTES.requests,
      ROUTES.folderSyncs,
    ]);
  });

  it("spends a warm once, so the next read is its own", async () => {
    // What the pane shows changes as grants are made and requests arrive, so a
    // warm answers the open it was started for and nothing after it.
    const { model, requests } = makeModel(machineShowing(viewMarked("read")));
    warmShowing(viewMarked("warmed"));
    await model.load();
    const afterFirstOpen = requests.length;

    await model.load();

    expect(urlsOf(requests.slice(afterFirstOpen))).toEqual(LOAD_READS);
    expect(markOf(model)).toBe("read");
  });

  it("draws a workspace whose machine the backend has not located as unavailable, with what the backend said behind See details", async () => {
    const { model } = makeModel(() =>
      refused(404, {
        error: "This app has not located the machine this workspace runs on.",
        code: "WORKSPACE_NOT_LOCATED",
      }),
    );

    await model.load();

    expect(model.status).toBe("ready");
    expect(model.loadError).toBeNull();
    expect(model.data?.unavailable_notice).toEqual({
      message: "Permissions can't be loaded right now. Try again in a moment.",
      detail:
        'HTTP 404\nThis app has not located the machine this workspace runs on.\n{"code":"WORKSPACE_NOT_LOCATED"}',
      remedy: null,
    });
  });

  it("says Imbue Studio did not respond, not why the server refused, when the read got no answer", async () => {
    const { model } = makeModel(() => ({ ok: false, status: 0, body: null }));

    await model.load();

    // Nobody answered, so there is no machine to call unavailable: the pane itself failed to load.
    expect(model.status).toBe("load_failed");
    expect(model.data).toBeNull();
    expect(model.loadError).toEqual({
      message: "Imbue Studio didn't respond. Try again in a moment.",
      details: "No response.",
    });
  });

  it("reads once however often the tab is reopened", async () => {
    const { model, requests } = makeModel(machineShowing());

    model.ensureLoaded();
    await vi.waitFor(() => expect(model.status).toBe("ready"));
    model.ensureLoaded();
    model.ensureLoaded();
    await settle();

    expect(urlsOf(requests)).toEqual(LOAD_READS);
  });

  it("marks a machine that refused the read unavailable rather than degrading it to an empty tree", async () => {
    const { model } = makeModel(() =>
      refused(409, {
        code: "POLICY_FORMAT_NEWER",
        error: "The policy was written by a newer latchkey.",
        detail: null,
      }),
    );

    await model.load();

    // Nothing is listed, and the flag is what keeps that from reading as "nothing is granted".
    expect(model.status).toBe("ready");
    expect(model.data?.permissions_unavailable).toBe(true);
    expect(model.data?.connections).toEqual([]);
    expect(model.data?.available_connections).toEqual([]);
    // Our sentence for the code, the whole response behind See details, and the button that fixes it.
    expect(model.data?.unavailable_notice).toEqual({
      message:
        "This workspace's machine was set up by a newer Imbue Studio. Update Imbue Studio to manage its permissions here.",
      detail:
        'HTTP 409\nThe policy was written by a newer latchkey.\n{"code":"POLICY_FORMAT_NEWER","detail":null}',
      remedy: "UPDATE_APP",
    });
  });
});

describe("PermissionsModel on this computer's gateway", () => {
  /** A loaded pane whose machine answers `status` for its doorway, and every
   * operation through the backend, on a client with `capabilities` in place
   * of the desktop's. */
  async function loadOver(
    status: () => Response,
    capabilities: Partial<Capabilities> = {},
  ): Promise<{ model: PermissionsModel; statusReads: () => number }> {
    const view = permissionsView();
    let statusReads = 0;
    const model = new PermissionsModel(AGENT_ID, {
      platform: withCapabilities(
        platformOverFetch(async (path) => {
          if (isMachineStatusRequest(path)) {
            statusReads += 1;
            return status();
          }
          const read = answerPaneRead(path, AGENT_ID) ?? snapshotOf(view);
          return jsonResponse(read.body, read.status);
        }),
        capabilities,
      ),
      redraw: () => undefined,
      present: presentShownView,
    });
    await model.load();
    expect(model.data).toEqual(view);
    return { model, statusReads: () => statusReads };
  }

  const desktopDoorway =
    (agentListener: { state: string; reason: string | null }) => () =>
      doorwayStatusResponse([], {
        role: "desktop",
        generation: null,
        agent_listener: agentListener,
      });

  it("says the gateway is not running, with the reason, over a pane that still draws", async () => {
    const { model, statusReads } = await loadOver(
      desktopDoorway({ state: "NOT_SERVING", reason: "LISTEN_FAILED" }),
    );

    expect(model.status).toBe("ready");
    expect(model.gatewayNotice).toEqual(
      gatewayNotRunningNotice("LISTEN_FAILED"),
    );
    // The status the operations were chosen by is the one read: the notice costs no request of its own.
    expect(statusReads()).toBe(1);
  });

  it("names the computer the workspace runs on, on a client that is not that computer", async () => {
    const { model } = await loadOver(
      desktopDoorway({ state: "NOT_SERVING", reason: "LISTEN_FAILED" }),
      {
        hasComputer: false,
      },
    );

    expect(model.gatewayNotice).toEqual(
      gatewayNotRunningNotice("LISTEN_FAILED", false),
    );
    expect(model.gatewayNotice).not.toEqual(
      gatewayNotRunningNotice("LISTEN_FAILED"),
    );
  });

  it("says nothing while the gateway serves", async () => {
    const { model } = await loadOver(
      desktopDoorway({ state: "SERVING", reason: null }),
    );

    expect(model.gatewayNotice).toBeNull();
  });

  it("says nothing of a machine of the workspace's own, which is not this computer's gateway", async () => {
    const { model } = await loadOver(() =>
      doorwayStatusResponse([], {
        agent_listener: { state: "NOT_SERVING", reason: "KEY_MISSING" },
      }),
    );

    expect(model.gatewayNotice).toBeNull();
  });

  it("says nothing where no doorway answers", async () => {
    const { model } = await loadOver(noDoorwayResponse);

    expect(model.gatewayNotice).toBeNull();
  });

  /** A doorway that answers each of `statuses` in turn, the last one again once they run out. */
  function answeringInTurn(statuses: (() => Response)[]): () => Response {
    let reads = 0;
    return () => {
      const respond = statuses[Math.min(reads, statuses.length - 1)];
      reads += 1;
      return respond();
    };
  }

  const NOT_SERVING = desktopDoorway({
    state: "NOT_SERVING",
    reason: "LISTEN_FAILED",
  });
  const SERVING = desktopDoorway({ state: "SERVING", reason: null });

  it("asks again each time the tab is opened on a pane that says so, and drops the notice once the gateway serves", async () => {
    const { model, statusReads } = await loadOver(
      answeringInTurn([NOT_SERVING, NOT_SERVING, SERVING]),
    );

    await model.recheckGateway();
    expect(model.gatewayNotice).toEqual(
      gatewayNotRunningNotice("LISTEN_FAILED"),
    );
    expect(statusReads()).toBe(2);

    await model.recheckGateway();
    expect(model.gatewayNotice).toBeNull();
    expect(statusReads()).toBe(3);

    // Nothing is said any more, so nothing is asked.
    await model.recheckGateway();
    expect(statusReads()).toBe(3);
  });

  it("says the reason the gateway is not running now, not the one it was first read with", async () => {
    const { model } = await loadOver(
      answeringInTurn([
        NOT_SERVING,
        desktopDoorway({ state: "NOT_SERVING", reason: "KEY_MISSING" }),
      ]),
    );

    await model.recheckGateway();

    expect(model.gatewayNotice).toEqual(gatewayNotRunningNotice("KEY_MISSING"));
  });

  it("asks nothing when the tab is opened on a pane that says nothing of the gateway", async () => {
    const { model, statusReads } = await loadOver(SERVING);

    await model.recheckGateway();

    expect(statusReads()).toBe(1);
  });

  it("keeps the notice when the status could not be read again", async () => {
    const unreachable = (): Response =>
      jsonResponse({ error: "unreachable", code: "UPSTREAM_UNREACHABLE" }, 502);
    const { model } = await loadOver(
      answeringInTurn([NOT_SERVING, unreachable]),
    );

    await model.recheckGateway();

    expect(model.gatewayNotice).toEqual(
      gatewayNotRunningNotice("LISTEN_FAILED"),
    );
  });

  it("drops the notice when no doorway answers for the workspace any more", async () => {
    const { model } = await loadOver(
      answeringInTurn([NOT_SERVING, noDoorwayResponse]),
    );

    await model.recheckGateway();

    expect(model.gatewayNotice).toBeNull();
  });
});

describe("PermissionsModel on what this computer allows", () => {
  const ALLOWING_COMMANDS = {
    ...THIS_COMPUTER,
    is_command_execution_enabled: true,
  };

  type Answered = {
    thisComputer: ReturnType<typeof thisComputerAnswer> | null;
  };

  /** A pane over a computer that answers `answered.thisComputer`, or refuses once that is null. */
  function paneOver(answered: Answered): {
    model: PermissionsModel;
    thisComputerReads: () => number;
  } {
    let reads = 0;
    const model = new PermissionsModel(AGENT_ID, {
      platform: platformOverJson(async (url) => {
        if (url === ROUTES.thisComputer) {
          reads += 1;
          if (answered.thisComputer === null)
            return refused(502, { error: "unreachable" });
          return okWith(answered.thisComputer);
        }
        if (url === ROUTES.snapshot) return okWith(SHARING_NOTES);
        return answerPaneRead(url, AGENT_ID) ?? SAYING_NOTHING;
      }),
      redraw: () => undefined,
    });
    return { model, thisComputerReads: () => reads };
  }

  it("asks this computer again each time the tab is opened, and draws what it then allows", async () => {
    // The setting is changed under Settings > This computer while the pane is kept.
    const answered = { thisComputer: THIS_COMPUTER };
    const { model, thisComputerReads } = paneOver(answered);
    await model.load();
    expect(model.data?.is_remote_execution_enabled).toBe(false);
    answered.thisComputer = ALLOWING_COMMANDS;

    await model.rereadThisComputer();

    expect(model.data?.is_remote_execution_enabled).toBe(true);
    expect(thisComputerReads()).toBe(2);
  });

  it("keeps what it read when this computer does not answer again", async () => {
    const answered: Answered = { thisComputer: ALLOWING_COMMANDS };
    const { model } = paneOver(answered);
    await model.load();
    answered.thisComputer = null;

    await model.rereadThisComputer();

    expect(model.data?.is_remote_execution_enabled).toBe(true);
    expect(model.data?.shared_paths).toMatchObject([
      { path: NOTES_PATH, path_label: "~/notes" },
    ]);
  });

  it("asks nothing for a pane that has not been read yet, whose first read asks", async () => {
    const { model, thisComputerReads } = paneOver({
      thisComputer: THIS_COMPUTER,
    });

    await model.rereadThisComputer();

    expect(thisComputerReads()).toBe(0);
  });
});

describe("PermissionsModel catalog", () => {
  const withAws = machineCatalog(
    [catalogService(), awsCatalogService()],
    "catalog-2",
  );
  const availableNames = (model: PermissionsModel): string[] =>
    (model.data?.available_connections ?? []).map(
      (service) => service.display_name,
    );

  it("reads the catalog once, and not again for a snapshot of the same version", async () => {
    const { model, requests } = makeModel(() => okWith(machineSnapshot()), {
      isViewComputed: true,
    });
    await model.load();

    await model.retryRefresh();
    await model.load();

    expect(
      urlsOf(requests).filter((url) => url === ROUTES.catalog),
    ).toHaveLength(1);
    expect(
      urlsOf(requests).filter((url) => url === ROUTES.snapshot),
    ).toHaveLength(3);
    expect(availableNames(model)).toEqual(["Slack"]);
  });

  it("reads the catalog again when a re-read snapshot names a new version", async () => {
    const reads: PaneReads = {};
    let catalogVersion = "catalog-1";
    const { model, requests } = makeModel(
      () => okWith(machineSnapshot({ catalog_version: catalogVersion })),
      {
        reads,
        isViewComputed: true,
      },
    );
    await model.load();
    const afterLoad = requests.length;

    catalogVersion = "catalog-2";
    reads.catalog = withAws;
    await model.retryRefresh();

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.deviceGrants,
      ROUTES.requests,
      ROUTES.snapshot,
      ROUTES.catalog,
      ROUTES.folderSyncs,
    ]);
    // The pane is drawn from the catalog the snapshot goes with.
    expect(availableNames(model)).toEqual(["AWS", "Slack"]);
  });

  it("reads the catalog again when the snapshot a write answered names a new version", async () => {
    const reads: PaneReads = {};
    const { model, requests } = makeModel(
      (_url, init) =>
        init?.method === "POST"
          ? okWith({
              snapshot: machineSnapshot({ catalog_version: "catalog-2" }),
              own_permissions: null,
            })
          : okWith(machineSnapshot()),
      { reads, isViewComputed: true },
    );
    await model.load();
    const afterLoad = requests.length;

    reads.catalog = withAws;
    await model.toggleSelf("minds-workspaces-list", true);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.setOwnPermission,
      ROUTES.catalog,
    ]);
    expect(availableNames(model)).toEqual(["AWS", "Slack"]);
  });
});

describe("PermissionsModel writes", () => {
  it("posts only the flipped connector permission and adopts the snapshot it answered", async () => {
    const refreshed = permissionsView({
      connections: [slackConnection({ granted_count: 2 })],
    });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.toggle
        ? leaving(refreshed)
        : snapshotOf(permissionsView()),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.toggleConnector("slack-api", "", "slack-chat-read", true);

    // The write answers the snapshot it left, so nothing is read after it.
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.toggle,
        method: "POST",
        body: {
          scope: "slack-api",
          account: "",
          permission: "slack-chat-read",
          is_enabled: true,
        },
      },
    ]);
    expect(model.data).toEqual(refreshed);
    expect(model.writeError).toBeNull();
  });

  /** The write that turns one Slack permission off. */
  function turningOff(permission: string): RecordedRequest {
    return {
      url: ROUTES.toggle,
      method: "POST",
      body: {
        scope: "slack-api",
        account: "",
        permission,
        is_enabled: false,
      },
    };
  }

  /** The write that sets the whole of what the Slack account holds. */
  function grantingOnly(permissions: readonly string[]): RecordedRequest {
    return {
      url: ROUTES.grant,
      method: "POST",
      body: { scope: "slack-api", account: "", permissions },
    };
  }

  it("grants every other permission in the wildcard's place when one it covers is turned off", async () => {
    const narrowed = permissionsView({
      connections: [slackConnection({ granted_count: 1 })],
    });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.grant
        ? leaving(narrowed)
        : snapshotOf(
            permissionsView({ connections: [slackConnectionUnderWildcard()] }),
          ),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.toggleConnector("slack-api", "", "slack-chat-read", false);

    expect(requests.slice(afterLoad)).toEqual([
      grantingOnly(["slack-chat-write"]),
    ]);
    expect(model.data).toEqual(narrowed);
    expect(model.writeError).toBeNull();
  });

  it("narrows the scope of a service listed after another service's connection of the same account", async () => {
    const { model, requests } = makeModel(
      machineShowing(
        permissionsView({
          connections: [
            awsConnection({
              scopes: [
                { scope: "aws", heading: "AWS", groups: [], implicit_note: "" },
              ],
            }),
            slackConnectionUnderWildcard(),
          ],
        }),
      ),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.toggleConnector("slack-api", "", "slack-chat-read", false);

    expect(requests.slice(afterLoad)).toEqual([
      grantingOnly(["slack-chat-write"]),
    ]);
  });

  it("turns the wildcard itself off alone, leaving what the policy holds beside it", async () => {
    const { model, requests } = makeModel(
      machineShowing(
        permissionsView({ connections: [slackConnectionUnderWildcard()] }),
      ),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.toggleConnector("slack-api", "", "any", false);

    expect(requests.slice(afterLoad)).toEqual([turningOff("any")]);
  });

  /** A machine whose Slack account holds the wildcard over the one other
   * permission the scope offers, and that answers a write that turns either
   * of them with what `answering` says for the permission turned. */
  function machineOfferingOnePermission(
    answering: (permission: string) => StubResponse,
  ): Responder {
    return (url, init) => {
      if (url !== ROUTES.toggle)
        return snapshotOf(
          permissionsView({
            connections: [slackConnectionUnderWildcard(["slack-chat-read"])],
          }),
        );
      const body = JSON.parse(String(init?.body)) as { permission: string };
      return answering(body.permission);
    };
  }

  it("gives up the wildcard and then the permission in a scope that offers no other", async () => {
    const withoutWildcard = viewMarked("without-wildcard");
    const withoutEither = viewMarked("without-either");
    const { model, requests } = makeModel(
      machineOfferingOnePermission((permission) =>
        leaving(permission === "any" ? withoutWildcard : withoutEither),
      ),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.toggleConnector("slack-api", "", "slack-chat-read", false);

    expect(requests.slice(afterLoad)).toEqual([
      turningOff("any"),
      turningOff("slack-chat-read"),
    ]);
    expect(markOf(model)).toBe("without-either");
    expect(model.writeError).toBeNull();
  });

  it("shows the machine without the wildcard when it then refuses to give up the permission", async () => {
    const { model } = makeModel(
      machineOfferingOnePermission((permission) =>
        permission === "any"
          ? leaving(viewMarked("without-wildcard"))
          : refused(502, { error: "unreachable" }),
      ),
    );
    await model.load();

    await model.toggleConnector("slack-api", "", "slack-chat-read", false);

    expect(markOf(model)).toBe("without-wildcard");
    expect(model.writeError).not.toBeNull();
  });

  it("turns a permission off alone once a re-read queued ahead of the write shows the wildcard gone", async () => {
    const withoutWildcard = permissionsView({
      connections: [slackConnection()],
    });
    let snapshotReads = 0;
    const { model, requests } = makeModel((_url, init) => {
      if (init?.method === "POST") return leaving(withoutWildcard);
      snapshotReads += 1;
      return snapshotOf(
        snapshotReads === 1
          ? permissionsView({ connections: [slackConnectionUnderWildcard()] })
          : withoutWildcard,
      );
    });
    await model.load();
    const afterLoad = requests.length;

    const reread = model.retryRefresh();
    await model.toggleConnector("slack-api", "", "slack-chat-read", false);
    await reread;

    expect(postsOf(requests.slice(afterLoad))).toEqual([
      turningOff("slack-chat-read"),
    ]);
  });

  it("follows the wildcard through being narrowed, turned on again and turned off, on a machine that keeps the grant", async () => {
    // The machine's side of the two writes: a toggle adds or takes away one
    // permission of the set it holds, and a grant sets the whole set.
    let held = ["any", "slack-chat-read"];
    const snapshot = () =>
      machineSnapshot({
        accounts: [{ service: "slack", account: "", credential_type: "browser" }],
        grants: held.length === 0 ? [] : [{ scope: "slack-api", account: "", permissions: held }],
      });
    const { model } = makeModel(
      (url, init) => {
        if (init?.method !== "POST") return okWith(snapshot());
        const body = JSON.parse(String(init.body)) as {
          permission: string;
          is_enabled: boolean;
          permissions: string[];
        };
        if (url === ROUTES.grant) held = body.permissions;
        else if (body.is_enabled) held = [...held, body.permission];
        else held = held.filter((name) => name !== body.permission);
        return okWith({ snapshot: snapshot(), own_permissions: null });
      },
      { isViewComputed: true },
    );
    const switchedOn = (): string[] =>
      (model.data?.connections[0].scopes[0].groups ?? [])
        .flatMap((group) => group.toggles)
        .filter((toggle) => toggle.is_granted)
        .map((toggle) => toggle.permission);
    await model.load();
    expect(switchedOn()).toEqual(["any", "slack-chat-read", "slack-chat-write"]);

    await model.toggleConnector("slack-api", "", "slack-chat-read", false);
    expect(held).toEqual(["slack-chat-write"]);
    expect(switchedOn()).toEqual(["slack-chat-write"]);

    await model.toggleConnector("slack-api", "", "any", true);
    expect(switchedOn()).toEqual(["any", "slack-chat-read", "slack-chat-write"]);

    await model.toggleConnector("slack-api", "", "any", false);
    expect(held).toEqual(["slack-chat-write"]);
    expect(switchedOn()).toEqual(["slack-chat-write"]);
  });

  it("drops a warm the flip has just invalidated, so the next open reads for itself", async () => {
    // The warm holds the state the flip then changed. A close and reopen inside
    // its lifetime would otherwise adopt it -- and, because a live warm is
    // never re-read, keep adopting it -- putting the toggles back as they were.
    const before = permissionsView({
      connections: [slackConnection({ granted_count: 1 })],
    });
    const flipped = permissionsView({
      connections: [slackConnection({ granted_count: 2 })],
    });
    const { model } = makeModel(machineShowing(flipped));
    warmShowing(before);

    await model.toggleConnector("slack-api", "", "slack-chat-read", true);

    const reopened = makeModel(machineShowing(flipped));
    await reopened.model.load();
    expect(urlsOf(reopened.requests)).toEqual(LOAD_READS);
    expect(reopened.model.data).toEqual(flipped);
  });

  it("drops the warm as soon as a flip starts, not only when it lands", async () => {
    // A sign-in blocks for as long as the service takes, and the panel can be
    // closed and reopened meanwhile; the warm is stale from the click.
    const { model } = makeModel(
      () => new Promise<StubResponse>(() => undefined),
    );
    warmShowing(permissionsView());

    void model.toggleConnector("slack-api", "", "slack-chat-read", true);

    expect(readWarmedPermissionsOverview(AGENT_ID)).toBeNull();
  });

  it("drops a warm started while a flip is still in flight", async () => {
    // Started after the click but answered before the write landed, so it holds
    // the pre-flip state just as surely as one taken before it.
    let respondToFlip: (response: StubResponse) => void = () => undefined;
    const { model } = makeModel((url) =>
      url === ROUTES.toggle
        ? new Promise<StubResponse>((resolve) => {
            respondToFlip = resolve;
          })
        : snapshotOf(permissionsView()),
    );
    await model.load();
    const flip = model.toggleConnector(
      "slack-api",
      "",
      "slack-chat-read",
      true,
    );
    await settle();
    warmShowing(permissionsView());

    respondToFlip(leaving(permissionsView()));
    await flip;

    expect(readWarmedPermissionsOverview(AGENT_ID)).toBeNull();
  });

  it("drops the warmed request details a write has just invalidated, at both ends of it", async () => {
    // A request's dialog, and its approval, run from the machine a warm read:
    // one from before the write would offer an account the write disconnected.
    const warmRequest = (): void =>
      warmRequestDetail(
        "evt-1",
        AGENT_ID,
        platformOverJson(async () => refused(404, null)),
      );
    let respondToFlip: (response: StubResponse) => void = () => undefined;
    const { model } = makeModel((url) =>
      url === ROUTES.toggle
        ? new Promise<StubResponse>((resolve) => {
            respondToFlip = resolve;
          })
        : snapshotOf(permissionsView()),
    );
    await model.load();
    warmRequest();

    const flip = model.toggleConnector(
      "slack-api",
      "",
      "slack-chat-read",
      true,
    );
    expect(readWarmedRequestDetail("evt-1")).toBeNull();

    // Started after the click but before the write landed.
    await settle();
    warmRequest();
    respondToFlip(leaving(permissionsView()));
    await flip;

    expect(readWarmedRequestDetail("evt-1")).toBeNull();
  });

  it("keeps the warmed request details through a re-read, which changes nothing", async () => {
    const { model } = makeModel(machineShowing());
    await model.load();
    warmRequestDetail(
      "evt-1",
      AGENT_ID,
      platformOverJson(async () => refused(404, null)),
    );

    await model.retryRefresh();

    expect(readWarmedRequestDetail("evt-1")).not.toBeNull();
  });

  it("posts a self toggle without any connector fields", async () => {
    const { model, requests } = makeModel(machineShowing());
    await model.load();
    const afterLoad = requests.length;

    await model.toggleSelf("shared-path-1", false);

    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.setOwnPermission,
        method: "POST",
        body: { permission: "shared-path-1", is_enabled: false },
      },
    ]);
  });

  it("reads the machine again after a self toggle that answered no snapshot", async () => {
    // A write that goes by the desktop's own path may not know how the machine then stands.
    let isFlipped = false;
    const { model, requests } = makeModel((url) => {
      if (url === ROUTES.setOwnPermission) {
        isFlipped = true;
        return SAYING_NOTHING;
      }
      return snapshotOf(viewMarked(isFlipped ? "re-read" : "loaded"));
    });
    await model.load();
    const afterLoad = requests.length;

    await model.toggleSelf("shared-path-1", false);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.setOwnPermission,
      ...REFRESH_READS,
    ]);
    expect(markOf(model)).toBe("re-read");
    expect(model.writeError).toBeNull();
  });

  it("posts the service and its new desktop egress route and adopts the snapshot it answered", async () => {
    const before = permissionsView({
      connections: [slackConnection({ desktop_egress: desktopEgress() })],
    });
    const refreshed = permissionsView({
      connections: [
        slackConnection({
          desktop_egress: desktopEgress(["host-here", "self"]),
        }),
      ],
    });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.route ? leaving(refreshed) : snapshotOf(before),
    );
    await model.load();
    const afterLoad = requests.length;

    const isSaved = await model.setDesktopEgressRoute("slack", [
      "host-here",
      "self",
    ]);

    expect(isSaved).toBe(true);
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.route,
        method: "POST",
        body: { service: "slack", route: ["host-here", "self"] },
      },
    ]);
    expect(model.data).toEqual(refreshed);
    expect(model.writeError).toBeNull();
  });

  it("reads the machine again after a desktop egress route that answered no snapshot", async () => {
    const before = permissionsView({
      connections: [slackConnection({ desktop_egress: desktopEgress() })],
    });
    const routed = permissionsView({
      connections: [
        slackConnection({
          desktop_egress: desktopEgress(["host-here", "self"]),
        }),
      ],
    });
    let isRouted = false;
    const { model, requests } = makeModel((url) => {
      if (url === ROUTES.route) {
        isRouted = true;
        return SAYING_NOTHING;
      }
      return snapshotOf(isRouted ? routed : before);
    });
    await model.load();
    const afterLoad = requests.length;

    const isSaved = await model.setDesktopEgressRoute("slack", [
      "host-here",
      "self",
    ]);

    expect(isSaved).toBe(true);
    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.route,
      ...REFRESH_READS,
    ]);
    expect(model.data).toEqual(routed);
  });

  it("keeps the last view and says why when the backend refuses a desktop egress route", async () => {
    const before = permissionsView({
      connections: [slackConnection({ desktop_egress: desktopEgress() })],
    });
    const { model } = makeModel((url) =>
      url === ROUTES.route
        ? refused(502, {
            error:
              "Imbue Studio couldn't apply that change to the workspace. Try again.",
            detail: "Could not reach that workspace: it is asleep",
          })
        : snapshotOf(before),
    );
    await model.load();

    const isSaved = await model.setDesktopEgressRoute("slack", ["host-here"]);

    expect(isSaved).toBe(false);
    expect(model.data).toEqual(before);
    expect(model.writeError).toEqual({
      message:
        "Imbue Studio couldn't apply that change to the workspace. Try again.",
      details: "HTTP 502\nCould not reach that workspace: it is asleep",
    });
  });

  it("words a refusal that names a code with our sentence for it, the whole response behind See details", async () => {
    const loaded = permissionsView();
    const { model } = makeModel((url) =>
      url === ROUTES.toggle
        ? refused(502, {
            code: "UPSTREAM_UNREACHABLE",
            error: "The machine did not answer.",
            detail: "connect ECONNREFUSED",
          })
        : snapshotOf(loaded),
    );
    await model.load();

    await model.toggleConnector("slack-api", "", "slack-chat-read", true);

    expect(model.data).toEqual(loaded);
    expect(model.writeError).toEqual({
      message:
        "Imbue Studio couldn't apply that change to the workspace. Try again.",
      details:
        'HTTP 502\nThe machine did not answer.\nconnect ECONNREFUSED\n{"code":"UPSTREAM_UNREACHABLE"}',
    });
    // What latchkey said, for the agent a remedy asks.
    expect(model.writeErrorReason).toBe("connect ECONNREFUSED");
  });

  it("falls back to the action's own sentence for a code it does not know", async () => {
    const { model } = makeModel((url) =>
      url === ROUTES.revoke
        ? refused(500, {
            code: "FROM_A_NEWER_DOORWAY",
            error: "Something new went wrong.",
            detail: null,
          })
        : snapshotOf(permissionsView()),
    );
    await model.load();

    await model.revokeAll("slack", "", "Slack");

    expect(model.writeError?.message).toBe(
      "Imbue Studio couldn't turn off Slack. Try again. If this persists, report a bug.",
    );
  });

  it("re-reads the pane when the workspace can no longer route through this computer", async () => {
    const before = permissionsView({
      connections: [slackConnection({ desktop_egress: desktopEgress() })],
    });
    const after = viewMarked("re-read");
    let snapshotReads = 0;
    const { model } = makeModel((url) => {
      if (url === ROUTES.route)
        return refused(409, {
          error:
            "This workspace can't send its requests through this computer any more.",
        });
      snapshotReads += 1;
      return snapshotOf(snapshotReads === 1 ? before : after);
    });
    await model.load();

    await model.setDesktopEgressRoute("slack", ["host-here"]);
    await settle();

    // The refusal stays up, and the pane is the re-read one, without the switch it was about.
    expect(model.writeError?.message).toBe(
      "This workspace can't send its requests through this computer any more.",
    );
    expect(model.data).toEqual(after);
  });

  it("re-reads the pane when the machine says the route is not one it can take", async () => {
    const before = permissionsView({
      connections: [slackConnection({ desktop_egress: desktopEgress() })],
    });
    const after = viewMarked("re-read");
    let snapshotReads = 0;
    const { model } = makeModel((url) => {
      if (url === ROUTES.route)
        return refused(422, {
          code: "INVALID_ROUTE",
          error: "The route names an unknown device.",
          detail: null,
        });
      snapshotReads += 1;
      return snapshotOf(snapshotReads === 1 ? before : after);
    });
    await model.load();

    await model.setDesktopEgressRoute("slack", ["host-here"]);
    await settle();

    expect(model.writeError?.message).toBe(
      "This workspace can't send its requests through this computer any more.",
    );
    expect(model.data).toEqual(after);
  });

  it("marks the desktop egress row busy while its write is in flight", async () => {
    let release: (response: StubResponse) => void = () => {};
    const { model } = makeModel((url) =>
      url === ROUTES.route
        ? new Promise<StubResponse>((resolve) => (release = resolve))
        : snapshotOf(permissionsView()),
    );
    await model.load();

    const flip = model.setDesktopEgressRoute("slack", ["host-here"]);
    await settle();

    expect(model.isRowBusy(desktopEgressRowKey("slack"))).toBe(true);
    expect(model.isRowBusy(desktopEgressRowKey("aws"))).toBe(false);
    release(leaving(permissionsView()));
    await flip;
    expect(model.isRowBusy(desktopEgressRowKey("slack"))).toBe(false);
  });

  it("posts the service and account on revoke all", async () => {
    const { model, requests } = makeModel((url) =>
      url === ROUTES.revoke
        ? leaving(permissionsView({ connections: [] }))
        : snapshotOf(permissionsView()),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.revokeAll("slack", "work@example.com", "Slack");

    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.revoke,
        method: "POST",
        body: { service: "slack", account: "work@example.com" },
      },
    ]);
    expect(model.data?.connections).toEqual([]);
  });

  it("posts the service and account on disconnect and lands on what is left", async () => {
    // Disconnecting clears the stored credential, and the machine drops the
    // account's grants with it, so the connection leaves the view and the
    // pane has to be told where to go.
    const { model, requests } = makeModel((url) =>
      url === ROUTES.clearCredentials
        ? leaving(permissionsView({ connections: [] }))
        : snapshotOf(permissionsView()),
    );
    await model.load();
    const afterLoad = requests.length;

    const section = await model.disconnect(
      slackConnection({ account: "work@example.com" }),
    );

    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.clearCredentials,
        method: "POST",
        body: { service: "slack", account: "work@example.com" },
      },
    ]);
    expect(section).toBe(ADD_CONNECTION_SECTION);
    expect(model.data?.connections).toEqual([]);
  });

  it("lands on the connection left standing when the service had another account", async () => {
    const other = slackConnection({
      service_name: "notion",
      display_name: "Notion",
    });
    const { model } = makeModel((url) =>
      url === ROUTES.clearCredentials
        ? leaving(permissionsView({ connections: [other] }))
        : snapshotOf(
            permissionsView({ connections: [slackConnection(), other] }),
          ),
    );
    await model.load();

    expect(await model.disconnect(slackConnection())).toBe("conn:notion:");
  });

  it("keeps the pane where it is when the disconnect is refused", async () => {
    const loaded = permissionsView();
    const { model } = makeModel((url) =>
      url === ROUTES.clearCredentials
        ? refused(502, bodyFromText("keychain is locked"))
        : snapshotOf(loaded),
    );
    await model.load();

    const section = await model.disconnect(
      slackConnection({ account_label: "work@example.com" }),
    );

    expect(section).toBeNull();
    expect(model.writeError).toEqual({
      message:
        "Imbue Studio couldn't disconnect work@example.com from Slack. Try again. If this persists, report a bug.",
      details: "HTTP 502\nkeychain is locked",
    });
    expect(model.data).toEqual(loaded);
  });

  it("leaves the last good view on screen when a write is refused", async () => {
    const loaded = permissionsView();
    const { model } = makeModel((url) =>
      url === ROUTES.setOwnPermission
        ? refused(502, { error: "gateway refused" })
        : snapshotOf(loaded),
    );
    await model.load();

    await model.toggleSelf("shared-path-1", true);

    expect(model.data).toEqual(loaded);
    expect(model.status).toBe("ready");
    expect(model.writeError?.message).toBe("gateway refused");
  });

  it("carries the remedy a refusal names, for the button that fixes it", async () => {
    const { model } = makeModel((url) =>
      url === ROUTES.setOwnPermission
        ? refused(409, {
            error: "Imbue Studio no longer knows what this permission covers.",
            remedy: "ASK_AGENT",
          })
        : snapshotOf(permissionsView()),
    );
    await model.load();

    await model.toggleSelf("shared-path-1", true);

    expect(model.writeErrorRemedy).toBe("ASK_AGENT");
  });

  it("clears a stale error on request", async () => {
    const { model } = makeModel((url) =>
      url === ROUTES.setOwnPermission
        ? refused(502, { error: "nope" })
        : snapshotOf(permissionsView()),
    );
    await model.load();
    await model.toggleSelf("shared-path-1", true);
    expect(model.writeError).not.toBeNull();

    model.clearWriteError();

    expect(model.writeError).toBeNull();
  });
});

describe("PermissionsModel write serialization", () => {
  it("sends overlapping flips in click order and leaves the last response on screen", async () => {
    const order: string[] = [];
    const resolvers: (() => void)[] = [];
    const { model, requests } = makeModel((url, init) => {
      if (url !== ROUTES.setOwnPermission) return snapshotOf(permissionsView());
      const permission = (
        JSON.parse(String(init?.body)) as { permission: string }
      ).permission;
      order.push(permission);
      return new Promise<StubResponse>((resolve) => {
        resolvers.push(() => resolve(leaving(viewMarked(permission))));
      });
    });
    await model.load();
    const afterLoad = requests.length;

    const first = model.toggleSelf("first", true);
    const second = model.toggleSelf("second", true);
    await settle();

    // The second write has not reached the server yet: it waits its turn.
    expect(order).toEqual(["first"]);
    resolvers[0]();
    await settle();
    expect(order).toEqual(["first", "second"]);
    resolvers[1]();
    await Promise.all([first, second]);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.setOwnPermission,
      ROUTES.setOwnPermission,
    ]);
    expect(markOf(model)).toBe("second");
  });

  it("drops a second click on a row whose write is still in flight", async () => {
    const releases: (() => void)[] = [];
    const { model, requests } = makeModel((url) => {
      if (url !== ROUTES.setOwnPermission) return snapshotOf(permissionsView());
      return new Promise<StubResponse>((resolve) => {
        releases.push(() => resolve(leaving(permissionsView())));
      });
    });
    await model.load();
    const afterLoad = requests.length;

    const first = model.toggleSelf("shared-path-1", true);
    await settle();
    expect(model.isRowBusy(selfToggleRowKey("shared-path-1"))).toBe(true);
    await model.toggleSelf("shared-path-1", false);

    expect(requests.slice(afterLoad)).toHaveLength(1);
    expect(releases).toHaveLength(1);
    releases[0]();
    await first;
    expect(model.isRowBusy(selfToggleRowKey("shared-path-1"))).toBe(false);
  });

  it("keeps a busy row from blocking a different row", async () => {
    const { model } = makeModel((url) => {
      if (url !== ROUTES.setOwnPermission) return snapshotOf(permissionsView());
      return new Promise<StubResponse>(() => undefined);
    });
    await model.load();

    void model.toggleSelf("first", true);
    await settle();

    expect(model.isRowBusy(selfToggleRowKey("first"))).toBe(true);
    expect(model.isRowBusy(selfToggleRowKey("second"))).toBe(false);
  });

  it("reports the whole pane as writing while any change is in flight", async () => {
    // A write is not done until the workspace's own machine has taken it, and
    // its response replaces the whole view, so the pane locks around it.
    const releases: (() => void)[] = [];
    const { model } = makeModel((url) => {
      if (url !== ROUTES.setOwnPermission) return snapshotOf(permissionsView());
      return new Promise<StubResponse>((resolve) => {
        releases.push(() => resolve(leaving(permissionsView())));
      });
    });
    await model.load();
    expect(model.isWriting()).toBe(false);

    const flip = model.toggleSelf("shared-path-1", true);
    await settle();
    expect(model.isWriting()).toBe(true);

    releases[0]();
    await flip;
    expect(model.isWriting()).toBe(false);
  });
});

describe("PermissionsModel waiting requests", () => {
  // The rows are computed from the pending requests the pane read, most recent first.
  const pending = (...ids: string[]) =>
    ids.map((id) =>
      permissionRequest({ request_id: id, workspace_id: AGENT_ID }),
    );
  const waitingIds = (model: PermissionsModel): string[] | undefined =>
    model.data?.waiting_requests.map((entry) => entry.id);
  const makeWaitingModel = (requests: PaneReads["requests"]) =>
    makeModel(() => okWith(machineSnapshot()), {
      reads: { requests },
      isViewComputed: true,
    });

  it("lists the requests waiting on this workspace, oldest first, and no other workspace's", async () => {
    const { model } = makeWaitingModel([
      ...pending("evt-2"),
      permissionRequest({ request_id: "evt-elsewhere" }),
      ...pending("evt-1"),
    ]);
    expect(
      model.hasWaitingRequests(),
      "a pane that has not loaded offers no list",
    ).toBe(false);

    await model.load();

    expect(waitingIds(model)).toEqual(["evt-1", "evt-2"]);
    expect(model.hasWaitingRequests()).toBe(true);
  });

  it("has nothing waiting when every pending request is another workspace's", async () => {
    const { model } = makeWaitingModel([
      permissionRequest({ request_id: "evt-elsewhere" }),
    ]);

    await model.load();

    expect(model.hasWaitingRequests()).toBe(false);
  });

  it("drops an answered request from the pane at once", async () => {
    // The answer was given in this pane; a row that outlives it reads as an
    // answer that did not take.
    const { model, requests } = makeWaitingModel(pending("evt-2", "evt-1"));
    await model.load();
    const afterLoad = requests.length;

    model.forgetWaitingRequest("evt-1");

    expect(waitingIds(model)).toEqual(["evt-2"]);
    expect(requests, "nothing is read to drop it").toHaveLength(afterLoad);

    model.forgetWaitingRequest("evt-2");

    expect(model.hasWaitingRequests()).toBe(false);
  });

  it("brings back the row of a request whose answer was not recorded after all", async () => {
    const { model, requests } = makeWaitingModel(pending("evt-2", "evt-1"));
    await model.load();
    model.forgetWaitingRequest("evt-1");
    const afterLoad = requests.length;

    model.reloadWaitingRequests();
    await settle();

    expect(requests.slice(afterLoad).map((request) => request.url)).toContain(
      ROUTES.requests,
    );
    expect(waitingIds(model)).toEqual(["evt-1", "evt-2"]);
  });

  it("reads nothing again for a pane that has not loaded", async () => {
    const { model, requests } = makeWaitingModel(pending("evt-1"));

    model.reloadWaitingRequests();
    await settle();

    expect(requests).toEqual([]);
  });

  it("leaves the pane alone for a request it is not showing", async () => {
    const { model, redrawCount } = makeWaitingModel(pending("evt-1"));
    await model.load();
    const before = redrawCount();

    model.forgetWaitingRequest("evt-other");

    expect(waitingIds(model)).toEqual(["evt-1"]);
    expect(redrawCount()).toBe(before);
  });
});

/** A pane whose load reads the request `req-1` as waiting, which is what the first reconciliation then finds. */
const WAITING_ON_REQ_1: ModelOptions = {
  reads: {
    requests: [
      permissionRequest({ request_id: "req-1", workspace_id: AGENT_ID }),
    ],
  },
};

describe("PermissionsModel pending-request reconciliation", () => {
  it("re-reads when a request is resolved, so the strip and the toggles follow", async () => {
    const reads: PaneReads = {
      requests: [
        permissionRequest({ request_id: "req-1", workspace_id: AGENT_ID }),
      ],
    };
    let isResolved = false;
    const { model, requests } = makeModel(
      () =>
        okWith(
          machineSnapshot({
            accounts: [
              {
                service: "slack",
                account: "",
                credential_type: "authorizationBearer",
              },
            ],
            grants: isResolved
              ? [
                  {
                    scope: "slack-api",
                    account: "",
                    permissions: ["slack-chat-read"],
                  },
                ]
              : [],
          }),
        ),
      { reads, isViewComputed: true },
    );
    await model.load();
    expect(model.data?.waiting_requests.map((entry) => entry.id)).toEqual([
      "req-1",
    ]);
    expect(model.data?.connections[0].granted_count).toBe(0);
    // The first reconciliation only records what the load already answered with.
    await model.refreshIfPendingChanged(["req-1"]);
    expect(requests).toHaveLength(LOAD_READS.length);

    isResolved = true;
    reads.requests = [];
    await model.refreshIfPendingChanged([]);

    expect(urlsOf(requests.slice(LOAD_READS.length))).toEqual(REFRESH_READS);
    expect(model.data?.waiting_requests).toEqual([]);
    expect(model.data?.connections[0].granted_count).toBe(1);
  });

  it("re-reads at once for a request that came to be pending while the pane was being read", async () => {
    // Where the pending requests are read and not sent, the pane's own read of them can come before the first
    // one that names a request.
    const reads: PaneReads = { requests: [] };
    const { model, requests } = makeModel(machineShowing(), {
      reads,
      isViewComputed: true,
    });
    await model.load();
    expect(model.data?.waiting_requests).toEqual([]);
    reads.requests = [
      permissionRequest({ request_id: "req-1", workspace_id: AGENT_ID }),
    ];

    await model.refreshIfPendingChanged(["req-1"]);

    expect(urlsOf(requests.slice(LOAD_READS.length))).toEqual(REFRESH_READS);
    expect(model.data?.waiting_requests.map((entry) => entry.id)).toEqual([
      "req-1",
    ]);
  });

  it("stays put while the pending set is unchanged", async () => {
    const { model, requests } = makeModel(machineShowing(), WAITING_ON_REQ_1);
    await model.load();

    await model.refreshIfPendingChanged(["req-1"]);
    await model.refreshIfPendingChanged(["req-1"]);
    await model.refreshIfPendingChanged(["req-1"]);

    expect(requests).toHaveLength(LOAD_READS.length);
  });

  it("keeps the pane up rather than blanking it while the refresh runs", async () => {
    const releases: (() => void)[] = [];
    let snapshotReads = 0;
    const { model } = makeModel(() => {
      snapshotReads += 1;
      if (snapshotReads === 1) return snapshotOf(viewMarked("loaded"));
      return new Promise<StubResponse>((resolve) => {
        releases.push(() => resolve(snapshotOf(viewMarked("refreshed"))));
      });
    }, WAITING_ON_REQ_1);
    await model.load();
    await model.refreshIfPendingChanged(["req-1"]);

    const refresh = model.refreshIfPendingChanged([]);
    await settle();

    expect(model.status).toBe("ready");
    expect(markOf(model)).toBe("loaded");
    releases[0]();
    await refresh;
    expect(markOf(model)).toBe("refreshed");
  });

  it("waits its turn behind an in-flight flip rather than racing it", async () => {
    const releases: (() => void)[] = [];
    const { model, requests } = makeModel((url) => {
      if (url === ROUTES.setOwnPermission)
        return new Promise<StubResponse>((resolve) => {
          releases.push(() => resolve(leaving(viewMarked("flipped"))));
        });
      return snapshotOf(viewMarked("refreshed"));
    }, WAITING_ON_REQ_1);
    await model.load();
    await model.refreshIfPendingChanged(["req-1"]);
    const afterLoad = requests.length;

    const flip = model.toggleSelf("shared-path-1", true);
    await settle();
    const refresh = model.refreshIfPendingChanged([]);
    await settle();

    // The refresh has not been issued yet: the flip owns the chain.
    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.setOwnPermission,
    ]);
    releases[0]();
    await Promise.all([flip, refresh]);
    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.setOwnPermission,
      ...REFRESH_READS,
    ]);
    // The refresh ran last, so its view is the one on screen.
    expect(markOf(model)).toBe("refreshed");
  });

  it("says so inline when the refresh fails, leaving the last good view up", async () => {
    let isFailing = false;
    const { model } = makeModel(
      () =>
        isFailing
          ? refused(502, { error: "gateway is down" })
          : snapshotOf(viewMarked("good")),
      WAITING_ON_REQ_1,
    );
    await model.load();
    await model.refreshIfPendingChanged(["req-1"]);

    isFailing = true;
    await model.refreshIfPendingChanged([]);

    expect(model.status).toBe("ready");
    expect(markOf(model)).toBe("good");
    expect(model.refreshError).toEqual({
      message:
        "These permissions may be out of date -- Imbue Studio couldn't refresh them.",
      details: "HTTP 502\ngateway is down",
    });

    isFailing = false;
    await model.retryRefresh();

    expect(model.refreshError).toBeNull();
  });

  it("says nothing of a refresh that fails over a pane that holds no permissions", async () => {
    const { model } = makeModel(() =>
      refused(409, {
        code: "POLICY_FORMAT_NEWER",
        error: "The policy was written by a newer latchkey.",
        detail: null,
      }),
    );
    await model.load();
    const noticeAfterTheLoad = model.data?.unavailable_notice;

    await model.refreshIfPendingChanged(["req-of-another-workspace"]);

    // Nothing on the pane is out of date: it shows no permissions, and already says why.
    expect(model.refreshError).toBeNull();
    expect(model.data?.permissions_unavailable).toBe(true);
    expect(model.data?.unavailable_notice).toEqual(noticeAfterTheLoad);
  });

  it("drops the out-of-date notice once a write answers with a fresh snapshot", async () => {
    let isReadFailing = false;
    const { model } = makeModel((_url, init) => {
      if (init?.method === "POST") return leaving(viewMarked("written"));
      return isReadFailing
        ? refused(502, { error: "gateway is down" })
        : snapshotOf(viewMarked("good"));
    }, WAITING_ON_REQ_1);
    await model.load();
    await model.refreshIfPendingChanged(["req-1"]);
    isReadFailing = true;
    await model.refreshIfPendingChanged([]);
    expect(model.refreshError).not.toBeNull();

    await model.toggleSelf("shared-path-1", true);

    expect(markOf(model)).toBe("written");
    expect(model.refreshError).toBeNull();
  });
});

describe("PermissionsModel connect", () => {
  it("runs the sign-in and adopts the snapshot it answered, so the new connection arrives", async () => {
    const withNotion = permissionsView({
      connections: [
        slackConnection(),
        slackConnection({ service_name: "notion" }),
      ],
    });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.signIn
        ? signedIn(withNotion)
        : snapshotOf(permissionsView()),
    );
    await model.load();
    const afterLoad = requests.length;

    const section = await model.connectService("notion");

    // The sign-in answers the machine as it left it, so no read follows.
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.signIn,
        method: "POST",
        body: { service: "notion", account: null, is_new_account: false, method: null },
      },
    ]);
    expect(model.data).toEqual(withNotion);
    expect(section).toBe("conn:notion:");
    expect(model.isRowBusy(connectServiceRowKey("notion"))).toBe(false);
    expect(model.signInServiceName).toBeNull();
  });

  it("resolves to the account the sign-in added, not one the service already had", async () => {
    const first = slackConnection({
      account: "first@example.com",
      show_account_label: true,
    });
    const second = slackConnection({
      account: "second@example.com",
      show_account_label: true,
    });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.signIn
        ? signedIn(
            permissionsView({ connections: [first, second] }),
            "second@example.com",
          )
        : okWith({
            ...snapshotShowing(permissionsView({ connections: [first] })),
            accounts: [
              {
                service: "slack",
                account: "first@example.com",
                credential_type: "authorizationBearer",
              },
            ],
          }),
    );
    await model.load();

    const section = await model.connectService("slack");

    expect(section).toBe("conn:slack:second@example.com");
    // The machine already stores an account of the service, so the sign-in is
    // told to start in an empty browser, where another account can be picked.
    expect(postsOf(requests)[0].body).toEqual({
      service: "slack",
      account: null,
      is_new_account: true,
      method: null,
    });
  });

  it("signs in to GitHub through the GitHub app when that is what is asked, and ends as the other sign-in does", async () => {
    const github = githubConnection({ account: "octocat" });
    const withGithub = permissionsView({ connections: [github], available_connections: [] });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.signIn
        ? signedIn(withGithub, "octocat")
        : okWith(snapshotShowing(permissionsView({ connections: [], available_connections: [githubAvailable()] }))),
    );
    await model.load();
    model.openCredentialForm("github");

    const section = await model.connectGithubApp();

    expect(postsOf(requests)[0].body).toEqual({
      service: "github",
      account: null,
      is_new_account: false,
      method: "APP",
    });
    expect(section).toBe("conn:github:octocat");
    // The service is connected, so its other ways to connect are put away.
    expect(model.credentialFormServiceName).toBeNull();
    expect(model.signInServiceName).toBeNull();
  });

  it("keeps a flip made during the sign-in behind it, so the sign-in's snapshot never undoes the flip", async () => {
    // The sign-in blocks for seconds and the pane stays live underneath it. Its
    // answer is the machine from before the flip, so it has to land first.
    const releases: (() => void)[] = [];
    const { model, requests } = makeModel((url) => {
      if (url === ROUTES.signIn)
        return new Promise<StubResponse>((resolve) => {
          releases.push(() => resolve(signedIn(viewMarked("signed-in"))));
        });
      if (url === ROUTES.setOwnPermission)
        return leaving(viewMarked("flipped"));
      return snapshotOf(viewMarked("loaded"));
    });
    await model.load();
    const afterLoad = requests.length;

    const connect = model.connectService("notion");
    await settle();
    expect(model.signInServiceName).toBe("notion");
    const flip = model.toggleSelf("shared-path-1", true);
    await settle();
    // The flip was queued behind the sign-in: it has not been sent.
    expect(urlsOf(requests.slice(afterLoad))).toEqual([ROUTES.signIn]);
    releases[0]();
    await Promise.all([connect, flip]);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.signIn,
      ROUTES.setOwnPermission,
    ]);
    expect(markOf(model)).toBe("flipped");
  });

  it("resolves to nothing when the snapshot the sign-in answered carries no new connection for the service", async () => {
    const { model } = makeModel((url) =>
      url === ROUTES.signIn
        ? signedIn(permissionsView())
        : snapshotOf(permissionsView()),
    );
    await model.load();

    // The sign-in reported success but the service is absent from the pane:
    // there is nothing to show, and no other connection stands in for it.
    expect(await model.connectService("notion")).toBeNull();
  });

  it("reports a refused sign-in without re-reading", async () => {
    const loaded = permissionsView();
    const { model, requests, shownDialogs } = makeModel((url) =>
      url === ROUTES.signIn
        ? refused(502, {
            error: "Imbue Studio couldn't finish signing in to Notion.",
            detail: "the browser was closed",
          })
        : snapshotOf(loaded),
    );
    await model.load();
    const afterLoad = requests.length;

    const section = await model.connectService("notion");

    expect(section).toBeNull();
    expect(urlsOf(requests.slice(afterLoad))).toEqual([ROUTES.signIn]);
    expect(model.data).toEqual(loaded);
    // A refused sign-in is raised as a dialog, not as the inline banner the
    // load and toggle failures use: what the service says is an errand the
    // user has to run somewhere else, so it has to be read.
    expect(shownDialogs.map((dialog) => dialog.error)).toEqual([
      {
        message: "Imbue Studio couldn't finish signing in to Notion.",
        details: "HTTP 502\nthe browser was closed",
      },
    ]);
    expect(shownDialogs[0].title).toBe("Couldn't connect");
    expect(shownDialogs[0].workspaceAgentId).toBe(AGENT_ID);
    expect(
      model.writeError,
      "the inline banner is left for the other failures",
    ).toBeNull();
    expect(model.signInServiceName).toBeNull();
  });

  it("words a failed sign-in by the service's label and by what latchkey said of it", async () => {
    const detail = "The user did not grant all the permissions it asked for.";
    const { model, shownDialogs } = makeModel((url) =>
      url === ROUTES.signIn
        ? refused(502, {
            code: "SIGN_IN_FAILED",
            error: "The sign-in did not finish.",
            detail,
          })
        : snapshotOf(permissionsView()),
    );
    await model.load();

    await model.connectService("notion");

    expect(shownDialogs.map((dialog) => dialog.error)).toEqual([
      {
        message: "Notion wasn't given all the access this needs.",
        details: `HTTP 502\nThe sign-in did not finish.\n${detail}\n{"code":"SIGN_IN_FAILED"}`,
      },
    ]);
  });

  it("runs the sign-in again from the dialog's Try again", async () => {
    let attempts = 0;
    const withNotion = permissionsView({
      connections: [
        slackConnection(),
        slackConnection({ service_name: "notion" }),
      ],
    });
    const { model, requests, shownDialogs } = makeModel((url) => {
      if (url !== ROUTES.signIn) return snapshotOf(permissionsView());
      attempts += 1;
      return attempts === 1
        ? refused(502, {
            code: "SIGN_IN_FAILED",
            error: "The sign-in did not finish.",
            detail: null,
          })
        : signedIn(withNotion);
    });
    await model.load();
    await model.connectService("notion");

    shownDialogs[0].actions
      ?.find((action) => action.label === "Try again")
      ?.onclick();
    await settle();

    expect(urlsOf(postsOf(requests))).toEqual([ROUTES.signIn, ROUTES.signIn]);
    expect(model.data).toEqual(withNotion);
    expect(shownDialogs).toHaveLength(1);
  });

  it("cancels the sign-in that is running", async () => {
    const { model, requests } = makeModel((url) => {
      if (url === ROUTES.signIn)
        return new Promise<StubResponse>(() => undefined);
      if (url === ROUTES.cancelSignIn) return okWith({});
      return snapshotOf(permissionsView());
    });
    await model.load();
    void model.connectService("notion");
    await settle();
    expect(model.signInServiceName).toBe("notion");

    await model.cancelSignIn();

    expect(requests[requests.length - 1]).toEqual({
      url: ROUTES.cancelSignIn,
      method: "POST",
      body: {},
    });
    // The sign-in's own answer is what clears its row, not the cancel.
    expect(model.signInServiceName).toBe("notion");
    expect(model.isRowBusy(connectServiceRowKey("notion"))).toBe(true);
  });

  it("says so when the sign-in could not be cancelled, until the sign-in ends", async () => {
    const signIn: { end: (answer: StubResponse) => void } = {
      end: () => undefined,
    };
    const { model } = makeModel((url) => {
      if (url === ROUTES.signIn)
        return new Promise<StubResponse>((resolve) => {
          signIn.end = resolve;
        });
      if (url === ROUTES.cancelSignIn)
        return refused(502, {
          code: "UPSTREAM_UNREACHABLE",
          error: "unreachable",
        });
      return snapshotOf(permissionsView());
    });
    await model.load();
    const connecting = model.connectService("notion");
    await settle();

    await model.cancelSignIn();

    expect(model.writeError).toEqual(
      machineFailure(CANCEL_SIGN_IN, {
        status: 502,
        body: { code: "UPSTREAM_UNREACHABLE", error: "unreachable" },
      }).error,
    );
    // The sign-in still runs.
    expect(model.signInServiceName).toBe("notion");

    signIn.end(refused(409, { code: "SIGN_IN_CANCELLED", error: "cancelled" }));
    await connecting;

    expect(model.writeError).toBeNull();
    expect(model.signInServiceName).toBeNull();
  });

  it("sends nothing to cancel while no sign-in is running", async () => {
    const { model, requests } = makeModel(machineShowing());
    await model.load();
    const afterLoad = requests.length;

    await model.cancelSignIn();

    expect(requests).toHaveLength(afterLoad);
  });

  it("raises no dialog for a sign-in the user cancelled", async () => {
    const loaded = permissionsView();
    const { model, shownDialogs } = makeModel((url) =>
      url === ROUTES.signIn
        ? refused(409, {
            code: "SIGN_IN_CANCELLED",
            error: "The sign-in was cancelled.",
            detail: null,
          })
        : snapshotOf(loaded),
    );
    await model.load();

    const section = await model.connectService("notion");

    expect(section).toBeNull();
    expect(shownDialogs).toEqual([]);
    expect(model.writeError).toBeNull();
    expect(model.data).toEqual(loaded);
    expect(model.signInServiceName).toBeNull();
    expect(model.isRowBusy(connectServiceRowKey("notion"))).toBe(false);
  });
});

describe("connect action", () => {
  it("sends a browser service to the sign-in and a credential service to the form", () => {
    expect(connectActionFor(BROWSER_SIGN_IN)).toBe("browser_sign_in");
    expect(connectActionFor(credentialsSignIn())).toBe("credential_form");
  });

  it("offers nothing for a service with no sign-in and no inputs to ask for", () => {
    expect(
      connectActionFor(credentialsSignIn({ credential_parameters: [] })),
    ).toBe("unconnectable");
  });

  it("still signs a service in that takes a token as well, and offers the token as the other way", () => {
    expect(connectActionFor(tokenSignIn())).toBe("browser_sign_in");
    expect(hasCredentialAlternative(tokenSignIn())).toBe(true);
    expect(hasCredentialAlternative(BROWSER_SIGN_IN)).toBe(false);
  });

  it("holds the form back until every value, and any name it needs, is there", () => {
    const signIn = credentialsSignIn();
    expect(
      isCredentialFormComplete(signIn, { "access-key-id": "AKIA" }, ""),
    ).toBe(false);
    expect(
      isCredentialFormComplete(
        signIn,
        { "access-key-id": "AKIA", "secret-access-key": "   " },
        "",
      ),
    ).toBe(false);
    expect(
      isCredentialFormComplete(
        signIn,
        { "access-key-id": "AKIA", "secret-access-key": "s3cret" },
        "",
      ),
    ).toBe(true);
    const named = credentialsSignIn({ is_account_name_required: true });
    const values = { "access-key-id": "AKIA", "secret-access-key": "s3cret" };
    expect(isCredentialFormComplete(named, values, "")).toBe(false);
    expect(isCredentialFormComplete(named, values, "work")).toBe(true);
  });
});

describe("PermissionsModel connect with credentials", () => {
  /** AWS offered, with no account yet: its first is the unnamed default. */
  const offered = permissionsView({ available_connections: [awsAvailable()] });
  /** AWS connected once, so the next account typed in has to be named. */
  const connectedOnce = permissionsView({
    connections: [slackConnection(), awsConnection()],
    available_connections: [],
  });

  it("posts what the form carries and lands on the connection it created", async () => {
    const connected = permissionsView({
      connections: [
        slackConnection(),
        awsConnection(),
        awsConnection({ account: "work" }),
      ],
      available_connections: [],
    });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.addCredentials
        ? leaving(connected)
        : snapshotOf(connectedOnce),
    );
    await model.load();
    const afterLoad = requests.length;
    model.openCredentialForm("aws");
    // Pasted credentials, so whatever space came with them is cut.
    model.credentialValues = {
      "access-key-id": " AKIA ",
      "secret-access-key": "s3cret\n",
    };
    model.credentialAccountName = " work ";

    const section = await model.connectWithCredentials("aws");

    // The write answers the snapshot it left, so no re-read follows it.
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.addCredentials,
        method: "POST",
        body: {
          service: "aws",
          account: "work",
          values: { "access-key-id": "AKIA", "secret-access-key": "s3cret" },
        },
      },
    ]);
    expect(model.data).toEqual(connected);
    expect(section).toBe("conn:aws:work");
    expect(model.credentialFormServiceName).toBeNull();
    expect(model.isRowBusy(connectCredentialsRowKey("aws"))).toBe(false);
  });

  it("stores a service's first account as the unnamed default, whatever name was typed", async () => {
    const connected = permissionsView({
      connections: [slackConnection(), awsConnection()],
      available_connections: [],
    });
    const { model, requests } = makeModel((url) =>
      url === ROUTES.addCredentials ? leaving(connected) : snapshotOf(offered),
    );
    await model.load();
    model.openCredentialForm("aws");
    model.credentialValues = {
      "access-key-id": "AKIA",
      "secret-access-key": "s3cret",
    };
    model.credentialAccountName = "work";

    const section = await model.connectWithCredentials("aws");

    expect(postsOf(requests)[0].body).toEqual({
      service: "aws",
      account: "",
      values: { "access-key-id": "AKIA", "secret-access-key": "s3cret" },
    });
    expect(section).toBe("conn:aws:");
  });

  it("refuses a missing account name before anything is sent", async () => {
    const { model, requests } = makeModel(machineShowing(connectedOnce));
    await model.load();
    const afterLoad = requests.length;
    model.openCredentialForm("aws");
    model.credentialValues = {
      "access-key-id": "AKIA",
      "secret-access-key": "s3cret",
    };
    model.credentialAccountName = "   ";

    const section = await model.connectWithCredentials("aws");

    expect(section).toBeNull();
    expect(requests).toHaveLength(afterLoad);
    expect(model.credentialError).toEqual({
      message: "Enter a name for the new AWS account.",
      details: "",
    });
    // Typing the name is the fix, so there is no bug to report.
    expect(model.isCredentialErrorReportable).toBe(false);
    expect(model.isRowBusy(connectCredentialsRowKey("aws"))).toBe(false);
    expect(model.credentialFormServiceName).toBe("aws");
    expect(model.credentialValues).toEqual({
      "access-key-id": "AKIA",
      "secret-access-key": "s3cret",
    });
  });

  it("keeps the form and everything typed when a credential is refused, with no bug report to file", async () => {
    const { model, requests } = makeModel((url) =>
      url === ROUTES.addCredentials
        ? refused(422, {
            code: "CREDENTIALS_REFUSED",
            error: "latchkey would not store the credentials.",
            detail: "bad key id",
          })
        : snapshotOf(offered),
    );
    await model.load();
    const afterLoad = requests.length;
    model.openCredentialForm("aws");
    model.credentialValues = {
      "access-key-id": "AKIA",
      "secret-access-key": "wrong",
    };

    const section = await model.connectWithCredentials("aws");

    expect(section).toBeNull();
    expect(model.credentialError).toEqual({
      message:
        "Imbue Studio couldn't store those AWS credentials. Check them and try again.",
      details:
        'HTTP 422\nlatchkey would not store the credentials.\nbad key id\n{"code":"CREDENTIALS_REFUSED"}',
    });
    expect(model.isCredentialErrorReportable).toBe(false);
    expect(model.credentialFormServiceName).toBe("aws");
    expect(model.credentialValues).toEqual({
      "access-key-id": "AKIA",
      "secret-access-key": "wrong",
    });
    // The refusal belongs next to the fields, not to the pane at large.
    expect(model.writeError).toBeNull();
    expect(model.data).toEqual(offered);
    // Nothing was stored, so there is nothing new to read.
    expect(urlsOf(requests.slice(afterLoad))).toEqual([ROUTES.addCredentials]);
  });

  it("reads the machine again when the service did not accept the credentials it stored", async () => {
    // The credentials stay stored, so the account they made is on the machine
    // although the write was refused.
    const stored = permissionsView({
      connections: [slackConnection(), awsConnection()],
      available_connections: [],
    });
    let isStored = false;
    const { model, requests } = makeModel((url) => {
      if (url === ROUTES.addCredentials) {
        isStored = true;
        return refused(422, {
          code: "CREDENTIALS_UNUSABLE",
          error: "The service did not accept the credentials.",
          detail: "InvalidClientTokenId",
        });
      }
      return snapshotOf(isStored ? stored : offered);
    });
    await model.load();
    const afterLoad = requests.length;
    model.openCredentialForm("aws");
    model.credentialValues = {
      "access-key-id": "AKIA",
      "secret-access-key": "expired",
    };

    const section = await model.connectWithCredentials("aws");

    expect(section).toBeNull();
    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.addCredentials,
      ...REFRESH_READS,
    ]);
    expect(model.data).toEqual(stored);
    expect(model.credentialError?.message).toBe(
      "AWS did not accept those credentials. They may be mistyped or no longer valid (revoked, rotated or " +
        "expired), or Imbue Studio could not reach AWS to check them. Correct them if needed and try again.",
    );
    expect(model.isCredentialErrorReportable).toBe(false);
    expect(model.credentialFormServiceName).toBe("aws");
    expect(model.credentialValues).toEqual({
      "access-key-id": "AKIA",
      "secret-access-key": "expired",
    });
  });

  it("stores a token for a service that also signs in, without reading as its sign-in", async () => {
    const offered = permissionsView({ connections: [], available_connections: [githubAvailable()] });
    const github = githubConnection();
    const connected = permissionsView({ connections: [github], available_connections: [] });
    let answerAdd: (response: StubResponse) => void = () => undefined;
    const { model, requests } = makeModel((url) =>
      url === ROUTES.addCredentials
        ? new Promise<StubResponse>((resolve) => {
            answerAdd = resolve;
          })
        : snapshotOf(offered),
    );
    await model.load();
    model.openCredentialForm("github");
    model.credentialValues = { token: " ghp_example " };

    const connecting = model.connectWithCredentials("github");
    await settle();

    // The row's sign-in button sits beside the form, and is not what is running.
    expect(model.isRowBusy(connectCredentialsRowKey("github"))).toBe(true);
    expect(model.isRowBusy(connectServiceRowKey("github"))).toBe(false);
    expect(model.signInServiceName).toBeNull();
    answerAdd(leaving(connected));

    expect(await connecting).toBe("conn:github:");
    expect(postsOf(requests)).toEqual([
      {
        url: ROUTES.addCredentials,
        method: "POST",
        body: { service: "github", account: "", values: { token: "ghp_example" } },
      },
    ]);
    expect(model.credentialFormServiceName).toBeNull();
  });

  it("puts a service's token form away once its sign-in connected it", async () => {
    const offered = permissionsView({ connections: [], available_connections: [githubAvailable()] });
    const github = githubConnection();
    const connected = permissionsView({ connections: [github], available_connections: [] });
    const { model } = makeModel((url) => (url === ROUTES.signIn ? signedIn(connected) : snapshotOf(offered)));
    await model.load();
    model.openCredentialForm("github");
    model.credentialValues = { token: "ghp_example" };

    await model.connectService("github");

    expect(model.credentialFormServiceName).toBeNull();
    expect(model.credentialValues).toEqual({});
  });

  it("keeps a service's token form when its sign-in did not finish", async () => {
    const offered = permissionsView({ connections: [], available_connections: [githubAvailable()] });
    const { model } = makeModel((url) =>
      url === ROUTES.signIn
        ? refused(409, { code: "SIGN_IN_CANCELLED", error: "The sign-in was cancelled.", detail: null })
        : snapshotOf(offered),
    );
    await model.load();
    model.openCredentialForm("github");
    model.credentialValues = { token: "ghp_example" };

    await model.connectService("github");

    expect(model.credentialFormServiceName).toBe("github");
    expect(model.credentialValues).toEqual({ token: "ghp_example" });
  });

  it("resolves to nothing when the stored credentials produced no new connection", async () => {
    const { model } = makeModel(machineShowing());
    await model.load();
    model.openCredentialForm("aws");

    expect(await model.connectWithCredentials("aws")).toBeNull();
  });

  it("opens each form empty, and drops what was typed when it is closed", async () => {
    const { model } = makeModel(machineShowing());
    await model.load();
    model.openCredentialForm("aws");
    model.credentialValues = { "access-key-id": "AKIA" };
    model.credentialAccountName = "work";

    model.openCredentialForm("coolify");

    expect(model.credentialFormServiceName).toBe("coolify");
    expect(model.credentialValues).toEqual({});
    expect(model.credentialAccountName).toBe("");

    model.closeCredentialForm();

    expect(model.credentialFormServiceName).toBeNull();
  });
});

describe("permission section keys", () => {
  it("keys a connection by service and account, not by position", () => {
    expect(connectionSectionId(slackConnection())).toBe("conn:slack:");
    expect(
      connectionSectionId(slackConnection({ account: "work@example.com" })),
    ).toBe("conn:slack:work@example.com");
  });

  it("keeps a requested section only while it still exists", () => {
    const view = permissionsView();
    expect(resolvePermissionsSection(view, "conn:slack:")).toBe("conn:slack:");
    expect(resolvePermissionsSection(view, LOCAL_FILES_SECTION)).toBe(
      LOCAL_FILES_SECTION,
    );
    // A connection that was revoked out from under the deep link.
    expect(resolvePermissionsSection(view, "conn:notion:")).toBe("conn:slack:");
    expect(resolvePermissionsSection(view, null)).toBe("conn:slack:");
  });

  it("falls back to Add connection when there is nothing connected", () => {
    const empty = permissionsView({ connections: [] });
    expect(resolvePermissionsSection(empty, null)).toBe(ADD_CONNECTION_SECTION);
    expect(resolvePermissionsSection(null, null)).toBe(ADD_CONNECTION_SECTION);
  });

  it("gives each control kind its own busy identity", () => {
    const keys = [
      connectorToggleRowKey("slack-api", "", "read"),
      selfToggleRowKey("read"),
      revokeAllRowKey("slack", ""),
      disconnectRowKey("slack", ""),
      connectServiceRowKey("slack"),
    ];
    expect(new Set(keys).size).toBe(keys.length);
    // Parts are separated, so no run of names can collide with another key.
    expect(connectorToggleRowKey("a", "b", "c")).not.toBe(
      connectorToggleRowKey("a b", "", "c"),
    );
  });
});

describe("shared paths", () => {
  it("offers the two access modes latchkey actually has", () => {
    // WRITE is a superset of READ, so there is no write-without-read to offer.
    expect(FILE_SHARING_ACCESSES).toEqual(["READ", "WRITE"]);
    for (const access of FILE_SHARING_ACCESSES) {
      expect(fileSharingAccessLabel(access)).not.toBe("");
    }
  });

  it("posts the path and the chosen access when one is added or re-graded", async () => {
    const { model, requests } = makeModel(machineShowing());
    await model.load();
    const afterLoad = requests.length;

    await model.setSharedPath("/home/me/pictures", "WRITE");

    // A running sync travels the way the access says, so the syncs are read again.
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.sharePath,
        method: "POST",
        body: { path: "/home/me/pictures", access: "WRITE" },
      },
      { url: ROUTES.folderSyncs, method: "GET", body: null },
    ]);
  });

  it("adds a new path read-only, and leaves one already shared as it is", async () => {
    const { model, requests } = makeModel(
      machineShowing(permissionsView({ shared_paths: [sharedPath()] })),
    );
    await model.load();
    const afterLoad = requests.length;
    const shared = sharedPath().path;

    // Adding again would re-grade it to read-only, so nothing is written.
    await model.addSharedPath(shared);
    expect(requests).toHaveLength(afterLoad);

    // The syncs are read again behind it, which is how the new row learns whether it can be synced.
    await model.addSharedPath("/home/me/pictures");
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.sharePath,
        method: "POST",
        body: { path: "/home/me/pictures", access: "READ" },
      },
      { url: ROUTES.folderSyncs, method: "GET", body: null },
    ]);
  });

  it("posts only the path when one is removed", async () => {
    const { model, requests } = makeModel(machineShowing());
    await model.load();
    const afterLoad = requests.length;

    await model.removeSharedPath("/home/me/notes");

    // Its sync leaves with it, so the syncs are read again.
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.stopSharingPath,
        method: "POST",
        body: { path: "/home/me/notes" },
      },
      { url: ROUTES.folderSyncs, method: "GET", body: null },
    ]);
  });

  it("reads the machine again after a path write that answered no snapshot", async () => {
    let isRemoved = false;
    const { model, requests } = makeModel((url) => {
      if (url === ROUTES.stopSharingPath) {
        isRemoved = true;
        return SAYING_NOTHING;
      }
      return snapshotOf(
        permissionsView({ shared_paths: isRemoved ? [] : [sharedPath()] }),
      );
    });
    await model.load();
    const afterLoad = requests.length;

    await model.removeSharedPath(sharedPath().path);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.stopSharingPath,
      ...REFRESH_READS,
    ]);
    expect(model.data?.shared_paths).toEqual([]);
  });

  it("says a path could not be un-shared in that action's own words", async () => {
    const { model } = makeModel((url) =>
      url === ROUTES.stopSharingPath
        ? refused(500, {
            code: "POLICY_WRITE_FAILED",
            error: "The policy could not be written.",
            detail: null,
          })
        : snapshotOf(permissionsView({ shared_paths: [sharedPath()] })),
    );
    await model.load();

    await model.removeSharedPath(sharedPath().path);

    expect(model.writeError?.message).toBe(
      "Imbue Studio couldn't stop sharing that folder -- agents can still reach it. Try again.",
    );
  });

  it("gives each control on a row its own busy identity", () => {
    const keys = [
      folderSyncToggleRowKey("/home/me/a"),
      pathAccessRowKey("/home/me/a"),
      pathRemoveRowKey("/home/me/a"),
    ];
    expect(new Set(keys).size).toBe(keys.length);
  });
});

describe("keeping a shared path in sync", () => {
  /** A pane computed from a machine that shares ~/notes, whose sync this computer reports as `reads` says. */
  const makeSyncingModel = (
    reads: PaneReads,
    responder: Responder = () => okWith(SHARING_NOTES),
  ) => {
    // The same object the caller holds, so a suite that changes what it answers between reads is heard.
    reads.thisComputer ??= THIS_COMPUTER;
    return makeModel(responder, { reads, isViewComputed: true });
  };
  const notesRow = (model: PermissionsModel) => {
    const row = model.data?.shared_paths[0];
    if (row === undefined) throw new Error("expected the pane to list ~/notes");
    return row;
  };

  it("offers every clash rule the wire contract has", () => {
    // Derived from the label map, so a value added upstream that nobody
    // labelled would show up here rather than silently missing from the row.
    expect(FOLDER_SYNC_CONFLICTS).toEqual([
      "NEWER",
      "THIS_COMPUTER",
      "WORKSPACE",
    ]);
    for (const conflict of FOLDER_SYNC_CONFLICTS)
      expect(folderSyncConflictLabel(conflict)).not.toBe("");
  });

  it("reads the switch as the destination the user chose, not how far it has got", () => {
    expect(
      isPathSyncOn(sharedPath({ sync: pathSync({ state: "STARTING" }) })),
    ).toBe(true);
    expect(
      isPathSyncOn(sharedPath({ sync: pathSync({ state: "SYNCING" }) })),
    ).toBe(true);
    // Still wanted, so still on -- the reason sits beside it rather than
    // quietly moving the switch the user set.
    expect(
      isPathSyncOn(sharedPath({ sync: pathSync({ state: "FAILED" }) })),
    ).toBe(true);
    // On its way out: the destination is already the other one.
    expect(
      isPathSyncOn(
        sharedPath({
          sync: pathSync({ activity: "INACTIVE", state: "DEACTIVATING" }),
        }),
      ),
    ).toBe(false);
    expect(isPathSyncOn(sharedPath({ sync: null }))).toBe(false);
  });

  it("keeps the overlap warning current from the poll, not only from a full read", async () => {
    // The warning is about what *other* workspaces are doing, which this pane
    // learns no other way: a full read happens on open and after a write here.
    const reads: PaneReads = {
      folderSyncs: notesSyncs(pathSync({ state: "SYNCING" })),
    };
    const { model, requests } = makeSyncingModel(reads);
    await model.load();
    expect(notesRow(model).sync_overlap_warning).toBe("");

    reads.folderSyncs = notesSyncs(
      pathSync({ state: "SYNCING" }),
      "also synced",
    );
    await model.refreshLiveFolderSyncs();

    expect(requests[requests.length - 1]?.url).toBe(NOTES_SYNCS_READ);
    expect(notesRow(model).sync_overlap_warning).toBe("also synced");
  });

  it("polls the folder-sync endpoint, not the whole pane", async () => {
    // The whole pane costs a round trip to the workspace's machine; this runs
    // once a second, so it must ask for the half that is already local.
    const { model, requests } = makeSyncingModel({
      folderSyncs: notesSyncs(pathSync({ state: "SYNCING" })),
    });
    await model.load();
    const beforePoll = requests.length;

    await model.refreshLiveFolderSyncs();

    expect(urlsOf(requests.slice(beforePoll))).toEqual([NOTES_SYNCS_READ]);
  });

  it("keeps re-reading a folder that is still on its way, in either direction", () => {
    expect(
      isPathSyncLive(sharedPath({ sync: pathSync({ state: "STARTING" }) })),
    ).toBe(true);
    expect(
      isPathSyncLive(
        sharedPath({
          sync: pathSync({ activity: "INACTIVE", state: "DEACTIVATING" }),
        }),
      ),
    ).toBe(true);
    expect(
      isPathSyncLive(
        sharedPath({
          sync: pathSync({ activity: "DISCARDED", state: "DISCARDING" }),
        }),
      ),
    ).toBe(true);
    // Nothing left to report, so polling it would cost a request for no news.
    expect(
      isPathSyncLive(sharedPath({ sync: pathSync({ state: "FAILED" }) })),
    ).toBe(false);
    expect(
      isPathSyncLive(
        sharedPath({
          sync: pathSync({ activity: "INACTIVE", state: "STOPPED" }),
        }),
      ),
    ).toBe(false);
  });

  it("posts the path and the clash rule when the switch goes on", async () => {
    // No direction: it says the same thing as the access already granted, so
    // the server derives it there rather than trusting a pair that could
    // disagree with each other.
    const row = sharedPath();
    const { model, requests } = makeModel(
      machineShowing(permissionsView({ shared_paths: [row] })),
    );
    await model.load();

    await model.toggleSync(row, true);

    expect(postsOf(requests)).toEqual([
      {
        url: `${ROUTES.folderSyncs}/toggle`,
        method: "POST",
        body: {
          path: row.path,
          enabled: true,
          conflict: "NEWER",
          is_local_deletion_blocked: false,
        },
      },
    ]);
  });

  function makeConfirmingModel(
    row: SharedPath,
    answer: boolean,
    roomWarning = "",
  ): { model: PermissionsModel; requests: RecordedRequest[]; asked: string[] } {
    const asked: string[] = [];
    const showing = machineShowing(permissionsView({ shared_paths: [row] }));
    const { model, requests } = makeModel(
      (url, init) =>
        url.startsWith(`${ROUTES.folderSyncs}/census`)
          ? okWith({
              summary: "This folder holds 12 files (3.0 KB).",
              room_warning: roomWarning,
            })
          : showing(url, init),
      {
        confirm: (message) => {
          asked.push(message);
          return answer;
        },
      },
    );
    return { model, requests, asked };
  }

  it("says what a mirror does and how much the folder holds before a sync starts", async () => {
    const row = sharedPath({ access: "WRITE" });
    const { model, requests, asked } = makeConfirmingModel(row, true);
    await model.load();
    const afterLoad = requests.length;

    await model.startSyncAfterConfirming(row);

    expect(asked).toEqual([
      `${folderSyncMirrorWarning("WRITE")}\n\nThis folder holds 12 files (3.0 KB).\n\nStart syncing?`,
    ]);
    expect(urlsOf(requests.slice(afterLoad, afterLoad + 2))).toEqual([
      `${ROUTES.folderSyncs}/census?path=${encodeURIComponent(row.path)}`,
      `${ROUTES.folderSyncs}/toggle`,
    ]);
  });

  it("warns before a sync that would leave the workspace's disk nearly full", async () => {
    const row = sharedPath({ access: "WRITE" });
    const warning =
      "Syncing adds about 2.00 GB to the workspace, which has 1.00 GB free, so it would leave less than 500.0 MB.";
    const { model, asked } = makeConfirmingModel(row, true, warning);
    await model.load();

    await model.startSyncAfterConfirming(row);

    expect(asked).toEqual([
      `${folderSyncMirrorWarning("WRITE")}\n\nThis folder holds 12 files (3.0 KB).\n\n${warning}\n\nStart syncing?`,
    ]);
  });

  it("starts nothing when the user does not go ahead", async () => {
    const row = sharedPath();
    const { model, requests } = makeConfirmingModel(row, false);
    await model.load();

    await model.startSyncAfterConfirming(row);

    expect(postsOf(requests)).toEqual([]);
  });

  it("asks once when the switch is clicked again while the folder is being counted", async () => {
    const row = sharedPath({ access: "WRITE" });
    const { model, asked } = makeConfirmingModel(row, true);
    await model.load();

    await Promise.all([
      model.startSyncAfterConfirming(row),
      model.startSyncAfterConfirming(row),
    ]);

    expect(asked).toHaveLength(1);
  });

  it("names the one-way mirror for a read-only folder", () => {
    expect(folderSyncMirrorWarning("READ")).toContain(
      "deleted on your computer",
    );
    expect(folderSyncMirrorWarning("WRITE")).toContain(
      "deleted on either side",
    );
  });

  it("adopts the rows a sync write answered, without reading them again", async () => {
    const { model, requests } = makeSyncingModel(
      { folderSyncs: notesSyncs(null) },
      (url) =>
        url === notesSyncsWrite("toggle")
          ? okWith({
              rows: [
                { path: NOTES_PATH, sync: pathSync({ state: "STARTING" }) },
              ],
            })
          : okWith(SHARING_NOTES),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.toggleSync(notesRow(model), true);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      notesSyncsWrite("toggle"),
    ]);
    expect(notesRow(model).sync?.state).toBe("STARTING");
    expect(model.writeError).toBeNull();
  });

  it("reads the syncs again after a sync write that did not say how they stand", async () => {
    const reads: PaneReads = { folderSyncs: notesSyncs(null) };
    const { model, requests } = makeSyncingModel(reads, (url) => {
      if (url !== notesSyncsWrite("toggle")) return okWith(SHARING_NOTES);
      reads.folderSyncs = notesSyncs(pathSync({ state: "STARTING" }));
      return okWith({});
    });
    await model.load();
    const afterLoad = requests.length;

    await model.toggleSync(notesRow(model), true);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      notesSyncsWrite("toggle"),
      NOTES_SYNCS_READ,
    ]);
    expect(notesRow(model).sync?.state).toBe("STARTING");
  });

  it("carries a changed setting to a running sync in one write", async () => {
    // The controls only appear once sync is on, so changing one is an
    // adjustment to something already running. Turning it off first would
    // rename the machine's copy out of the way and straight back again.
    const row = sharedPath({ sync: pathSync() });
    const { model, requests } = makeModel(
      machineShowing(permissionsView({ shared_paths: [row] })),
    );
    await model.load();

    await model.setSyncConflict(row, "THIS_COMPUTER");

    expect(postsOf(requests).map((request) => request.body)).toEqual([
      {
        path: row.path,
        enabled: true,
        conflict: "THIS_COMPUTER",
        is_local_deletion_blocked: false,
      },
    ]);
  });

  it("restarts a running two-way sync so it never deletes files on this computer", async () => {
    const row = sharedPath({
      access: "WRITE",
      sync: pathSync({ direction: "BOTH" }),
    });
    const { model, requests } = makeModel(
      machineShowing(permissionsView({ shared_paths: [row] })),
    );
    await model.load();

    await model.setLocalDeletionBlocked(row, true);

    expect(model.isLocalDeletionBlockedFor(row)).toBe(true);
    expect(postsOf(requests).map((request) => request.body)).toEqual([
      {
        path: row.path,
        enabled: true,
        conflict: "NEWER",
        is_local_deletion_blocked: true,
      },
    ]);
  });

  it("reads whether local deletions are blocked from the running sync until the user changes it", () => {
    const { model } = makeModel(machineShowing());

    expect(
      model.isLocalDeletionBlockedFor(
        sharedPath({ sync: pathSync({ is_local_deletion_blocked: true }) }),
      ),
    ).toBe(true);
    expect(
      model.isLocalDeletionBlockedFor(sharedPath({ sync: pathSync() })),
    ).toBe(false);
    expect(model.isLocalDeletionBlockedFor(sharedPath())).toBe(false);
  });

  it("says deletions stay on this computer when a two-way sync keeps them off it", () => {
    expect(folderSyncMirrorWarning("WRITE", true)).toBe(
      folderSyncMirrorWarning("READ"),
    );
  });

  it("never drops a sync click, however fast they come", async () => {
    // Each one records where the folder should end up; the server keeps the
    // last. Dropping one would leave it somewhere nobody chose.
    const row = sharedPath({ sync: pathSync() });
    const { model, requests } = makeModel(
      machineShowing(permissionsView({ shared_paths: [row] })),
    );
    await model.load();

    await Promise.all([
      model.toggleSync(row, false),
      model.toggleSync(row, true),
      model.toggleSync(row, false),
    ]);

    const posted = postsOf(requests).map(
      (request) => request.body as { enabled: boolean },
    );
    expect(posted.map((body) => body.enabled)).toEqual([false, true, false]);
  });

  it("keeps each row's pending choice to itself", async () => {
    const { model } = makeModel(machineShowing());
    await model.setSyncConflict(
      sharedPath({ path: "/home/me/a" }),
      "THIS_COMPUTER",
    );
    expect(model.syncConflictFor(sharedPath({ path: "/home/me/a" }))).toBe(
      "THIS_COMPUTER",
    );
    expect(model.syncConflictFor(sharedPath({ path: "/home/me/b" }))).toBe(
      "NEWER",
    );
  });

  it("keeps re-reading while a sync is alive, and stops once it is not", async () => {
    // A sync moves between synced and syncing every time something is carried
    // across, so watching only the starting edge froze the row on "Synced".
    const reads: PaneReads = {
      folderSyncs: notesSyncs(pathSync({ state: "STARTING" })),
    };
    const { model, requests } = makeSyncingModel(reads);
    await model.load();
    let sent = requests.length;

    // Each poll reads the state the next one finds on screen.
    for (const state of ["SYNCED", "SYNCING", "STOPPED"] as const) {
      reads.folderSyncs = notesSyncs(pathSync({ state }));
      await model.refreshLiveFolderSyncs();
      sent += 1;
      expect(requests.length).toBe(sent);
      expect(notesRow(model).sync?.state).toBe(state);
    }

    await model.refreshLiveFolderSyncs();
    expect(requests.length).toBe(sent);
  });

  it("does not poll a sync that failed on its own", async () => {
    const { model, requests } = makeSyncingModel({
      folderSyncs: notesSyncs(pathSync({ state: "FAILED" })),
    });
    await model.load();
    const afterLoad = requests.length;

    await model.refreshLiveFolderSyncs();

    expect(requests).toHaveLength(afterLoad);
  });

  it("posts only the path to bring a failed sync up again", async () => {
    const { model, requests } = makeSyncingModel(
      { folderSyncs: notesSyncs(pathSync({ state: "FAILED" })) },
      (url) =>
        url === notesSyncsWrite("retry")
          ? okWith({
              rows: [
                { path: NOTES_PATH, sync: pathSync({ state: "RESTARTING" }) },
              ],
            })
          : okWith(SHARING_NOTES),
    );
    await model.load();

    await model.retrySync(notesRow(model));

    expect(postsOf(requests)).toEqual([
      {
        url: notesSyncsWrite("retry"),
        method: "POST",
        body: { path: NOTES_PATH },
      },
    ]);
    expect(notesRow(model).sync?.state).toBe("RESTARTING");
  });

  it("drops the row's sync when a retry finds the app holds none for the folder any more", async () => {
    // Nothing is left to retry, so the row goes back to offering the switch.
    const { model } = makeSyncingModel(
      { folderSyncs: notesSyncs(pathSync({ state: "FAILED" })) },
      (url) =>
        url === notesSyncsWrite("retry")
          ? refused(409, {
              error: "Imbue Studio has no sync to start again for that folder.",
              reason: "NO_SYNC_RECORD",
            })
          : okWith(SHARING_NOTES),
    );
    await model.load();

    await model.retrySync(notesRow(model));

    expect(notesRow(model).sync).toBeNull();
    expect(model.writeError?.message).toBe(
      "Imbue Studio has no sync to start again for that folder.",
    );
  });

  it("keeps the row's sync on a retry refused for any other reason", async () => {
    const { model } = makeSyncingModel(
      { folderSyncs: notesSyncs(pathSync({ state: "FAILED" })) },
      (url) =>
        url === notesSyncsWrite("retry")
          ? refused(502, {
              error: "Imbue Studio couldn't reach that workspace.",
            })
          : okWith(SHARING_NOTES),
    );
    await model.load();

    await model.retrySync(notesRow(model));

    expect(notesRow(model).sync?.state).toBe("FAILED");
    expect(model.writeError?.message).toBe(
      "Imbue Studio couldn't reach that workspace.",
    );
  });
});

describe("PermissionsModel on a machine that leaves each computer its own grants", () => {
  const PICTURES_PATH = "/home/me/pictures";
  const sharing = (path: string): SnapshotOwnPermission => ({
    name: `minds-file-server-read-host-here:${path}`,
    is_granted: true,
    is_defined: true,
  });
  /** A machine of the workspace's own, with Slack connected and nothing of this computer's in its policy. */
  const REMOTE = machineSnapshot({
    is_store_shared: false,
    accounts: [{ service: "slack", account: "", credential_type: "browser" }],
  });
  const routedThrough = (route: string[]) =>
    machineSnapshot({ ...REMOTE, routes: [{ service: "slack", route }] });
  const AGREE = { service: "slack", is_agreed: true };
  const WITHDRAW = { service: "slack", is_agreed: false };
  const ownAnswer = (grants: SnapshotOwnPermission[] = []): StubResponse =>
    okWith({ snapshot: null, own_permissions: grants });

  /** A pane over a machine that answers `snapshot()` to a read, and `responder` to everything else. */
  function makeOwnModel(
    responder: Responder,
    snapshot: () => ReturnType<typeof machineSnapshot> = () => REMOTE,
    reads: PaneReads = {},
  ) {
    return makeModel(
      (url, init) =>
        url === ROUTES.snapshot ? okWith(snapshot()) : responder(url, init),
      {
        reads: { thisComputer: THIS_COMPUTER, computerGrants: [], ...reads },
        isViewComputed: true,
      },
    );
  }

  const routeOf = (model: PermissionsModel): string[] | undefined =>
    model.data?.connections[0]?.desktop_egress.route;
  const sharedPaths = (model: PermissionsModel): string[] =>
    (model.data?.shared_paths ?? []).map((row) => row.path);

  it("draws this computer's sections from the list this computer keeps, whatever the snapshot names", async () => {
    const stale = machineSnapshot({
      ...REMOTE,
      own_permissions: [sharing("/home/me/old")],
    });
    const { model, requests } = makeOwnModel(
      () => ownAnswer(),
      () => stale,
      { computerGrants: [sharing(NOTES_PATH)] },
    );

    await model.load();

    expect(sharedPaths(model)).toEqual([NOTES_PATH]);
    // The syncs asked about are those of the folders this computer says it shares.
    expect(urlsOf(requests)).toContain(NOTES_SYNCS_READ);
  });

  it("draws them from the snapshot for a machine whose policy still holds them", async () => {
    const { model } = makeOwnModel(
      () => ownAnswer(),
      () => SHARING_NOTES,
      { computerGrants: null },
    );

    await model.load();

    expect(sharedPaths(model)).toEqual([NOTES_PATH]);
  });

  it("adopts the list a write answered, and reads the machine no more", async () => {
    const { model, requests } = makeOwnModel(
      () => ownAnswer([sharing(NOTES_PATH), sharing(PICTURES_PATH)]),
      undefined,
      {
        computerGrants: [sharing(NOTES_PATH)],
      },
    );
    await model.load();
    const afterLoad = requests.length;

    await model.addSharedPath(PICTURES_PATH);

    expect(sharedPaths(model)).toEqual([NOTES_PATH, PICTURES_PATH]);
    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.sharePath,
      `${ROUTES.folderSyncs}?shared_path=${encodeURIComponent(NOTES_PATH)}&shared_path=${encodeURIComponent(PICTURES_PATH)}`,
    ]);
    expect(model.writeError).toBeNull();
  });

  it("reads this computer's list again with the machine after a write that said nothing", async () => {
    // Read on every request, so the test changes what this computer answers next.
    const reads: PaneReads = {
      thisComputer: THIS_COMPUTER,
      computerGrants: [sharing(NOTES_PATH)],
    };
    const { model, requests } = makeModel(
      (url) => (url === ROUTES.snapshot ? okWith(REMOTE) : SAYING_NOTHING),
      {
        reads,
        isViewComputed: true,
      },
    );
    await model.load();
    const afterLoad = requests.length;

    reads.computerGrants = [];
    await model.removeSharedPath(NOTES_PATH);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([
      ROUTES.stopSharingPath,
      ...REFRESH_READS,
    ]);
    expect(sharedPaths(model)).toEqual([]);
  });

  it("says the pane may be out of date when this computer's grants could not be read, and draws the rest", async () => {
    let isRefused = true;
    const model = new PermissionsModel(AGENT_ID, {
      platform: platformOverJson(async (url) => {
        if (url === ROUTES.deviceGrants && isRefused)
          return refused(500, { error: "could not be read" });
        if (url === ROUTES.snapshot) return okWith(SHARING_NOTES);
        return (
          answerPaneRead(url, AGENT_ID, {
            thisComputer: THIS_COMPUTER,
            computerGrants: [],
          }) ?? SAYING_NOTHING
        );
      }),
      redraw: () => undefined,
    });

    await model.load();

    expect(model.status).toBe("ready");
    expect(model.refreshError?.message).toBe(
      "These permissions may be out of date -- Imbue Studio couldn't refresh them.",
    );
    expect(sharedPaths(model)).toEqual([NOTES_PATH]);

    // Try again reads it, and this computer's (empty) list is then what is drawn.
    isRefused = false;
    await model.retryRefresh();
    expect(model.refreshError).toBeNull();
    expect(sharedPaths(model)).toEqual([]);
  });

  it("keeps saying so after a write the machine answered, until this computer's grants are read", async () => {
    let isRefused = true;
    const model = new PermissionsModel(AGENT_ID, {
      platform: platformOverJson(async (url) => {
        if (url === ROUTES.deviceGrants && isRefused)
          return refused(500, { error: "could not be read" });
        if (url === ROUTES.snapshot) return okWith(REMOTE);
        if (url === ROUTES.toggle) return okWith({ snapshot: REMOTE });
        return (
          answerPaneRead(url, AGENT_ID, {
            thisComputer: THIS_COMPUTER,
            computerGrants: [],
          }) ?? SAYING_NOTHING
        );
      }),
      redraw: () => undefined,
    });
    await model.load();
    expect(model.refreshError).not.toBeNull();

    await model.toggleConnector("slack-api", "", "slack-chat-read", true);

    // The machine's snapshot says nothing of what this computer shares.
    expect(model.writeError).toBeNull();
    expect(model.refreshError?.message).toBe(
      "These permissions may be out of date -- Imbue Studio couldn't refresh them.",
    );

    isRefused = false;
    await model.retryRefresh();
    expect(model.refreshError).toBeNull();
  });

  it("has this computer agree before the machine's route names it", async () => {
    let route = ["self"];
    const { model, requests } = makeOwnModel(
      (url) => {
        if (url === ROUTES.routeAgreement) return ownAnswer();
        route = ["host-here", "self"];
        return okWith({ snapshot: routedThrough(route) });
      },
      () => routedThrough(route),
    );
    await model.load();
    const afterLoad = requests.length;

    const isSaved = await model.setDesktopEgressRoute("slack", [
      "host-here",
      "self",
    ]);

    expect(isSaved).toBe(true);
    expect(postsOf(requests.slice(afterLoad))).toEqual([
      { url: ROUTES.routeAgreement, method: "POST", body: AGREE },
      {
        url: ROUTES.route,
        method: "POST",
        body: { service: "slack", route: ["host-here", "self"] },
      },
    ]);
    // Each answer said how its own side stands, so nothing is read again.
    expect(requests.slice(afterLoad)).toHaveLength(2);
    expect(routeOf(model)).toEqual(["host-here", "self"]);
    expect(model.writeError).toBeNull();
  });

  it("sets no route when this computer could not agree", async () => {
    const { model, requests } = makeOwnModel((url) =>
      url === ROUTES.routeAgreement
        ? refused(500, { error: "The agreement could not be written." })
        : ownAnswer(),
    );
    await model.load();
    const afterLoad = requests.length;

    const isSaved = await model.setDesktopEgressRoute("slack", [
      "host-here",
      "self",
    ]);

    expect(isSaved).toBe(false);
    expect(urlsOf(requests.slice(afterLoad))).toEqual([ROUTES.routeAgreement]);
    expect(routeOf(model)).toEqual(["self"]);
    expect(model.writeError?.message).toBe(
      "The agreement could not be written.",
    );
  });

  it("leaves the agreement, which lets nothing through, when the machine refuses the route, and agrees again with the next try", async () => {
    let isRouteRefused = true;
    const { model, requests } = makeOwnModel((url) => {
      if (url === ROUTES.routeAgreement) return ownAnswer();
      return isRouteRefused
        ? refused(502, {
            code: "UPSTREAM_UNREACHABLE",
            error: "The machine did not answer.",
            detail: null,
          })
        : okWith({ snapshot: routedThrough(["host-here", "self"]) });
    });
    await model.load();
    const afterLoad = requests.length;

    const isSaved = await model.setDesktopEgressRoute("slack", [
      "host-here",
      "self",
    ]);

    expect(isSaved).toBe(false);
    expect(
      postsOf(requests.slice(afterLoad)).map((request) => [
        request.url,
        request.body,
      ]),
    ).toEqual([
      [ROUTES.routeAgreement, AGREE],
      [ROUTES.route, { service: "slack", route: ["host-here", "self"] }],
    ]);
    expect(routeOf(model)).toEqual(["self"]);
    expect(model.writeError?.message).toBe(
      "Imbue Studio couldn't apply that change to the workspace. Try again.",
    );

    isRouteRefused = false;
    const afterRefusal = requests.length;
    expect(
      await model.setDesktopEgressRoute("slack", ["host-here", "self"]),
    ).toBe(true);
    expect(urlsOf(requests.slice(afterRefusal))).toEqual([
      ROUTES.routeAgreement,
      ROUTES.route,
    ]);
    expect(routeOf(model)).toEqual(["host-here", "self"]);
  });

  it("takes this computer's agreement back once the machine's route no longer names it", async () => {
    const { model, requests } = makeOwnModel(
      (url) =>
        url === ROUTES.routeAgreement
          ? ownAnswer()
          : okWith({ snapshot: REMOTE }),
      () => routedThrough(["host-here"]),
    );
    await model.load();
    const afterLoad = requests.length;

    const isSaved = await model.setDesktopEgressRoute("slack", ["self"]);

    expect(isSaved).toBe(true);
    expect(requests.slice(afterLoad)).toEqual([
      {
        url: ROUTES.route,
        method: "POST",
        body: { service: "slack", route: ["self"] },
      },
      { url: ROUTES.routeAgreement, method: "POST", body: WITHDRAW },
    ]);
    expect(routeOf(model)).toEqual(["self"]);
    expect(model.writeError).toBeNull();
  });

  it("keeps the agreement while the machine still routes through this computer", async () => {
    const { model, requests } = makeOwnModel(
      (url) =>
        url === ROUTES.route
          ? refused(502, {
              code: "UPSTREAM_TIMEOUT",
              error: "The machine took too long.",
              detail: null,
            })
          : ownAnswer(),
      () => routedThrough(["host-here"]),
    );
    await model.load();
    const afterLoad = requests.length;

    const isSaved = await model.setDesktopEgressRoute("slack", ["self"]);

    expect(isSaved).toBe(false);
    expect(urlsOf(requests.slice(afterLoad))).toEqual([ROUTES.route]);
    expect(routeOf(model)).toEqual(["host-here"]);
  });

  it("says the agreement was left behind when the route was set and it could not be taken back", async () => {
    const { model } = makeOwnModel(
      (url) =>
        url === ROUTES.routeAgreement
          ? refused(500, {
              code: "INTERNAL_ERROR",
              error: "The agreement could not be removed.",
              detail: null,
            })
          : okWith({ snapshot: REMOTE }),
      () => routedThrough(["host-here"]),
    );
    await model.load();

    const isSaved = await model.setDesktopEgressRoute("slack", ["self"]);

    // The route is what the user set, and it took.
    expect(isSaved).toBe(true);
    expect(routeOf(model)).toEqual(["self"]);
    expect(model.writeError?.message).toBe(
      WITHDRAW_ROUTE_AGREEMENT.generalSentence,
    );
  });

  it("keeps this computer's agreement when another computer on the route is moved or removed", async () => {
    const { model, requests } = makeOwnModel(
      (url) =>
        url === ROUTES.routeAgreement
          ? ownAnswer()
          : okWith({ snapshot: routedThrough(["host-here", "self"]) }),
      () => routedThrough(["host-office", "host-here", "self"]),
    );
    await model.load();
    const afterLoad = requests.length;

    await model.setDesktopEgressRoute("slack", ["host-here", "self"]);

    expect(
      postsOf(requests.slice(afterLoad)).map((request) => [
        request.url,
        request.body,
      ]),
    ).toEqual([
      [ROUTES.routeAgreement, AGREE],
      [ROUTES.route, { service: "slack", route: ["host-here", "self"] }],
    ]);
    // Another computer is one the editor only reorders or removes.
    expect(model.data?.desktops).toEqual([
      { device_id: "host-here", is_this_computer: true },
    ]);
  });

  it("sets no route while it cannot learn whether this computer has to agree to it, and reads that first", async () => {
    let isRefused = true;
    const requests: string[] = [];
    const model = new PermissionsModel(AGENT_ID, {
      platform: platformOverJson(async (url) => {
        requests.push(url);
        if (url === ROUTES.deviceGrants)
          return isRefused
            ? refused(500, { error: "could not be read" })
            : ownAnswer();
        if (url === ROUTES.snapshot) return okWith(REMOTE);
        if (url === ROUTES.routeAgreement) return ownAnswer();
        if (url === ROUTES.route)
          return okWith({ snapshot: routedThrough(["host-here", "self"]) });
        return (
          answerPaneRead(url, AGENT_ID, { thisComputer: THIS_COMPUTER }) ??
          SAYING_NOTHING
        );
      }),
      redraw: () => undefined,
    });
    await model.load();
    const afterLoad = requests.length;

    expect(
      await model.setDesktopEgressRoute("slack", ["host-here", "self"]),
    ).toBe(false);
    expect(requests.slice(afterLoad)).toEqual([ROUTES.deviceGrants]);
    expect(model.writeError?.message).toBe("could not be read");

    isRefused = false;
    const afterRefusal = requests.length;
    expect(
      await model.setDesktopEgressRoute("slack", ["host-here", "self"]),
    ).toBe(true);
    expect(requests.slice(afterRefusal)).toEqual([
      ROUTES.deviceGrants,
      ROUTES.routeAgreement,
      ROUTES.route,
    ]);
  });

  it("sends the route alone for a machine whose policy holds the grants", async () => {
    const { model, requests } = makeOwnModel(
      () => okWith({ snapshot: routedThrough(["host-here", "self"]) }),
      undefined,
      { computerGrants: null },
    );
    await model.load();
    const afterLoad = requests.length;

    await model.setDesktopEgressRoute("slack", ["host-here", "self"]);

    expect(urlsOf(requests.slice(afterLoad))).toEqual([ROUTES.route]);
  });

  it("reads this computer's grants once the machine has come to leave them to each computer", async () => {
    const DOORWAY = `/ui/api/passthrough/machine/${AGENT_ID}/doorway/v1`;
    // The pane opens on a machine that runs no doorway, whose policy holds what this computer shares.
    let isPastTheStep = false;
    const requests: string[] = [];
    const model = new PermissionsModel(AGENT_ID, {
      platform: platformOverFetch(async (url) => {
        requests.push(url);
        if (isMachineStatusRequest(url))
          return isPastTheStep
            ? doorwayStatusResponse(["policy.toggle", "policy.route"])
            : noDoorwayResponse();
        // The machine's own snapshot holds nothing of this computer's.
        if (url === `${DOORWAY}/policy/toggle`)
          return forwardedResponse({ snapshot: REMOTE });
        if (url === `${DOORWAY}/policy/route`)
          return forwardedResponse({
            snapshot: routedThrough(["host-here", "self"]),
          });
        if (url === ROUTES.toggle)
          return jsonResponse(
            {
              code: "OPERATION_OWNED_BY_MACHINE",
              error: "The machine keeps its own.",
              detail: null,
            },
            409,
          );
        if (url === ROUTES.routeAgreement)
          return jsonResponse({
            snapshot: null,
            own_permissions: [sharing(NOTES_PATH)],
          });
        if (url === ROUTES.snapshot)
          return jsonResponse(
            machineSnapshot({
              ...REMOTE,
              own_permissions: [sharing(NOTES_PATH)],
            }),
          );
        const read = answerPaneRead(url, AGENT_ID, {
          thisComputer: THIS_COMPUTER,
          computerGrants: isPastTheStep ? [sharing(NOTES_PATH)] : null,
        });
        return jsonResponse(read?.body ?? {}, read?.status ?? 200);
      }),
      redraw: () => undefined,
    });
    await model.load();
    expect(sharedPaths(model)).toEqual([NOTES_PATH]);

    isPastTheStep = true;
    const afterLoad = requests.length;
    await model.toggleConnector("slack-api", "", "slack-chat-read", true);

    // The backend sends the page to the machine, whose answer has this computer asked for its own grants.
    expect(requests.slice(afterLoad)).toEqual([
      ROUTES.toggle,
      `${DOORWAY}/status`,
      `${DOORWAY}/policy/toggle`,
      ROUTES.deviceGrants,
    ]);
    expect(sharedPaths(model)).toEqual([NOTES_PATH]);
    expect(model.writeError).toBeNull();
    expect(model.refreshError).toBeNull();

    // A route through this computer then has this computer agree first.
    const afterSwitch = requests.length;
    expect(
      await model.setDesktopEgressRoute("slack", ["host-here", "self"]),
    ).toBe(true);
    expect(requests.slice(afterSwitch)).toEqual([
      ROUTES.routeAgreement,
      `${DOORWAY}/policy/route`,
    ]);
  });
});
