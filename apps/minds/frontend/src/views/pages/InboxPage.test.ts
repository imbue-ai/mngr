import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, getAppContext, registerAppContext } from "../../app-context";
import { createEmptyStores } from "../../models/boot";
import { InboxModel } from "../../models/inbox";
import { inboxBackend, machineRoute, slackRequest } from "../../models/inbox.testing";
import type { InboxWorld, SentRequest } from "../../models/inbox.testing";
import { forgetWarmedRequestDetails } from "../../models/requestDetailPrefetch";
import type { PlatformAdapter } from "../../platform/adapter";
import type { PermissionRequest } from "../../platform/machine/operations";
import { jsonResponse, settle } from "../../testing";
import { ShellState } from "../shell/shell-state";
import { ErrorNotice } from "../components/ErrorDisplay";
import { PredefinedPermissionDetailView } from "./inbox/PredefinedPermissionDetail";
import { InboxPage } from "./InboxPage";
import type { AnyVnode } from "../../testing";
import { allText, attrsOf, byId, collectVnodes, renderDeep } from "../../testing";

// The page builds its own model, over the adapter it finds as the running app's.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../platform/current", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

// Latchkey requests are filed by the workspace's system-services sibling, so a
// request's own agent_id is NEVER the workspace id. Fixtures keep them distinct
// so nothing here can pass by comparing an id space that does not occur live.
const WORKSPACE_ID = "agent-ab12";
const FILING_SIBLING_ID = "agent-sibling-ab12";
const OTHER_WORKSPACE_ID = "agent-cd34";

const REQUEST_A = slackRequest({ workspace_id: WORKSPACE_ID, agent_id: FILING_SIBLING_ID });
// Another workspace's request, for another service, so neither its machine's
// name nor its service's can be on screen by coincidence.
const REQUEST_B = slackRequest({
  request_id: "evt-b",
  workspace_id: OTHER_WORKSPACE_ID,
  workspace_name: "beta",
  workspace_accent: "#654321",
  agent_id: "agent-sibling-cd34",
  payload: { scope: "aws-api", permissions: ["aws-s3"] },
});

afterEach(() => {
  clearAppContextForTests();
  forgetWarmedRequestDetails();
  running.platform = null;
  vi.restoreAllMocks();
});

interface Harness {
  shell: ShellState;
  /** What the backend holds; a test changes it to change what is answered next. */
  world: InboxWorld;
  render: () => AnyVnode;
  sent: SentRequest[];
  /** The verdicts handed to the displayed workspace's page. */
  relayed: [string, string][];
  closeCount: () => number;
  /** The platform's first read of the pending requests has ended. */
  markPendingRead: () => void;
  remove: () => void;
}

interface MountOptions {
  displayed?: string | null;
  isListDown?: boolean;
  /** The pending list never answers. */
  isListHeld?: boolean;
  /** The workspace of each pending request the requests store already knows. */
  workspaceIdByKnownRequestId?: Record<string, string>;
  /** The ?workspace the route carries: the workspace the popup floats over. */
  openedOverWorkspaceId?: string;
  /** Nothing has read the pending requests yet, as on a platform whose page reads the machines itself and has not. */
  isPendingUnread?: boolean;
}

/** Mount the popup page over a backend that holds `requests` and a real
 * ShellState, and hand back a renderer that calls view() directly (no DOM),
 * the idiom the other view suites use. `selected` is the ?selected the route
 * carries. */
