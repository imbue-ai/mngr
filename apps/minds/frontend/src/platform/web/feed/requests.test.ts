// The web feed's pending requests over a fake connector, a fake share
// gateway and a stand-in machine origin: what the feed gives the requests
// store and the notifications store, when it reads, and which requests it
// has read ahead.

import m from "mithril";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { forgetWarmedRequestDetails } from "../../../models/requestDetailPrefetch";
import {
  catalogService,
  machineCatalog,
  machineRequest,
} from "../../machine/fixtures.testing";
import type { MachineCatalog } from "../../machine/operations";
import { OWNER_USER_ID, until } from "../fakeConnector.testing";
import type { FakeMachine } from "../machine/fakeMachine.testing";
import { createPendingRequestsBook } from "../machine/requests";
import { WebWorld, count, polled } from "../world.testing";
import type { Browser } from "../world.testing";
import { REQUESTS_POLL_LIMIT_MS, WORKSPACES_POLL_INTERVAL_MS } from "./feed";
import { createRequestsProducer } from "./requests";

// A store draws the page again when a row moves, and no page is drawn here.
beforeAll(() => {
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
});

// What a request's dialog is drawn from is read ahead and kept for the window.
beforeEach(() => {
  forgetWarmedRequestDetails();
});

const STATUS = "GET /doorway/v1/status";
const REQUESTS = "GET /doorway/v1/requests";
const SNAPSHOT = "GET /doorway/v1/snapshot";
const CATALOG = "GET /doorway/v1/catalog";

interface Scene {
  world: WebWorld;
  browser: Browser;
  workspaceId: string;
  machine: FakeMachine;
}

/** A browser that created a workspace whose machine is a stand-in, with the
 * feed not started yet. */
async function scene(): Promise<Scene> {
  const world = new WebWorld();
  const browser = world.openBrowser();
  await browser.openAccount();
  const { workspaceId, machine } =
    await world.createWorkspaceWithMachine(browser);
  machine.catalog = machineCatalog([catalogService()]);
  return { world, browser, workspaceId, machine };
}

type Workspace = Awaited<ReturnType<WebWorld["createWorkspaceWithMachine"]>>;

/** A browser that created two workspaces, each with a stand-in machine of
 * its own that holds the catalog, with the feed not started yet. */
async function sceneOfTwo(): Promise<{
  world: WebWorld;
  browser: Browser;
  alpha: Workspace;
  beta: Workspace;
}> {
  const world = new WebWorld();
  const browser = world.openBrowser();
  await browser.openAccount();
  const alpha = await world.createWorkspaceWithMachine(browser, "Alpha");
  const beta = await world.createWorkspaceWithMachine(browser, "Beta");
  for (const { machine } of [alpha, beta])
    machine.catalog = machineCatalog([catalogService()]);
  return { world, browser, alpha, beta };
}

/** Each frame the notifications store was given, as whether it restated
 * what was waiting and how many requests it held. */
function framesOf(browser: Browser): [boolean | undefined, number][] {
  return browser.notificationFrames.map((frame) => [
    frame.is_snapshot,
    frame.unresolved_count,
  ]);
}

