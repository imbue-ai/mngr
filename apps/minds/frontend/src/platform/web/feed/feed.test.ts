// The web's state feed over a fake connector and a fake share gateway: the
// frames it hands the stores, when it reads, and what it calls for.

import m from "mithril";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { operationEnd } from "../../lifecycle/operation";
import {
  machineUpdate,
  machineUpdateRun,
} from "../../machine/fixtures.testing";
import { OWNER_EMAIL, OWNER_USER_ID, until } from "../fakeConnector.testing";
import { READY_POLL_INTERVAL_MS } from "../lifecycle/context";
import { begun } from "../lifecycle/fakes.testing";
import { WebWorld, count, feedOf, polled } from "../world.testing";
import { HANDOFF_ASK_INTERVAL_MS, HANDOFF_LIMIT_MS } from "../workspace/reach";
import { UPDATE_FACTS_INTERVAL_MS, WORKSPACES_POLL_INTERVAL_MS } from "./feed";

const LIST_MACHINES = "GET /workspaces";
const LIST_SETTINGS = "GET /sync/documents/settings";

// A store draws the page again when a row moves, and no page is drawn here.
beforeAll(() => {
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
});

/** A workspace of the account's own that a client has written the record of. */
function addWorkspace(world: WebWorld, name: string): string {
  const machine = world.connector.addMachine(name);
  world.connector.writeRecord(machine.agent_id, { device_label: "web" });
  return machine.agent_id;
}

describe("the accounts and the providers", () => {
  it("are the one account the browser session is for, with Imbue Cloud under it", async () => {
    const world = new WebWorld();
    addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    expect(browser.stores.accounts.accounts).toEqual([
      {
        user_id: OWNER_USER_ID,
        email: OWNER_EMAIL,
        display_name: "",
        profile_picture_url: "",
        workspace_count: 1,
      },
    ]);
    expect(browser.stores.accounts.hasAccounts).toBe(true);
    expect(browser.stores.accounts.signedOutAccounts).toEqual([]);
    const [section] = browser.stores.providers.accounts;
    expect(section).toMatchObject({
      user_id: OWNER_USER_ID,
      state: "SIGNED_IN",
      imbue_cloud: { backend: "imbue_cloud", status: "OK" },
      connections: [],
    });
    expect(browser.stores.providers.deviceProviders).toEqual([]);
  });

  it("carry the account's new name and picture as soon as its profile is changed, without waiting for the next poll", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const sessionReads = count(world.connector.lines(), "GET /accounts/api/me");
    const picture = new Blob([new Uint8Array([0xff, 0xd8, 0xff])], { type: "image/jpeg" });

    const named = await browser.platform.account.profile.setDisplayName(OWNER_USER_ID, "Olive Owner");
    const pictured = await browser.platform.account.profile.setPicture(OWNER_USER_ID, picture);

    expect(named).toMatchObject({ ok: true, body: { display_name: "Olive Owner" } });
    expect(pictured).toMatchObject({ ok: true, body: { profile_picture_url: world.connector.profilePictureUrl } });
    expect(world.connector.uploadedPictures).toEqual([picture]);
    await until(() => browser.stores.accounts.accounts[0]?.profile_picture_url === world.connector.profilePictureUrl);
    expect(browser.stores.accounts.accounts[0]).toMatchObject({
      user_id: OWNER_USER_ID,
      display_name: "Olive Owner",
      profile_picture_url: world.connector.profilePictureUrl,
    });
    // The session was read again for it, with no tick of the clock.
    expect(count(world.connector.lines(), "GET /accounts/api/me")).toBeGreaterThan(sessionReads);

    await browser.platform.account.profile.removePicture(OWNER_USER_ID);
    await until(() => browser.stores.accounts.accounts[0]?.profile_picture_url === "");
  });

  it("change no other account's profile than the browser session's, and read nothing again for the try", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const before = world.connector.lines().length;

    const result = await browser.platform.account.profile.setDisplayName("user-someone-else", "Mallory");

    expect(result.ok).toBe(false);
    expect(world.connector.lines()).toHaveLength(before);
    expect(world.connector.displayName).toBeNull();
  });

  it("name the account the page was opened for at once, before anything is read", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    expect(browser.stores.accounts.isSignedIn(OWNER_USER_ID)).toBe(false);

    // Nothing the feed asks for has been answered when `start` returns.
    browser.startFeed();

    expect(browser.stores.accounts.isSignedIn(OWNER_USER_ID)).toBe(true);
  });

  it("show the account as locked while the tab holds no data key", async () => {
    const world = new WebWorld();
    await world.openBrowser().setMasterPassword();
    const browser = world.openBrowser();
    await browser.platform.account.access.read();
    browser.startFeed();
    await polled(browser);

    expect(browser.stores.providers.accounts[0].state).toBe("LOCKED");
  });

  it("name no account once the browser's session is gone", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    world.connector.isSignedIn = false;

    await polled(browser);

    expect(browser.stores.accounts.hasAccounts).toBe(false);
    expect(browser.stores.accounts.accounts).toEqual([]);
  });
});