async function mountPopup(
  requests: PermissionRequest[],
  selected: string | null,
  options: MountOptions = {},
): Promise<Harness> {
  const world: InboxWorld = { requests };
  const { platform, sent } = inboxBackend(world, (request) => {
    if (request.path !== "/ui/api/requests") return null;
    if (options.isListHeld === true) return new Promise<Response>(() => undefined);
    return options.isListDown === true ? jsonResponse({ error: "boom" }, 503) : null;
  });
  let isPendingRead = options.isPendingUnread !== true;
  running.platform = {
    ...platform,
    machine: {
      ...platform.machine,
      requests: { ...platform.machine.requests, hasReadPending: () => isPendingRead },
    },
  };
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  const routeParams: Record<string, string | undefined> = {
    selected: selected ?? undefined,
    workspace: options.openedOverWorkspaceId,
  };
  vi.spyOn(m.route, "param").mockImplementation(((name: string) => routeParams[name]) as typeof m.route.param);

  const stores = createEmptyStores();
  const known = options.workspaceIdByKnownRequestId;
  if (known !== undefined) {
    stores.requests.applyRequestsMessage({
      count: Object.keys(known).length,
      request_ids: Object.keys(known),
      workspace_agent_ids: Object.values(known),
      workspace_agent_id_by_request_id: known,
    });
    // The store reads each request ahead of time; set aside here, so the reads
    // counted are the page's own.
    await settle();
    forgetWarmedRequestDetails();
    sent.length = 0;
  }
  const shell = new ShellState(stores);
  shell.displayedWorkspaceAnyId = options.displayed === undefined ? WORKSPACE_ID : options.displayed;
  const relayed: [string, string][] = [];
  shell.registerPermissionResolvedSender((requestId, verdict) => relayed.push([requestId, verdict]));
  let closeCount = 0;
  vi.spyOn(shell, "closeAppOverlay").mockImplementation(() => {
    closeCount += 1;
    return true;
  });
  registerAppContext({ stores, shell });

  const instance = (InboxPage as () => m.Component)();
  const vnode = m(instance, {} as m.Attributes) as m.Vnode;
  (instance.oninit as unknown as (v: m.Vnode) => void).call(instance, vnode);
  await settle();
  await settle();

  const render = (): AnyVnode =>
    (instance.view as unknown as (v: m.Vnode) => m.Vnode).call(instance, vnode) as unknown as AnyVnode;
  return {
    shell,
    world,
    render,
    sent,
    relayed,
    closeCount: () => closeCount,
    markPendingRead: () => {
      isPendingRead = true;
    },
    remove: () => (instance.onremove as unknown as () => void).call(instance),
  };
}

/** The reads of single requests, in the order they were sent. */
function requestReads(sent: readonly SentRequest[]): string[] {
  return sent
    .filter((request) => request.method === "GET" && /\/machine\/requests\/[^/]+$/.test(request.path))
    .map((request) => request.path);
}

/** The model behind the one grant dialog on screen. */
function dialogModel(root: AnyVnode): InboxModel {
  const dialog = collectVnodes(root).find((vnode) => vnode.tag === PredefinedPermissionDetailView);
  if (dialog === undefined) throw new Error("no grant dialog is on screen");
  return attrsOf(dialog).model as InboxModel;
}