describe("the pending requests the feed gives the stores", () => {
  it("are the count, the ids and each id's workspace, read from the workspace's machine", async () => {
    const { browser, workspaceId, machine } = await scene();
    machine.pending = [
      machineRequest({
        request_id: "req-old",
        created_at: "2026-11-25T09:00:00.000Z",
      }),
      machineRequest({
        request_id: "req-new",
        created_at: "2026-11-25T11:00:00.000Z",
      }),
    ];
    browser.startFeed();

    await polled(browser);

    expect(browser.stores.requests.requestIds).toEqual(["req-new", "req-old"]);
    expect(browser.stores.requests.hasPendingForWorkspace(workspaceId)).toBe(
      true,
    );
    expect(browser.stores.requests.workspaceIdOf("req-old")).toBe(workspaceId);
    expect(browser.stores.requests.workspaceIdOf("req-gone")).toBeNull();
  });

  it("are one notification for each pending request, and nothing else", async () => {
    const { browser, workspaceId, machine } = await scene();
    machine.pending = [
      machineRequest(),
      machineRequest({
        request_id: "req-files",
        kind: "file-sharing",
        payload: { path: "/home/me/notes", access: "READ" },
        rationale: "",
        created_at: "2026-11-25T10:00:00.000Z",
        devices: "*",
      }),
    ];
    // A verdict the machine keeps is no notification.
    machine.resolved = [
      {
        request_id: "req-done",
        agent_id: "agent-chat",
        kind: "predefined",
        verdict: "GRANTED",
        resolved_at: "2026-11-25T08:00:00Z",
      },
    ];
    browser.startFeed();

    await polled(browser);

    expect(browser.stores.notifications.unresolvedCount).toBe(2);
    expect(browser.stores.notifications.entries).toEqual([
      {
        id: "req-1",
        kind: "permission_request",
        created_at: "2026-11-25T11:00:00.000Z",
        is_resolved: false,
        outcome: null,
        title: "Slack",
        body: "I need to read the channel.",
        request_id: "req-1",
        chat_agent_id: "",
        workspace_agent_id: workspaceId,
        workspace_name: "Alpha",
        workspace_accent: "#0b292b",
        service_name: "slack",
      },
      {
        id: "req-files",
        kind: "permission_request",
        created_at: "2026-11-25T10:00:00.000Z",
        is_resolved: false,
        outcome: null,
        title: "Local files",
        body: "",
        request_id: "req-files",
        chat_agent_id: "",
        workspace_agent_id: workspaceId,
        workspace_name: "Alpha",
        workspace_accent: "#0b292b",
        service_name: "",
      },
    ]);
  });

  it("title a request to run commands on a computer by no computer of the tab's own", async () => {
    const { browser, machine } = await scene();
    machine.pending = [
      machineRequest({
        request_id: "req-commands",
        kind: "remote-execution",
        payload: { device_id: "host-3f9c" },
      }),
    ];
    browser.startFeed();

    await polled(browser);

    expect(
      browser.stores.notifications.entries.map((entry) => entry.title),
    ).toEqual(["One of your computers"]);
  });

  it("restate what was already waiting without flashing it, and announce a request that arrives later", async () => {
    const { browser, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);
    machine.pending = [
      machineRequest(),
      machineRequest({
        request_id: "req-2",
        created_at: "2026-11-25T12:00:00.000Z",
      }),
    ];

    await polled(browser);

    expect(framesOf(browser)).toEqual([
      [true, 1],
      [false, 2],
    ]);
  });

  it("restate what was waiting in every frame given before the first read of the machines was", async () => {
    const { browser, workspaceId, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    // The page names the workspace it shows before any machine has answered.
    browser.platform.feed.setClientState(
      `/workspace/${workspaceId}`,
      workspaceId,
      OWNER_USER_ID,
    );

    await polled(browser);

    expect(framesOf(browser)).toEqual([
      [true, 0],
      [true, 1],
    ]);
  });

  it("restate what one machine held when another had answered first with nothing pending", async () => {
    const { browser, beta: holding } = await sceneOfTwo();
    holding.machine.pending = [machineRequest()];
    const release = holding.machine.holdOperation("/doorway/v1/requests");
    browser.startFeed();
    await until(() => browser.notificationFrames.length === 1);

    release();
    await until(() => browser.notificationFrames.length === 2);

    expect(framesOf(browser)).toEqual([
      [true, 0],
      [true, 1],
    ]);
  });

  it("restate what a machine held when this browser first became its workspace's owner after the first poll", async () => {
    const { world, browser, machine } = await scene();
    machine.pending = [machineRequest()];
    // No session at the workspace yet, so the first poll reads no machine.
    world.gateway.session = "NONE";
    browser.startFeed();

    await world.clock.advance(1000);
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(world.gateway.framesOpened).toHaveLength(1);
    expect(framesOf(browser)).toEqual([
      [true, 0],
      [true, 1],
    ]);
  });

  it("restate what a machine holds when it answers again after the tab held none of its requests", async () => {
    const { browser, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);
    machine.isClosed = true;
    await polled(browser);
    await polled(browser);
    machine.isClosed = false;

    await polled(browser);

    expect(framesOf(browser)).toEqual([
      [true, 1],
      [true, 0],
      [true, 1],
    ]);
  });

  it("restate what one machine held ahead of the request another one announces in the same frame", async () => {
    const { browser, alpha: known, beta: late } = await sceneOfTwo();
    // Both machines' requests wait on a catalog, so one frame holds both.
    const releases = [known, late].map(({ machine }) =>
      machine.holdOperation("/doorway/v1/catalog"),
    );
    late.machine.pending = [machineRequest({ request_id: "req-waiting" })];
    late.machine.isClosed = true;
    browser.startFeed();
    await polled(browser);
    known.machine.pending = [machineRequest({ request_id: "req-news" })];
    late.machine.isClosed = false;

    const secondPoll = polled(browser);
    await until(
      () =>
        known.machine.lines().includes(CATALOG) &&
        late.machine.lines().includes(CATALOG),
    );
    for (const release of releases) release();
    await secondPoll;

    const firstFrameWith = (requestId: string) =>
      browser.notificationFrames.find((frame) =>
        frame.entries.some((entry) => entry.id === requestId),
      );
    expect(firstFrameWith("req-waiting")?.is_snapshot).toBe(true);
    expect(firstFrameWith("req-news")?.is_snapshot).toBe(false);
    expect(browser.stores.requests.requestIds).toHaveLength(2);
  });

  it("give the stores nothing again while nothing changed", async () => {
    const { browser, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);

    await polled(browser);
    await polled(browser);

    expect(browser.notificationFrames).toHaveLength(1);
  });
});

describe("when the feed reads the pending requests", () => {
  it("reads a machine once for each poll, and its status and its catalog once", async () => {
    const { browser, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);
    const readBefore = count(machine.lines(), REQUESTS);

    await polled(browser);

    expect(count(machine.lines(), REQUESTS)).toBe(readBefore + 1);
    expect(count(machine.lines(), STATUS)).toBe(1);
    expect(count(machine.lines(), CATALOG)).toBe(1);
  });

  it("reads nothing while the page is hidden, and at once when it becomes visible", async () => {
    const { world, browser, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    machine.pending = [machineRequest()];

    browser.setVisible(false);
    // A poll asks the connector first, and a machine only once it has
    // answered: the connector's requests are counted as they are asked.
    const askedBefore = world.connector.lines().length;
    await world.clock.advance(4 * WORKSPACES_POLL_INTERVAL_MS);
    const askedWhileHidden = world.connector.lines().length - askedBefore;
    const heldWhileHidden = [...browser.stores.requests.requestIds];
    browser.setVisible(true);
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(askedWhileHidden).toBe(0);
    expect(heldWhileHidden).toEqual([]);
    expect(browser.stores.requests.requestIds).toEqual(["req-1"]);
  });

  it("reads on the pace of the workspaces' poll while the page is visible", async () => {
    const { world, browser, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    machine.pending = [machineRequest()];

    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(browser.stores.requests.requestIds).toEqual(["req-1"]);
  });

  it("reads one workspace at once when a page asks for a request the stores do not hold", async () => {
    const { browser, workspaceId, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    machine.pending = [machineRequest()];
    const heldBefore = browser.stores.requests.requestIds.length;

    await browser.platform.feed.readPendingRequestsNow?.(workspaceId);

    expect(heldBefore).toBe(0);
    expect(browser.stores.requests.requestIds).toEqual(["req-1"]);
    expect(
      browser.stores.notifications.entries.map((entry) => entry.title),
    ).toEqual(["Slack"]);
  });

  it("reads a workspace anew for a page that asks while a poll's read of it is still unanswered", async () => {
    const { world, browser, workspaceId, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    // The machine answers the poll's read with what it held when the read
    // reached it, and the answer is slow on its way back.
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let isHeld = false;
    machine.onOperation = async (inner) => {
      if (isHeld || inner.path !== "/doorway/v1/requests") return null;
      isHeld = true;
      await held;
      return { status: 200, body: { pending: [], resolved: [] } };
    };
    const readsBefore = count(machine.lines(), REQUESTS);
    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => count(machine.lines(), REQUESTS) === readsBefore + 1);
    machine.pending = [machineRequest()];

    const asked = browser.platform.feed.readPendingRequestsNow?.(workspaceId);
    release();
    await asked;

    expect(browser.stores.requests.requestIds).toEqual(["req-1"]);
    expect(count(machine.lines(), REQUESTS)).toBe(readsBefore + 2);
  });

  it("answers a page that asks for a workspace's requests at a poll's limit, and gives what the machine goes on to answer", async () => {
    const { world, browser, workspaceId, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    machine.pending = [machineRequest()];
    const release = machine.holdOperation("/doorway/v1/requests");
    const readsBefore = count(machine.lines(), REQUESTS);

    const asked = browser.platform.feed.readPendingRequestsNow?.(workspaceId);
    await until(() => count(machine.lines(), REQUESTS) === readsBefore + 1);
    await world.clock.advance(REQUESTS_POLL_LIMIT_MS);
    await asked;
    const heldAtTheLimit = [...browser.stores.requests.requestIds];
    release();
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(heldAtTheLimit).toEqual([]);
    expect(browser.stores.requests.requestIds).toEqual(["req-1"]);
  });

  it("drops a request from the stores as soon as a page recorded its verdict", async () => {
    const { browser, workspaceId, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);

    await browser.platform.machine.requests.resolveKept(workspaceId, {
      request_id: "req-1",
      verdict: "DENIED",
    });

    expect(browser.stores.requests.requestIds).toEqual([]);
    expect(browser.stores.notifications.unresolvedCount).toBe(0);
  });

  it("keeps what a machine last answered for one poll it cannot be read in, and holds none after that", async () => {
    const { browser, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);

    machine.isClosed = true;
    await polled(browser);
    const heldAfterOne = [...browser.stores.requests.requestIds];
    await polled(browser);
    const heldAfterTwo = [...browser.stores.requests.requestIds];
    const lapsedAfterTwo = [...browser.stores.requests.lapsedRequestIds];
    machine.isClosed = false;
    await polled(browser);

    expect(heldAfterOne).toEqual(["req-1"]);
    expect(heldAfterTwo).toEqual([]);
    // Nothing says the request got a verdict: its machine was not read.
    expect(lapsedAfterTwo).toEqual(["req-1"]);
    expect(browser.stores.requests.requestIds).toEqual(["req-1"]);
    expect(browser.stores.requests.lapsedRequestIds).toEqual([]);
  });

  it("holds a request as lapsed no longer once its machine answers again without it", async () => {
    const { browser, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);
    machine.isClosed = true;
    await polled(browser);
    await polled(browser);
    const lapsedWhileUnread = [...browser.stores.requests.lapsedRequestIds];

    machine.pending = [];
    machine.isClosed = false;
    await polled(browser);

    expect(lapsedWhileUnread).toEqual(["req-1"]);
    expect(browser.stores.requests.requestIds).toEqual([]);
    expect(browser.stores.requests.lapsedRequestIds).toEqual([]);
  });

  it("has the page drawn with what a poll read while a machine's requests are still unanswered", async () => {
    const { world, browser, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    const release = machine.holdOperation("/doorway/v1/requests");
    const readsBefore = count(machine.lines(), REQUESTS);
    const drawsBefore = browser.redrawCount;

    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => count(machine.lines(), REQUESTS) === readsBefore + 1);
    const drawsWhileUnanswered = browser.redrawCount - drawsBefore;
    release();
    await polled(browser);

    expect(drawsWhileUnanswered).toBe(1);
  });

  it("reads a machine that does not answer within a poll's limit as unanswered, and gives what it goes on to answer", async () => {
    const { world, browser, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    machine.pending = [machineRequest()];
    const release = machine.holdOperation("/doorway/v1/requests");
    const readsBefore = count(machine.lines(), REQUESTS);
    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => count(machine.lines(), REQUESTS) === readsBefore + 1);
    const connectorLinesBefore = world.connector.lines().length;

    await world.clock.advance(REQUESTS_POLL_LIMIT_MS);
    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => world.connector.lines().length > connectorLinesBefore);
    const heldBeforeTheAnswer = [...browser.stores.requests.requestIds];
    release();
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(heldBeforeTheAnswer).toEqual([]);
    expect(browser.stores.requests.requestIds).toEqual(["req-1"]);
  });

  it("ends a poll at its limit while a machine's catalog is still being read, and gives the request once it is named", async () => {
    const { world, browser, machine } = await scene();
    machine.pending = [machineRequest()];
    const release = machine.holdOperation("/doorway/v1/catalog");
    browser.startFeed();
    await until(() => machine.lines().includes(CATALOG));
    const connectorLinesBefore = world.connector.lines().length;

    await world.clock.advance(REQUESTS_POLL_LIMIT_MS);
    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => world.connector.lines().length > connectorLinesBefore);
    const heldBeforeTheCatalog = [...browser.stores.requests.requestIds];
    release();
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(heldBeforeTheCatalog).toEqual([]);
    expect(
      browser.notificationFrames.map((frame) => [
        frame.is_snapshot,
        frame.entries.map((entry) => entry.title),
      ]),
    ).toEqual([[true, ["Slack"]]]);
  });

  it("gives one machine's requests while another machine's catalog is still being read", async () => {
    const { browser, alpha, beta } = await sceneOfTwo();
    alpha.machine.pending = [machineRequest({ request_id: "req-alpha" })];
    beta.machine.pending = [machineRequest({ request_id: "req-beta" })];
    const release = beta.machine.holdOperation("/doorway/v1/catalog");
    browser.startFeed();

    await until(() => browser.stores.requests.requestIds.length === 1);
    const heldBeforeTheCatalog = [...browser.stores.requests.requestIds];
    const framesBeforeTheCatalog = framesOf(browser);
    release();
    await until(() => browser.stores.requests.requestIds.length === 2);

    expect(heldBeforeTheCatalog).toEqual(["req-alpha"]);
    expect(framesBeforeTheCatalog).toEqual([[true, 1]]);
    // What the second machine held when it was first read is restated too.
    expect(framesOf(browser)).toEqual([
      [true, 1],
      [true, 2],
    ]);
  });

  it("gives a request no name but the catalog's when the page comes to show another workspace while the catalog is read", async () => {
    const { world, browser, workspaceId, machine } = await scene();
    browser.startFeed();
    await polled(browser);
    machine.pending = [machineRequest()];
    const release = machine.holdOperation("/doorway/v1/catalog");
    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => machine.lines().includes(CATALOG));

    browser.platform.feed.setClientState(
      `/workspace/${workspaceId}`,
      workspaceId,
      OWNER_USER_ID,
    );
    const heldBeforeTheCatalog = [...browser.stores.requests.requestIds];
    release();
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(heldBeforeTheCatalog).toEqual([]);
    expect(
      browser.notificationFrames.flatMap((frame) =>
        frame.entries.map((entry) => entry.title),
      ),
    ).toEqual(["Slack"]);
  });

  it("asks again for a catalog that could not be read, and names the request by it once it is", async () => {
    const { browser, machine } = await scene();
    machine.pending = [machineRequest()];
    let isCatalogRefused = true;
    machine.onOperation = (inner) =>
      inner.path === "/doorway/v1/catalog" && isCatalogRefused
        ? {
            status: 500,
            body: {
              code: "INTERNAL_ERROR",
              error: "No catalog.",
              detail: null,
            },
          }
        : null;
    browser.startFeed();
    await polled(browser);
    const titlesWithoutTheCatalog = browser.stores.notifications.entries.map(
      (entry) => entry.title,
    );
    isCatalogRefused = false;

    await polled(browser);

    expect(titlesWithoutTheCatalog).toEqual(["slack-api"]);
    expect(
      browser.stores.notifications.entries.map((entry) => entry.title),
    ).toEqual(["Slack"]);
  });

  it("asks nothing of a workspace whose share gateway names no machine origin", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const machine = world.connector.addMachine("alpha");
    world.connector.writeRecord(machine.agent_id, { device_label: "web" });
    const readRequests = vi.spyOn(
      browser.platform.machine.requests,
      "listKept",
    );
    browser.startFeed();

    await polled(browser);

    // The gateway answers this browser as the workspace's owner, and the feed
    // still starts no read of its requests, which the sender would refuse
    // before it sent anything.
    expect(world.gateway.session).toBe("OWNER");
    expect(readRequests).not.toHaveBeenCalled();
    expect(browser.stores.requests.requestIds).toEqual([]);
  });

  it("asks a machine whose doorway does not name the requests for its status alone", async () => {
    const { browser, machine } = await scene();
    machine.operations = ["snapshot", "catalog"];
    machine.pending = [machineRequest()];
    browser.startFeed();

    await polled(browser);
    await polled(browser);

    // The status is kept, so the polls after the first ask nothing at all.
    expect(machine.lines()).toEqual([STATUS]);
    expect(browser.stores.requests.requestIds).toEqual([]);
  });
});

describe("whether the pending requests have been read", () => {
  it("is not so before a first poll has read the machines, whatever is given meanwhile, and is so once one has", async () => {
    const { browser, workspaceId, machine } = await scene();
    const release = machine.holdOperation("/doorway/v1/requests");
    browser.startFeed();
    // The page names the workspace it shows, which gives the stores a frame
    // before any machine has answered.
    browser.platform.feed.setClientState(
      `/workspace/${workspaceId}`,
      workspaceId,
      OWNER_USER_ID,
    );
    await until(() => count(machine.lines(), REQUESTS) === 1);
    const framesWhileUnread = browser.notificationFrames.length;
    const isReadWhileUnread =
      browser.platform.machine.requests.hasReadPending();
    const drawsWhileUnread = browser.redrawCount;

    release();
    await polled(browser);

    expect(framesWhileUnread).toBe(1);
    expect(isReadWhileUnread).toBe(false);
    expect(browser.platform.machine.requests.hasReadPending()).toBe(true);
    // The page is drawn again, so one that waited says what was found.
    expect(browser.redrawCount).toBeGreaterThan(drawsWhileUnread);
  });

  it("is so for an account with no workspace to read", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    const isReadAtStart = browser.platform.machine.requests.hasReadPending();

    await polled(browser);

    expect(isReadAtStart).toBe(false);
    expect(browser.platform.machine.requests.hasReadPending()).toBe(true);
  });

  it("is not so while a request the first poll found still awaits its name, and is so once that request is given", async () => {
    const { world, browser, machine } = await scene();
    machine.pending = [machineRequest()];
    const release = machine.holdOperation("/doorway/v1/catalog");
    browser.startFeed();
    await until(() => machine.lines().includes(CATALOG));
    const connectorLinesBefore = world.connector.lines().length;

    // The poll ends at its limit, and the next one begins.
    await world.clock.advance(REQUESTS_POLL_LIMIT_MS);
    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS);
    await until(() => world.connector.lines().length > connectorLinesBefore);
    const isReadBeforeTheCatalog =
      browser.platform.machine.requests.hasReadPending();
    release();
    await until(() => browser.stores.requests.requestIds.length === 1);

    expect(isReadBeforeTheCatalog).toBe(false);
    expect(browser.platform.machine.requests.hasReadPending()).toBe(true);
  });
});