describe("the workspaces and their health", () => {
  it("list a running workspace whose owner this browser is, and say nothing of its health", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    expect(browser.stores.workspaces.workspaces).toMatchObject([
      { id, name: "alpha", liveness: "RUNNING", is_owned: true },
    ]);
    expect(browser.stores.health.statusFor(id)).toBe("healthy");
    expect(browser.healthFrames).toEqual([]);
    expect(browser.platform.feed.isConnected).toBe(true);
  });

  it("draw the rows before any workspace has been asked how it is, so a list that is being read is not an empty one", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    const asksBefore = world.gateway.healthAskCount();
    const asksAtEachDraw: number[] = [];
    browser.stores.workspaces.onChanged(() =>
      asksAtEachDraw.push(world.gateway.healthAskCount()),
    );
    expect(browser.stores.workspaces.isLoaded).toBe(false);

    browser.startFeed();
    await polled(browser);

    expect(asksAtEachDraw[0]).toBe(asksBefore);
    expect(world.gateway.healthAskCount()).toBeGreaterThan(asksBefore);
    expect(browser.stores.workspaces.isLoaded).toBe(true);
    expect(browser.stores.workspaces.workspaces).toMatchObject([{ id }]);
  });

  it("ask the connector who is signed in on each poll, and never for the account's plan and usage", async () => {
    const world = new WebWorld();
    addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    const sessionReads = (): number =>
      count(world.connector.lines(), "GET /accounts/api/me");
    browser.startFeed();
    await polled(browser);
    const readsBeforeOnePoll = sessionReads();

    await polled(browser);

    expect(sessionReads()).toBe(readsBeforeOnePoll + 1);
    expect(world.connector.lines()).not.toContain("GET /account");
  });

  it("say a running workspace is not answering, and that it answers again", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    world.gateway.isUp = false;
    browser.startFeed();
    await polled(browser);

    expect(browser.stores.health.statusFor(id)).toBe("stuck");
    world.gateway.isUp = true;
    await polled(browser);

    expect(browser.stores.health.statusFor(id)).toBe("healthy");
    expect(browser.healthFrames).toEqual([`${id}: stuck`, `${id}: healthy`]);
  });

  it("keep what was last said of a workspace through a poll in which the connector could not say where it is", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const hostId = world.connector.machineOf(id).host_id;
    const browser = world.openBrowser();
    await browser.openAccount();
    world.gateway.isUp = false;
    browser.startFeed();
    await polled(browser);
    expect(browser.healthFrames).toEqual([`${id}: stuck`]);

    world.connector.answerNext(`GET /shares/${hostId}/status`, 503, {
      detail: "down",
    });
    await polled(browser);

    expect(browser.stores.health.statusFor(id)).toBe("stuck");
    expect(browser.healthFrames).toEqual([`${id}: stuck`]);
  });

  it("keep a workspace with no web access as one the web cannot act on through a poll in which the connector could not say where it is", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const hostId = world.connector.machineOf(id).host_id;
    world.connector.shares.delete(hostId);
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const rowOf = () =>
      browser.stores.workspaces.workspaces.find((each) => each.id === id);
    expect(rowOf()).toMatchObject({ is_remote: true, remote_kind: "cloud" });

    world.connector.answerNext(`GET /shares/${hostId}/status`, 503, {
      detail: "down",
    });
    await polled(browser);

    expect(rowOf()).toMatchObject({ is_remote: true, remote_kind: "cloud" });
  });

  it("run the sign-in handoff for a workspace that names no session, and read again once this browser is its owner", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    world.gateway.session = "NONE";
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    expect(world.gateway.framesOpened).toHaveLength(1);
    const ownerIdsBefore = Object.keys(
      browser.platform.workspace.updates.rows.current().updates ?? {},
    );
    expect(ownerIdsBefore).toEqual([]);

    // The handoff's frame made this browser the owner; the next ask says so.
    await world.clock.advance(1000);
    await until(
      () =>
        Object.keys(
          browser.platform.workspace.updates.rows.current().updates ?? {},
        ).length === 1,
    );

    expect(
      Object.keys(
        browser.platform.workspace.updates.rows.current().updates ?? {},
      ),
    ).toEqual([id]);
    // The handoff is not run again for a workspace it was just run for.
    world.gateway.session = "NONE";
    await polled(browser);
    expect(world.gateway.framesOpened).toHaveLength(1);
  });

  it("sign this browser in again as the account at its own workspace where it holds another account's session", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    world.gateway.session = "VISITOR";
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    expect(world.gateway.framesOpened).toHaveLength(1);

    await world.clock.advance(HANDOFF_ASK_INTERVAL_MS);
    await until(
      () =>
        Object.keys(
          browser.platform.workspace.updates.rows.current().updates ?? {},
        ).length === 1,
    );

    expect(
      Object.keys(
        browser.platform.workspace.updates.rows.current().updates ?? {},
      ),
    ).toEqual([id]);
  });

  it("keep what others shared with the account through a poll that could not read it", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const sharedId = `agent-${"b".repeat(32)}`;
    const matches = [
      { share_key: sharedId, version: 1, response: null, is_visited: false },
    ];
    world.connector.sharedWithMe = {
      matches,
      shares: [
        {
          host_id: `host-${"b".repeat(32)}`,
          workspace_id: sharedId,
          share_key: sharedId,
          workspace_domain: "k3j9.a1b2.us1.example.com",
          workspace_name: "theirs",
          owner: {
            user_id: "user-owner",
            email: "olive@example.com",
            display_name: "Olive",
            profile_picture_url: null,
          },
          status: "accepted",
          granted_via: "user",
          last_seen_at: null,
          latest_grant_at: null,
          first_visited_at: null,
          last_visited_at: null,
          targets: [],
        },
      ],
    };
    browser.startFeed();
    await polled(browser);
    const sharedNames = () =>
      browser.stores.workspaces.workspaces
        .filter((row) => row.is_owned !== true)
        .map((row) => row.name);
    expect(sharedNames()).toEqual(["theirs"]);

    const READ_MATCHES = "GET /shares/shared-with-me/matches";
    const readsBefore = count(world.connector.lines(), READ_MATCHES);
    world.connector.answerNext(READ_MATCHES, 503, { detail: "down" });
    await polled(browser);

    // The one read since was the one that failed.
    expect(count(world.connector.lines(), READ_MATCHES)).toBe(readsBefore + 1);
    expect(sharedNames()).toEqual(["theirs"]);
    expect(browser.stores.workspaces.isSharedListingRead).toBe(true);
  });

  it("say what others shared with the account has been read only once a read of it has succeeded", async () => {
    const world = new WebWorld();
    addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    const readAtEachList: boolean[] = [];
    browser.stores.workspaces.onChanged(() =>
      readAtEachList.push(browser.stores.workspaces.isSharedListingRead),
    );
    world.connector.answerNext("GET /shares/shared-with-me/matches", 503, {
      detail: "down",
    });

    browser.startFeed();
    await polled(browser);

    // The first poll's lists arrived with the read of the shares failed.
    expect(readAtEachList[0]).toBe(false);
    expect(browser.stores.workspaces.isSharedListingRead).toBe(true);
    expect(
      browser.stores.workspaces.workspaces.filter(
        (row) => row.is_owned !== true,
      ),
    ).toEqual([]);
  });

  it("say so with the first rows when the first read of what others shared succeeded", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const readAtEachList: boolean[] = [];
    browser.stores.workspaces.onChanged(() =>
      readAtEachList.push(browser.stores.workspaces.isSharedListingRead),
    );

    browser.startFeed();
    await polled(browser);

    expect(readAtEachList).not.toEqual([]);
    expect(readAtEachList.every((isRead) => isRead)).toBe(true);
  });

  it("read every 15 seconds while the page is visible, and not at all while it is hidden", async () => {
    const world = new WebWorld();
    addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const readsAtStart = count(world.connector.lines(), LIST_MACHINES);

    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS - 1);
    expect(count(world.connector.lines(), LIST_MACHINES)).toBe(readsAtStart);
    await world.clock.advance(1);
    await until(
      () => count(world.connector.lines(), LIST_MACHINES) === readsAtStart + 1,
    );

    browser.setVisible(false);
    await world.clock.advance(WORKSPACES_POLL_INTERVAL_MS * 4);
    expect(count(world.connector.lines(), LIST_MACHINES)).toBe(
      readsAtStart + 1,
    );

    // A page that comes back into view is brought current at once.
    browser.setVisible(true);
    await until(
      () => count(world.connector.lines(), LIST_MACHINES) === readsAtStart + 2,
    );
  });

  it("read at once after a lifecycle operation, and say which workspace its own stop stopped", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    const stop = begun(await browser.platform.lifecycle.workspaces.stop(id));
    world.connector.finishStop(id);
    await world.clock.advance(2000);
    await operationEnd(stop);
    await until(
      () => browser.stores.workspaces.workspaces[0]?.liveness === "STOPPED",
    );

    expect(browser.stopped).toEqual([id]);
  });

  it("say nothing stopped when the machine stops on the way to a restart", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    const restart = begun(
      await browser.platform.lifecycle.workspaces.restart(id),
    );
    world.connector.finishStop(id);
    await world.clock.advance(2000);
    world.connector.finishStart(id);
    await world.clock.advance(2000);
    await operationEnd(restart);

    expect(browser.stopped).toEqual([]);
  });

  it("say a machine this tab is restarting is being restarted until its workspace answers, and read again once it does", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    const restart = begun(
      await browser.platform.lifecycle.workspaces.restart(id),
    );
    world.connector.finishStop(id);
    await world.clock.advance(2000);
    // The machine runs, and its workspace has not booted.
    world.gateway.isUp = false;
    world.connector.finishStart(id);
    await world.clock.advance(2000);
    await polled(browser);

    expect(browser.stores.health.statusFor(id)).toBe("recovering");
    expect(browser.stores.health.recoveryKindFor(id)).toBe("restart");

    world.gateway.isUp = true;
    await world.clock.advance(READY_POLL_INTERVAL_MS);
    await operationEnd(restart);
    // Nothing moves the clock to the next poll: the restart's end is what
    // has the workspaces read again.
    await until(() => browser.stores.health.statusFor(id) === "healthy");

    expect(browser.healthFrames).toEqual([
      `${id}: recovering`,
      `${id}: healthy`,
    ]);
  });

  it("say the connector did not answer, and after two such polls that the page is reconnecting", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    world.connector.answerNext("GET /accounts/api/me", 503, { detail: "down" });
    await polled(browser);
    expect(browser.platform.feed.isConnected).toBe(false);
    expect(browser.platform.feed.isVisiblyReconnecting).toBe(false);
    // What the page shows is what was last read.
    expect(browser.stores.workspaces.workspaces).toMatchObject([{ id }]);

    world.connector.answerNext("GET /accounts/api/me", 503, { detail: "down" });
    await polled(browser);
    expect(browser.platform.feed.isVisiblyReconnecting).toBe(true);

    await polled(browser);
    expect(browser.platform.feed.isConnected).toBe(true);
    expect(browser.platform.feed.isVisiblyReconnecting).toBe(false);
  });

  it("say the page is reconnecting after two polls whose lists nothing answered, and keep the account's count", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    world.connector.dropNext("GET /sync/records");
    await polled(browser);
    expect(browser.platform.feed.isConnected).toBe(false);
    expect(browser.platform.feed.isVisiblyReconnecting).toBe(false);
    expect(browser.stores.workspaces.workspaces).toMatchObject([{ id }]);
    expect(browser.stores.accounts.accounts[0].workspace_count).toBe(1);

    world.connector.dropNext("GET /workspaces");
    await polled(browser);
    expect(browser.platform.feed.isVisiblyReconnecting).toBe(true);

    await polled(browser);
    expect(browser.platform.feed.isConnected).toBe(true);
    expect(browser.platform.feed.isVisiblyReconnecting).toBe(false);
  });

  it("does nothing with what the page shows: its producers read for the one account", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    // Whatever the first poll set going has been sent by now.
    await world.clock.advance(0);
    const sentBefore = world.connector.sent.length;
    const rowsBefore = browser.stores.workspaces.workspaces;

    browser.platform.feed.setClientState(`/workspace/${id}`, id, OWNER_USER_ID);
    browser.platform.feed.resendClientState();
    await world.clock.advance(0);

    expect(world.connector.sent).toHaveLength(sentBefore);
    expect(browser.stores.workspaces.workspaces).toBe(rowsBefore);
  });
});