describe("the request popup's body", () => {
  it("heads the dialog with the machine the request came from", async () => {
    const { render } = await mountPopup([REQUEST_A], "evt-a");
    const root = render();
    const text = allText(root);
    expect(text).toContain("Permission request");
    expect(text).toContain("for");
    expect(text).toContain("alpha");
    const dot = collectVnodes(root).find((vnode) => String(attrsOf(vnode).style ?? "").includes("#123456"));
    expect(dot, "the eyebrow carries the machine's accent dot").toBeDefined();
  });

  it("drops the 'for <machine>' half while no card matches the selection", async () => {
    const { render } = await mountPopup([], null);
    expect(allText(render())).toContain("Permission request");
    expect(allText(render())).not.toContain("alpha");
  });

  it("shows one request's grant dialog, and no list of the others", async () => {
    // Popup-only review: the second pending request is not on screen anywhere,
    // so there is nothing to pick from -- only the one being reviewed.
    const { render } = await mountPopup([REQUEST_A, REQUEST_B], "evt-a");
    const root = render();
    const dialogs = collectVnodes(root).filter((vnode) => vnode.tag === PredefinedPermissionDetailView);
    expect(dialogs).toHaveLength(1);
    expect(allText(renderDeep(root))).toContain("Slack");
    expect(allText(renderDeep(root))).not.toContain("beta");
    expect(allText(renderDeep(root))).not.toContain("AWS");
  });

  it("shows a list that would not load as still trying, with Report a bug as the way out", async () => {
    // The model asks again on its own timer, so nothing has failed yet; the
    // list may never come back, so the notice still ends in something to press.
    const { render, remove } = await mountPopup([], null, { isListDown: true });
    const root = render();

    const notice = collectVnodes(root).find((vnode) => vnode.tag === ErrorNotice);
    if (notice === undefined) throw new Error("no error notice");
    expect(attrsOf(notice).error).toEqual({ message: "Imbue Studio couldn't load your requests.", details: "" });
    expect(attrsOf(notice).isBugReportOffered).not.toBe(false);
    expect(attrsOf(notice).isRetrying).toBe(true);
    expect(allText(renderDeep(root))).toContain("Still trying");
    expect(allText(root)).not.toContain("You're all caught up");
    remove();
  });

  it("says the queue is empty rather than showing a blank card", async () => {
    const { render } = await mountPopup([], null);
    expect(allText(render())).toContain("You're all caught up — no pending requests.");
    expect(byId(render(), "request-popup-loading")).toBeUndefined();
  });

  it("shows its spinner, and not an empty queue, until the pending requests have been read", async () => {
    const { render, markPendingRead } = await mountPopup([], null, { isPendingUnread: true });

    const unread = render();
    markPendingRead();
    const read = render();

    expect(byId(unread, "request-popup-loading")).toBeDefined();
    expect(allText(unread)).not.toContain("You're all caught up");
    expect(byId(read, "request-popup-loading")).toBeUndefined();
    expect(allText(read)).toContain("You're all caught up — no pending requests.");
  });

  it("opens on the first pending request once they are read, having said nothing of an empty queue meanwhile", async () => {
    const { world, render, markPendingRead } = await mountPopup([], null, { isPendingUnread: true });
    const { requests } = getAppContext().stores;
    const textWhileUnread = allText(render());

    // The first read of the machines found a request.
    world.requests = [REQUEST_A];
    requests.applyRequestsMessage(
      {
        count: 1,
        request_ids: ["evt-a"],
        workspace_agent_ids: [WORKSPACE_ID],
        workspace_agent_id_by_request_id: { "evt-a": WORKSPACE_ID },
      },
      [],
      [WORKSPACE_ID],
    );
    markPendingRead();
    render();
    await settle();
    await settle();

    expect(textWhileUnread).not.toContain("You're all caught up");
    expect(dialogModel(render()).selectedId).toBe("evt-a");
    expect(allText(render())).not.toContain("You're all caught up");
  });

  it("keeps saying that a list would not load while the pending requests are unread, with no spinner beside it", async () => {
    const { render, remove } = await mountPopup([], null, { isListDown: true, isPendingUnread: true });

    const root = render();

    expect(collectVnodes(root).some((v) => v.tag === ErrorNotice)).toBe(true);
    expect(byId(root, "request-popup-loading")).toBeUndefined();
    remove();
  });

  // The popup opens only when the user asks for it -- the in-chat card's
  // "Review & respond" button or a Waiting-on-you row -- so it offers nothing
  // that would make it open by itself: no "open this automatically" control,
  // and no preference behind one. Re-adding either fails here.
  it("offers no way to make the popup open by itself", async () => {
    const { render } = await mountPopup([REQUEST_A], "evt-a");
    const root = render();
    expect(allText(root).toLowerCase()).not.toContain("automatic");
    const model = dialogModel(root);
    const surface = [
      ...Object.keys(model),
      ...Object.getOwnPropertyNames(Object.getPrototypeOf(model)),
    ].map((name) => name.toLowerCase());
    expect(surface.filter((name) => name.includes("autoopen"))).toEqual([]);
  });
});