describe("the producer's read of the catalogs that name the requests", () => {
  it("leaves a request out of the frames while its catalog is read, and no other machine's with it", async () => {
    const book = createPendingRequestsBook();
    const answerCatalogOf = new Map<string, () => void>();
    const producer = createRequestsProducer({
      book,
      read: () => Promise.resolve(true),
      workspaceOf: () => ({ name: "Alpha", accent: "#0b292b" }),
      catalogOf: (workspaceId) =>
        new Promise((resolve) => {
          answerCatalogOf.set(workspaceId, () =>
            resolve(machineCatalog([catalogService()])),
          );
        }),
    });
    let titledCount = 0;
    producer.onTitled(() => {
      titledCount += 1;
    });
    const framed = (): [string[], readonly string[]] => {
      const frames = producer.frames();
      return [
        frames.notifications.entries.map((entry) => entry.id),
        frames.machineIdsAwaitingNames,
      ];
    };
    book.noteAnswer("agent-first", {
      pending: [machineRequest({ request_id: "req-first" })],
      resolved: [],
    });
    const firstRead = producer.readTitles(["agent-first"]);
    book.noteAnswer("agent-second", {
      pending: [machineRequest({ request_id: "req-second" })],
      resolved: [],
    });
    const everyRead = producer.readTitles();
    const framedBeforeAnyCatalog = framed();

    answerCatalogOf.get("agent-first")?.();
    await firstRead;
    const framedWithOneCatalogUnread = framed();
    const titledCountWithOneCatalogUnread = titledCount;
    answerCatalogOf.get("agent-second")?.();
    await everyRead;

    expect(framedBeforeAnyCatalog).toEqual([
      [],
      ["agent-first", "agent-second"],
    ]);
    expect(framedWithOneCatalogUnread).toEqual([
      ["req-first"],
      ["agent-second"],
    ]);
    expect(titledCountWithOneCatalogUnread).toBe(1);
    expect(framed()[1]).toEqual([]);
    expect(titledCount).toBe(2);
    expect(
      producer.frames().notifications.entries.map((entry) => entry.title),
    ).toEqual(["Slack", "Slack"]);
  });

  it("keeps a request in the frames under the name it has while a catalog that could not be read is read again", async () => {
    const book = createPendingRequestsBook();
    const catalogReads: ((catalog: MachineCatalog | null) => void)[] = [];
    const producer = createRequestsProducer({
      book,
      read: () => Promise.resolve(true),
      workspaceOf: () => ({ name: "Alpha", accent: "#0b292b" }),
      catalogOf: () =>
        new Promise((resolve) => {
          catalogReads.push(resolve);
        }),
    });
    const titles = (): string[] =>
      producer.frames().notifications.entries.map((entry) => entry.title);
    book.noteAnswer("agent-first", {
      pending: [machineRequest({ request_id: "req-first" })],
      resolved: [],
    });

    const firstRead = producer.readTitles();
    catalogReads[0](null);
    await firstRead;
    const titlesAfterTheReadThatFailed = titles();
    const secondRead = producer.readTitles();
    const titlesWhileReadAgain = titles();
    catalogReads[1](machineCatalog([catalogService()]));
    await secondRead;

    expect(titlesAfterTheReadThatFailed).toEqual(["slack-api"]);
    expect(titlesWhileReadAgain).toEqual(["slack-api"]);
    expect(titles()).toEqual(["Slack"]);
    expect(catalogReads).toHaveLength(2);
  });
});