describe("a workspace's apps on its row", () => {
  const GET_APPS = "GET /api/workspace/apps";

  /** The `apps` of the workspace's row at each list the stores were given. */
  function appsAtEachList(
    browser: ReturnType<WebWorld["openBrowser"]>,
    id: string,
  ): (readonly unknown[] | undefined)[] {
    const seen: (readonly unknown[] | undefined)[] = [];
    browser.stores.workspaces.onChanged(() =>
      seen.push(
        browser.stores.workspaces.workspaces.find((row) => row.id === id)?.apps,
      ),
    );
    return seen;
  }

  it("are left off until the workspace has said what they are, and are an empty list for one that has none", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    const seen = appsAtEachList(browser, id);

    browser.startFeed();
    await until(() => seen.at(-1) !== undefined);
    const machineListsWhenRead = count(world.connector.lines(), LIST_MACHINES);

    // The row drawn before the workspace had answered, which asking it how it is did not change.
    expect(seen).toEqual([undefined, []]);
    // The row was given again from what the poll had read: nothing was read anew for it.
    expect(machineListsWhenRead).toBe(1);
  });

  it("are left off while the workspace's apps are still being read", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    world.shell.holdAt = GET_APPS;
    const browser = world.openBrowser();
    await browser.openAccount();
    const seen = appsAtEachList(browser, id);

    browser.startFeed();
    await polled(browser);

    expect(world.shell.lines).toContain(GET_APPS);
    expect(seen).not.toEqual([]);
    expect(seen.every((apps) => apps === undefined)).toBe(true);
  });

  it("are not waited for of a workspace that left the read of them unanswered", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    world.gateway.shellAnswer = (request) => {
      if (new URL(request.url).pathname === "/api/workspace/apps")
        throw new TypeError("Failed to fetch");
      return world.shell.answer(request);
    };
    const browser = world.openBrowser();
    await browser.openAccount();
    const seen = appsAtEachList(browser, id);

    browser.startFeed();
    await until(() => seen.at(-1) !== undefined);

    expect(seen[0]).toBeUndefined();
    expect(seen.at(-1)).toEqual([]);
    expect(browser.platform.feed.isConnected).toBe(true);
  });

  it("are waited for while the sign-in handoff runs, and no longer once it left this browser without a session", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    world.gateway.session = "NONE";
    // The frame signs nobody in: a browser that keeps no workspace's session.
    world.gateway.onFrame = () => undefined;
    const browser = world.openBrowser();
    await browser.openAccount();
    const seen = appsAtEachList(browser, id);
    browser.startFeed();
    await polled(browser);
    const appsWhileTheHandoffRuns = seen.at(-1);

    await world.clock.advance(HANDOFF_LIMIT_MS + HANDOFF_ASK_INTERVAL_MS);
    await until(() => seen.at(-1) !== undefined);

    expect(world.gateway.framesOpened).toHaveLength(1);
    expect(appsWhileTheHandoffRuns).toBeUndefined();
    expect(seen.at(-1)).toEqual([]);
  });
});