describe("the request popup's selection", () => {
  it("opens on the request the route named", async () => {
    const { sent } = await mountPopup([REQUEST_A, REQUEST_B], "evt-b");
    expect(requestReads(sent)).toEqual([machineRoute(OTHER_WORKSPACE_ID, "requests/evt-b")]);
  });

  it("falls back to the head of the queue when the route named none", async () => {
    const { sent } = await mountPopup([REQUEST_A, REQUEST_B], null);
    expect(requestReads(sent)).toEqual([machineRoute(WORKSPACE_ID, "requests/evt-a")]);
  });

  it("re-selects when a second entry point names another request", async () => {
    // A Waiting-on-you row clicked while the popup is up only changes the
    // query, which preserves this component instance.
    const { render, sent } = await mountPopup([REQUEST_A, REQUEST_B], "evt-a");
    vi.spyOn(m.route, "param").mockImplementation(
      ((name: string) => (name === "selected" ? "evt-b" : undefined)) as typeof m.route.param,
    );

    render();
    await settle();

    expect(requestReads(sent)).toEqual([
      machineRoute(WORKSPACE_ID, "requests/evt-a"),
      machineRoute(OTHER_WORKSPACE_ID, "requests/evt-b"),
    ]);
    expect(allText(render())).toContain("beta");
  });

  it("reads the request from the workspace the requests store names, without waiting for the pending list", async () => {
    const { sent } = await mountPopup([REQUEST_A, REQUEST_B], "evt-b", {
      isListHeld: true,
      workspaceIdByKnownRequestId: { "evt-b": OTHER_WORKSPACE_ID },
    });

    expect(requestReads(sent)).toEqual([machineRoute(OTHER_WORKSPACE_ID, "requests/evt-b")]);
  });

  it("asks the workspace the popup was opened over for a request nothing names as pending", async () => {
    // A chat's card can ask for a request of a machine the feed could not
    // read: only that machine can say whether the request is gone.
    const { sent } = await mountPopup([], "evt-a", { openedOverWorkspaceId: WORKSPACE_ID });

    expect(requestReads(sent)).toEqual([machineRoute(WORKSPACE_ID, "requests/evt-a")]);
  });

  it("stays open on a request whose machine went unread, and closes once the machine answers without it", async () => {
    const { render, closeCount } = await mountPopup([REQUEST_A], "evt-a", {
      workspaceIdByKnownRequestId: { "evt-a": WORKSPACE_ID },
    });
    const { requests } = getAppContext().stores;
    const nonePending = { count: 0, request_ids: [], workspace_agent_ids: [], workspace_agent_id_by_request_id: {} };

    // A feed that reads the machines itself names the ones it read: here none, then the request's own.
    requests.applyRequestsMessage(nonePending, [], []);
    render();
    await settle();
    const closeCountWhileUnread = closeCount();
    requests.applyRequestsMessage(nonePending, [], [WORKSPACE_ID]);
    render();
    await settle();

    expect(closeCountWhileUnread).toBe(0);
    expect(closeCount()).toBe(1);
  });
});

describe("the request popup's resolution relay", () => {
  it("tells the asking workspace the moment its request is approved", async () => {
    const { render, relayed } = await mountPopup([REQUEST_A, REQUEST_B], "evt-a");
    const model = dialogModel(render());

    await model.approve();

    expect(relayed).toEqual([["evt-a", "granted"]]);
  });

  it("says nothing to a workspace that did not ask", async () => {
    // The popup floats over whatever is on screen, so the request being reviewed
    // often belongs to some other machine; its id must not be handed to the
    // workspace that happens to be displayed.
    const { render, relayed } = await mountPopup([REQUEST_A], "evt-a", { displayed: "agent-other" });

    dialogModel(render()).deny();

    expect(relayed).toEqual([]);
  });

  it("dismisses itself through the shell once nothing is left to review", async () => {
    const { render, world, closeCount } = await mountPopup([REQUEST_A], "evt-a");
    const model = dialogModel(render());
    // The queue is empty from the grant on.
    world.requests = [];

    await model.approve();
    await settle();

    expect(closeCount()).toBe(1);
  });
});