describe("the requests the feed has read ahead", () => {
  it("are none while the page shows no workspace, and those of the workspace it comes to show", async () => {
    const { browser, workspaceId, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    await polled(browser);
    // The dialog of a request is drawn from the machine's snapshot.
    const snapshotsBefore = count(machine.lines(), SNAPSHOT);

    browser.platform.feed.setClientState(
      `/workspace/${workspaceId}`,
      workspaceId,
      OWNER_USER_ID,
    );
    await until(() => count(machine.lines(), SNAPSHOT) === 1);

    expect(snapshotsBefore).toBe(0);
    expect(count(machine.lines(), SNAPSHOT)).toBe(1);
  });

  it("are those of the workspace the page shows alone, of two workspaces that each hold a request", async () => {
    const { browser, alpha, beta } = await sceneOfTwo();
    alpha.machine.pending = [machineRequest({ request_id: "req-alpha" })];
    beta.machine.pending = [machineRequest({ request_id: "req-beta" })];
    browser.startFeed();
    await polled(browser);

    browser.platform.feed.setClientState(
      `/workspace/${alpha.workspaceId}`,
      alpha.workspaceId,
      OWNER_USER_ID,
    );
    await until(() => count(alpha.machine.lines(), SNAPSHOT) === 1);
    await polled(browser);
    const readOfTheOtherWorkspace = count(beta.machine.lines(), SNAPSHOT);
    browser.platform.feed.setClientState(
      `/workspace/${beta.workspaceId}`,
      beta.workspaceId,
      OWNER_USER_ID,
    );
    await until(() => count(beta.machine.lines(), SNAPSHOT) === 1);

    expect(browser.stores.requests.requestIds).toHaveLength(2);
    expect(readOfTheOtherWorkspace).toBe(0);
  });

  it("are read once for a workspace the page goes on showing", async () => {
    const { browser, workspaceId, machine } = await scene();
    machine.pending = [machineRequest()];
    browser.startFeed();
    browser.platform.feed.setClientState(
      `/workspace/${workspaceId}`,
      workspaceId,
      OWNER_USER_ID,
    );
    await polled(browser);
    await until(() => count(machine.lines(), SNAPSHOT) === 1);

    await polled(browser);
    browser.platform.feed.setClientState(
      `/workspace/${workspaceId}/settings`,
      workspaceId,
      OWNER_USER_ID,
    );
    await polled(browser);

    expect(count(machine.lines(), SNAPSHOT)).toBe(1);
  });
});