describe("the update rows", () => {
  it("are read through the workspace's own routes for each workspace this browser is the owner at", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);

    await until(() => world.shell.lines.includes("GET /api/workspace/update"));

    expect(browser.stores.updates.updateWindow).toBe("2:00 AM-5:00 AM");
    expect(browser.stores.updates.isAutoUpdateEnabled).toBe(false);
    expect(
      Object.keys(
        browser.platform.workspace.updates.rows.current().updates ?? {},
      ),
    ).toEqual([id]);
  });

  it("keep a workspace whose update is under way while it does not answer", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    world.shell.updateActivity = "RUNNING";
    world.shell.updateRun = {
      chat_agent_name: "update",
      started_at: world.clock.now() / 1000,
    };
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const rows = () => browser.platform.workspace.updates.rows.current();
    await until(() => rows().updates?.[id]?.activity === "RUNNING");

    // The update takes the workspace's services down.
    world.gateway.isUp = false;
    await polled(browser);

    expect(rows().updates?.[id]).toMatchObject({
      activity: "RUNNING",
      chat_agent_name: "update",
    });
  });

  it("hold what a workspace's machine says of its own software, read through the machine's doorway", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const { workspaceId, machine } =
      await world.createWorkspaceWithMachine(browser);
    machine.update = machineUpdate({
      installed_version: "0.3.0",
      last_run: machineUpdateRun({ outcome: "ROLLED_BACK", log_tail: "LOG\n" }),
    });
    browser.startFeed();
    await polled(browser);
    const machineOf = () =>
      browser.platform.workspace.updates.rows.current().updates?.[workspaceId]
        ?.machine;
    await until(() => (machineOf() ?? null) !== null);

    expect(machineOf()).toEqual({
      installed_version: "0.3.0",
      activity: "IDLE",
      last_outcome: "ROLLED_BACK",
      last_reason: null,
      last_log_tail: "LOG\n",
    });
    expect(machine.lines()).toContain("GET /doorway/v1/update");
  });

  it("let go of a workspace that stops answering with no update under way", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const rows = () => browser.platform.workspace.updates.rows.current();
    await until(() => rows().updates?.[id] !== undefined);

    world.gateway.isUp = false;
    await polled(browser);

    expect(rows().updates).toEqual({});
  });

  it("keep a workspace through a poll in which the connector could not say where it is", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const hostId = world.connector.machineOf(id).host_id;
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const rows = () => browser.platform.workspace.updates.rows.current();
    await until(() => rows().updates?.[id] !== undefined);

    world.connector.answerNext(`GET /shares/${hostId}/status`, 503, {
      detail: "down",
    });
    await polled(browser);

    expect(rows().updates?.[id]).toBeDefined();
  });

  it("follow the account's settings when they are read again five minutes on", async () => {
    const world = new WebWorld();
    addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    // Another client changes the account's window.
    const other = world.openBrowser();
    await other.openAccount();
    await other.platform.account.settingsDocument.put(OWNER_USER_ID, {
      update_window_start_hour: 22,
      update_window_end_hour: 23,
      auto_update_workspaces: true,
    });

    await polled(browser);
    expect(browser.stores.updates.updateWindow).toBe("2:00 AM-5:00 AM");

    await world.clock.advance(UPDATE_FACTS_INTERVAL_MS);
    await polled(browser);

    expect(browser.stores.updates.updateWindow).toBe("10:00 PM-11:00 PM");
    expect(browser.stores.updates.isAutoUpdateEnabled).toBe(true);
    // The workspace is given what it should now hold of them.
    await until(() => world.shell.updateSettings?.["window_start_hour"] === 22);
  });

  it("follow a change this tab makes to the account's settings at once", async () => {
    const world = new WebWorld();
    addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    expect(browser.stores.updates.updateWindow).toBe("2:00 AM-5:00 AM");

    await browser.platform.account.settingsDocument.put(OWNER_USER_ID, {
      update_window_start_hour: 22,
      update_window_end_hour: 23,
      auto_update_workspaces: true,
    });
    await polled(browser);

    expect(browser.stores.updates.updateWindow).toBe("10:00 PM-11:00 PM");
    expect(browser.stores.updates.isAutoUpdateEnabled).toBe(true);
  });

  it("follow a change this tab makes while an earlier read of the settings has yet to return", async () => {
    const world = new WebWorld();
    addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    // The facts come due with no poll of the feed's own in the way.
    browser.setVisible(false);
    await world.clock.advance(UPDATE_FACTS_INTERVAL_MS);
    const read = count(world.connector.lines(), LIST_SETTINGS);
    const release = world.connector.holdNext(LIST_SETTINGS);
    const reading = feedOf(browser).poll();
    await until(() => count(world.connector.lines(), LIST_SETTINGS) > read);

    // The read in flight was answered the settings as they were before this.
    await browser.platform.account.settingsDocument.put(OWNER_USER_ID, {
      update_window_start_hour: 22,
      update_window_end_hour: 23,
    });
    release();
    await reading;
    await polled(browser);

    expect(browser.stores.updates.updateWindow).toBe("10:00 PM-11:00 PM");
  });

  it("are built again at once after an update action", async () => {
    const world = new WebWorld();
    const id = addWorkspace(world, "alpha");
    const browser = world.openBrowser();
    await browser.openAccount();
    browser.startFeed();
    await polled(browser);
    const other = world.openBrowser();
    await other.openAccount();
    await other.platform.account.settingsDocument.put(OWNER_USER_ID, {
      auto_update_workspaces: true,
    });

    await browser.platform.workspace.updates.setAutoUpdate(id, {
      mode: "manual",
    });
    await until(() => browser.stores.updates.isAutoUpdateEnabled);

    expect(world.shell.updateSettings).toMatchObject({
      is_auto_update_enabled_here: false,
    });
  });
});
