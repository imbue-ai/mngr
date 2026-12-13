// How the web reaches a workspace, over a fake connector, a fake of the
// workspace's share gateway, and a clock the test moves: the owner check, the
// handoff in a frame nobody sees with its asks and its time limit, the one
// more handoff on a 401, and the browser check.

import { describe, expect, it } from "vitest";
import { jsonResponse } from "../../../testing";
import {
  FakeClock,
  FakeConnector,
  OWNER_USER_ID,
  SHELL_LABEL,
  WORKSPACE_DOMAIN,
} from "../fakeConnector.testing";
import {
  FakeGateway,
  MACHINE_ORIGIN,
  SERVICE_LABELS,
  SHELL_ORIGIN,
} from "./fakeGateway.testing";
import {
  createWorkspaceReach,
  NoMachineOriginError,
  HANDOFF_ASK_INTERVAL_MS,
  HANDOFF_LIMIT_MS,
  HEALTH_ASK_LIMIT_MS,
  SHARE_ADDRESS_KEPT_MS,
  UNSUPPORTED_BROWSER_SENTENCE,
  webCarriersOwnAnswer,
  WORKSPACE_REQUEST_LIMIT_MS,
} from "./reach";
import type { OwnerReach } from "./reach";
import { createWebWorkspaceRoutes } from "./routes";

/** The address the handoff's frame loads: the shell's light route, naming the page's account. */
const HANDOFF_FRAME_URL = `${SHELL_ORIGIN}/api/health?imbue_expected_user_id=${OWNER_USER_ID}`;

function world(accountId = OWNER_USER_ID) {
  const clock = new FakeClock();
  const connector = new FakeConnector(clock);
  const gateway = new FakeGateway();
  const machine = connector.addMachine("garden");
  const reach = createWorkspaceReach({
    accountId: () => accountId,
    connector: connector.fetcher,
    hostIdOf: async (workspaceId) =>
      connector.machines.find((each) => each.agent_id === workspaceId)
        ?.host_id ?? null,
    fetchWorkspace: gateway.fetchWorkspace,
    openHiddenFrame: gateway.openHiddenFrame,
    schedule: clock.schedule,
    now: clock.now,
  });
  return { clock, connector, gateway, machine, reach, id: machine.agent_id };
}

/** A reach whose gateway takes a request and never answers it: the request
 * ends when its time is up, which here it already is. `limits` holds the time
 * each ask was given. */
function reachOfSilentGateway() {
  const clock = new FakeClock();
  const connector = new FakeConnector(clock);
  const machine = connector.addMachine("garden");
  const limits: number[] = [];
  const reach = createWorkspaceReach({
    accountId: () => OWNER_USER_ID,
    connector: connector.fetcher,
    hostIdOf: async () => machine.host_id,
    fetchWorkspace: (_url, init) =>
      init.signal?.aborted === true
        ? Promise.reject(new DOMException("timed out", "TimeoutError"))
        : Promise.resolve(jsonResponse({ owner: true, backend: "ok" })),
    askLimit: (milliseconds) => {
      limits.push(milliseconds);
      return AbortSignal.abort();
    },
    now: clock.now,
  });
  return { reach, id: machine.agent_id, limits };
}

/** Wait on `pending` while the clock is moved on by `ms`. */
async function after<T>(
  clock: FakeClock,
  ms: number,
  pending: Promise<T>,
): Promise<T> {
  await clock.advance(ms);
  return pending;
}

function refusalOf(reach: OwnerReach) {
  if (reach.isOwner) throw new Error("expected not to be the owner");
  return reach;
}

describe("probe", () => {
  it("answers the owner the label of every service, and runs no handoff", async () => {
    const { reach, gateway, id, machine } = world();
    gateway.session = "OWNER";

    expect(await reach.probe(id)).toEqual({
      state: "OWNER",
      address: {
        hostId: machine.host_id,
        domain: WORKSPACE_DOMAIN,
        entryLabel: SHELL_LABEL,
      },
      isShellReady: true,
      isHandoffDue: false,
      serviceLabels: SERVICE_LABELS,
      detail: "",
    });
    expect(gateway.lines()).toEqual([`GET ${SHELL_ORIGIN}/_health`]);
    expect(gateway.sent[0].init.credentials).toBe("include");
    expect(gateway.framesOpened).toEqual([]);
  });

  it("says a browser with no session there has none, without running the handoff", async () => {
    const { reach, gateway, id } = world();

    const probe = await reach.probe(id);

    expect(probe.state).toBe("NO_SESSION");
    expect(probe.isShellReady).toBeNull();
    expect(probe.isHandoffDue).toBe(true);
    expect(gateway.framesOpened).toEqual([]);
  });

  it("says a handoff is due over another account's session only at a gateway that says whose it is", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "VISITOR";

    const named = await reach.probe(id);
    gateway.isUserIdNamed = false;
    const unnamed = await reach.probe(id);

    expect(named.state).toBe("NOT_OWNER");
    expect(named.isHandoffDue).toBe(true);
    expect(unnamed.state).toBe("NOT_OWNER");
    expect(unnamed.isHandoffDue).toBe(false);
    expect(gateway.framesOpened).toEqual([]);
  });

  it("says a workspace with no share, or one that was unshared, has no web access", async () => {
    const { reach, connector, gateway, id, machine } = world();

    connector.shares.delete(machine.host_id);
    expect((await reach.probe(id)).state).toBe("NO_WEB_ACCESS");

    connector.shares.set(machine.host_id, {
      state: "inactive",
      workspace_domain: WORKSPACE_DOMAIN,
      entry_label: SHELL_LABEL,
    });
    expect((await reach.probe(id)).state).toBe("NO_WEB_ACCESS");
    expect(gateway.sent).toEqual([]);
  });

  it("says a workspace whose address is not registered yet, or where nothing answers, is not answering", async () => {
    const { reach, connector, gateway, id, machine } = world();

    connector.shares.set(machine.host_id, {
      state: "active",
      workspace_domain: WORKSPACE_DOMAIN,
      entry_label: null,
    });
    expect((await reach.probe(id)).state).toBe("NOT_ANSWERING");
    expect(gateway.sent).toEqual([]);

    connector.shares.set(machine.host_id, {
      state: "active",
      workspace_domain: WORKSPACE_DOMAIN,
      entry_label: SHELL_LABEL,
    });
    gateway.isUp = false;
    expect((await reach.probe(id)).state).toBe("NOT_ANSWERING");
  });

  it("gives the gateway ten seconds to answer, and reads an ask that ran out of them as a workspace that is not answering", async () => {
    const { reach, id, limits } = reachOfSilentGateway();

    const probe = await reach.probe(id);

    expect(limits).toEqual([HEALTH_ASK_LIMIT_MS]);
    expect(probe.state).toBe("NOT_ANSWERING");
  });

  it("does not guess where a workspace is when the connector could not be asked", async () => {
    const { reach, connector, id, machine } = world();

    connector.answerNext(`GET /shares/${machine.host_id}/status`, 502, {
      detail: "Bad gateway",
    });
    expect((await reach.probe(id)).state).toBe("UNKNOWN");
    expect((await reach.probe("agent-unknown")).state).toBe("UNKNOWN");
  });
});

describe("ensureOwner", () => {
  it("opens no frame for a browser that is already the owner", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";

    const owner = await reach.ensureOwner(id);

    expect(owner).toMatchObject({
      isOwner: true,
      shellOrigin: SHELL_ORIGIN,
      isShellReady: true,
      serviceLabels: SERVICE_LABELS,
    });
    expect(gateway.framesOpened).toEqual([]);
  });

  it("runs the handoff in a hidden frame and asks again until the owner answers", async () => {
    const { reach, gateway, clock, id } = world();
    // The handoff takes a while: the session arrives before the third ask
    // after the frame was opened.
    gateway.onFrame = () => undefined;
    const pending = reach.ensureOwner(id);

    await clock.advance(HANDOFF_ASK_INTERVAL_MS * 2);
    expect(gateway.framesOpened).toEqual([HANDOFF_FRAME_URL]);
    expect(gateway.healthAskCount()).toBe(3);
    expect(gateway.closedFrameCount).toBe(0);

    gateway.session = "OWNER";
    const owner = await after(clock, HANDOFF_ASK_INTERVAL_MS, pending);

    expect(owner.isOwner).toBe(true);
    expect(gateway.healthAskCount()).toBe(4);
    expect(gateway.closedFrameCount).toBe(1);
    expect(reach.browser.isUnsupported()).toBe(false);
  });

  it("answers what the gateway says and opens no frame when the handoff is held back, and is not what a caller owed the handoff waits on", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.onFrame = () => undefined;

    const held = await reach.ensureOwner(id, { isHandoffHeldBack: true });

    expect(refusalOf(held).state).toBe("NO_SESSION");
    expect(gateway.framesOpened).toEqual([]);
    expect(gateway.healthAskCount()).toBe(1);

    // A caller that asks for the owner while such an ask is out gets its handoff.
    const heldAgain = reach.ensureOwner(id, { isHandoffHeldBack: true });
    const pending = reach.ensureOwner(id);
    expect(refusalOf(await heldAgain).state).toBe("NO_SESSION");
    await clock.advance(0);
    expect(gateway.framesOpened).toEqual([HANDOFF_FRAME_URL]);
    gateway.session = "OWNER";
    expect((await after(clock, HANDOFF_ASK_INTERVAL_MS, pending)).isOwner).toBe(
      true,
    );
  });

  it("answers the owner at once when the handoff is held back and the browser is already signed in", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";

    const held = await reach.ensureOwner(id, { isHandoffHeldBack: true });

    expect(held.isOwner).toBe(true);
    expect(gateway.framesOpened).toEqual([]);
  });

  it("gives the handoff 30 seconds, then finds the browser unsupported and says so once", async () => {
    const { reach, gateway, connector, clock, id } = world();
    const other = connector.addMachine("orchard");
    gateway.onFrame = () => undefined;
    let saidCount = 0;
    reach.browser.onUnsupported(() => {
      saidCount += 1;
    });
    const pending = reach.ensureOwner(id);

    await clock.advance(HANDOFF_LIMIT_MS - 1);
    expect(reach.browser.isUnsupported()).toBe(false);
    expect(gateway.closedFrameCount).toBe(0);

    const refusal = refusalOf(await after(clock, 1, pending));

    expect(refusal).toEqual({
      isOwner: false,
      state: "BROWSER_UNSUPPORTED",
      detail: UNSUPPORTED_BROWSER_SENTENCE,
    });
    expect(UNSUPPORTED_BROWSER_SENTENCE).toContain("Google Chrome");
    // One ask before the frame, then one each second for the 30 seconds.
    expect(gateway.healthAskCount()).toBe(
      1 + HANDOFF_LIMIT_MS / HANDOFF_ASK_INTERVAL_MS,
    );
    expect(gateway.closedFrameCount).toBe(1);
    expect(reach.browser.isUnsupported()).toBe(true);
    expect(saidCount).toBe(1);

    // Every workspace is now one this browser cannot act on: nothing more
    // is asked of any of them, and it is not said again.
    const asked = gateway.sent.length;
    expect(refusalOf(await reach.ensureOwner(other.agent_id)).state).toBe(
      "BROWSER_UNSUPPORTED",
    );
    expect(gateway.sent).toHaveLength(asked);
    expect(gateway.framesOpened).toHaveLength(1);
    expect(saidCount).toBe(1);
    expect((await reach.probe(id)).state).toBe("BROWSER_UNSUPPORTED");
  });

  it("does not blame a browser that has been another workspace's owner", async () => {
    const { reach, gateway, connector, clock, id } = world();
    const other = connector.addMachine("orchard");
    gateway.session = "OWNER";
    await reach.ensureOwner(other.agent_id);
    // This workspace's own handoff never brings its session.
    gateway.session = "NONE";
    gateway.onFrame = () => undefined;

    const refusal = refusalOf(
      await after(clock, HANDOFF_LIMIT_MS, reach.ensureOwner(id)),
    );

    expect(refusal.state).toBe("NO_SESSION");
    expect(reach.browser.isUnsupported()).toBe(false);
  });

  it("does not blame the browser when the account is no longer signed in to the connector", async () => {
    const { reach, gateway, connector, clock, id, machine } = world();
    gateway.onFrame = () => undefined;
    const pending = reach.ensureOwner(id);
    await clock.advance(HANDOFF_LIMIT_MS - HANDOFF_ASK_INTERVAL_MS);
    connector.answerNext(`GET /shares/${machine.host_id}/status`, 401, {
      detail: "Missing Bearer credentials",
    });

    const refusal = refusalOf(
      await after(clock, HANDOFF_ASK_INTERVAL_MS, pending),
    );

    expect(refusal.state).toBe("NO_SESSION");
    expect(reach.browser.isUnsupported()).toBe(false);
  });

  it("opens no frame for a workspace that does not answer", async () => {
    const { reach, gateway, id } = world();
    gateway.isUp = false;

    expect(refusalOf(await reach.ensureOwner(id)).state).toBe("NOT_ANSWERING");
    expect(gateway.framesOpened).toEqual([]);
  });

  it("gives the gateway the time its caller names for the ask of who this browser is there", async () => {
    const { reach, id, limits } = reachOfSilentGateway();

    const reached = await reach.ensureOwner(id, { healthAskLimitMs: 1500 });

    expect(limits).toEqual([1500]);
    expect(reached).toMatchObject({ isOwner: false, state: "NOT_ANSWERING" });
  });

  it("signs the browser in again as the page's account over another account's session", async () => {
    // The browser was signed in to the workspace as another account before
    // this one: its session there is that account's, a visitor's.
    const { reach, gateway, clock, id } = world();
    gateway.session = "VISITOR";

    const owner = await after(
      clock,
      HANDOFF_ASK_INTERVAL_MS,
      reach.ensureOwner(id),
    );

    expect(owner.isOwner).toBe(true);
    expect(gateway.framesOpened).toEqual([HANDOFF_FRAME_URL]);
    expect(gateway.closedFrameCount).toBe(1);
  });

  it("keeps asking past the other account's session until the owner's arrives", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "VISITOR";
    // The frame takes a while to be signed in again, and until then the
    // gateway still answers the other account's session.
    gateway.onFrame = () => undefined;
    const pending = reach.ensureOwner(id);

    await clock.advance(HANDOFF_ASK_INTERVAL_MS * 2);
    expect(gateway.closedFrameCount).toBe(0);

    gateway.session = "OWNER";
    const owner = await after(clock, HANDOFF_ASK_INTERVAL_MS, pending);

    expect(owner.isOwner).toBe(true);
    expect(gateway.closedFrameCount).toBe(1);
  });

  it("leaves another account's session alone at a gateway that does not say whose it is", async () => {
    // An older gateway signs no frame in over a session it holds, so a
    // handoff there could only wait out its time.
    const { reach, gateway, id } = world();
    gateway.session = "VISITOR";
    gateway.isUserIdNamed = false;

    expect(refusalOf(await reach.ensureOwner(id)).state).toBe("NOT_OWNER");
    expect(gateway.framesOpened).toEqual([]);
  });

  it("leaves another account's session alone while the page has no account to name", async () => {
    const { reach, gateway, id } = world("");
    gateway.session = "VISITOR";

    expect((await reach.probe(id)).isHandoffDue).toBe(false);
    expect(refusalOf(await reach.ensureOwner(id)).state).toBe("NOT_OWNER");
    expect(gateway.framesOpened).toEqual([]);
  });

  it("answers not the owner when the other account's session outlasts the handoff, without blaming the browser", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "VISITOR";
    gateway.onFrame = () => undefined;

    const refusal = refusalOf(
      await after(clock, HANDOFF_LIMIT_MS, reach.ensureOwner(id)),
    );

    expect(refusal.state).toBe("NOT_OWNER");
    expect(reach.browser.isUnsupported()).toBe(false);
  });

  it("opens no frame for a workspace with no web access", async () => {
    const { reach, gateway, connector, id, machine } = world();
    connector.shares.delete(machine.host_id);

    expect(refusalOf(await reach.ensureOwner(id)).state).toBe("NO_WEB_ACCESS");
    expect(gateway.sent).toEqual([]);
    expect(gateway.framesOpened).toEqual([]);
  });

  it("runs one handoff for callers that ask together", async () => {
    const { reach, gateway, clock, id } = world();
    const first = reach.ensureOwner(id);
    const second = reach.ensureOwner(id);

    const owners = await after(
      clock,
      HANDOFF_ASK_INTERVAL_MS,
      Promise.all([first, second]),
    );

    expect(owners.map((owner) => owner.isOwner)).toEqual([true, true]);
    expect(gateway.framesOpened).toHaveLength(1);
  });

  it("waits on the scheduler its caller hands it", async () => {
    const { reach, gateway, id } = world();
    const callers = new FakeClock();

    const owner = await after(
      callers,
      HANDOFF_ASK_INTERVAL_MS,
      reach.ensureOwner(id, { schedule: callers.schedule }),
    );

    expect(owner.isOwner).toBe(true);
    expect(gateway.framesOpened).toHaveLength(1);
  });

  it("takes back its verdict on the browser when a workspace answers it as the owner after all", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.onFrame = () => undefined;
    await after(clock, HANDOFF_LIMIT_MS, reach.ensureOwner(id));
    expect(reach.browser.isUnsupported()).toBe(true);

    gateway.session = "OWNER";

    expect((await reach.probe(id)).state).toBe("OWNER");
    expect(reach.browser.isUnsupported()).toBe(false);
  });
});

describe("shellFetcher", () => {
  it("asks who the browser is before the first request, and not before the next", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    const shell = reach.shellFetcher(id);

    const first = await shell("/api/workspace/status");
    await shell("/api/workspace/sharing");

    expect(first.status).toBe(200);
    expect(gateway.lines()).toEqual([
      `GET ${SHELL_ORIGIN}/_health`,
      `GET ${SHELL_ORIGIN}/api/workspace/status`,
      `GET ${SHELL_ORIGIN}/api/workspace/sharing`,
    ]);
  });

  it("sends what the gateway admits from this page: the session's cookie, and Content-Type alone", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";

    await reach.shellFetcher(id)("/api/workspace/timezone", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: '{"timezone":"Europe/Berlin"}',
      credentials: "same-origin",
    });

    const { init } = gateway.sent[1];
    expect(init.method).toBe("PUT");
    expect(init.credentials).toBe("include");
    expect(init.mode).toBe("cors");
    expect([...new Headers(init.headers).keys()]).toEqual(["content-type"]);
    expect(init.body).toBe('{"timezone":"Europe/Berlin"}');
  });

  it("sends nothing the gateway would refuse the browser permission for", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    const shell = reach.shellFetcher(id);

    await expect(
      shell("/api/workspace/status", { headers: { "X-Imbue-Client": "web" } }),
    ).rejects.toThrow("x-imbue-client");
    await expect(
      shell("/api/workspace/status", { method: "TRACE" }),
    ).rejects.toThrow("TRACE");
    expect(gateway.sent).toEqual([]);
  });

  it("is sent to the label the shell answers under, which the owner's answer names", async () => {
    const { reach, gateway, connector, id, machine } = world();
    gateway.session = "OWNER";
    connector.shares.set(machine.host_id, {
      state: "active",
      workspace_domain: WORKSPACE_DOMAIN,
      entry_label: "entry-0a1b",
    });

    await reach.shellFetcher(id)("/api/workspace/status");

    expect(gateway.lines()).toEqual([
      `GET https://entry-0a1b.${WORKSPACE_DOMAIN}/_health`,
      `GET ${SHELL_ORIGIN}/api/workspace/status`,
    ]);
  });

  it.each([
    "evil.example/api?",
    "shell-51b2.other-workspace.example",
    "shell/..",
    "shell:8443",
    "shell@evil.example",
    "",
  ])(
    "is never sent to a label the gateway names that is not one hostname label (%j)",
    async (label) => {
      const { reach, gateway, id } = world();
      gateway.session = "OWNER";
      gateway.serviceLabels = { system_interface: label };
      gateway.authLabel = label;

      const probe = await reach.probe(id);
      await reach.shellFetcher(id)("/api/workspace/status");

      // The entry label is the connector's, which holds it to that shape.
      expect(probe.serviceLabels).toEqual({});
      expect(gateway.lines()).toEqual([
        `GET ${SHELL_ORIGIN}/_health`,
        `GET ${SHELL_ORIGIN}/api/workspace/status`,
      ]);
      expect(reach.gatewayOriginOf(id)).toBeNull();
      await expect(
        reach.gatewayFetcher(id)("/_agent/visitors"),
      ).rejects.toThrow("names no address for its own routes");
    },
  );

  it("gives a request to a workspace's routes a minute, and ends one its caller calls off", async () => {
    const clock = new FakeClock();
    const connector = new FakeConnector(clock);
    const machine = connector.addMachine("garden");
    const limits: number[] = [];
    let isRouteLimitUp = true;
    const reach = createWorkspaceReach({
      accountId: () => OWNER_USER_ID,
      connector: connector.fetcher,
      hostIdOf: async () => machine.host_id,
      // A workspace whose routes take a request and never answer it: the
      // request ends when its signal says so.
      fetchWorkspace: (url, init) =>
        url.endsWith("/_health")
          ? Promise.resolve(jsonResponse({ owner: true, backend: "ok" }))
          : init.signal?.aborted === true
            ? Promise.reject(new DOMException("timed out", "TimeoutError"))
            : Promise.resolve(jsonResponse({})),
      askLimit: (milliseconds) => {
        limits.push(milliseconds);
        return milliseconds === WORKSPACE_REQUEST_LIMIT_MS && isRouteLimitUp
          ? AbortSignal.abort()
          : new AbortController().signal;
      },
      now: clock.now,
    });
    const shell = reach.shellFetcher(machine.agent_id);

    await expect(shell("/api/workspace/status")).rejects.toThrow("timed out");
    expect(limits).toEqual([HEALTH_ASK_LIMIT_MS, WORKSPACE_REQUEST_LIMIT_MS]);

    isRouteLimitUp = false;
    expect((await shell("/api/workspace/status")).status).toBe(200);
    await expect(
      shell("/api/workspace/status", { signal: AbortSignal.abort() }),
    ).rejects.toThrow("timed out");
  });

  it("runs the handoff once more on a 401 and sends the request once more", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "OWNER";
    const shell = reach.shellFetcher(id);
    await shell("/api/workspace/status");
    // The session lapsed, or the workspace was shared anew.
    gateway.session = "NONE";

    const answered = await after(
      clock,
      HANDOFF_ASK_INTERVAL_MS,
      shell("/api/workspace/sharing"),
    );

    expect(answered.status).toBe(200);
    expect(gateway.framesOpened).toEqual([HANDOFF_FRAME_URL]);
    expect(
      gateway.lines().filter((line) => line.endsWith("/sharing")),
    ).toHaveLength(2);
  });

  it("answers the 401 when the handoff does not bring the session back", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "OWNER";
    const shell = reach.shellFetcher(id);
    await shell("/api/workspace/status");
    gateway.session = "NONE";
    gateway.onFrame = () => undefined;

    const answered = await after(
      clock,
      HANDOFF_LIMIT_MS,
      shell("/api/workspace/sharing"),
    );

    expect(answered.status).toBe(401);
    expect(webCarriersOwnAnswer(answered)).toBe(
      "the workspace did not accept this browser's session",
    );
    expect(
      gateway.lines().filter((line) => line.endsWith("/sharing")),
    ).toHaveLength(1);
  });

  it("does not send a request a third time", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    gateway.shellAnswer = () =>
      new Response("authentication required", { status: 401 });

    const answered = await reach.shellFetcher(id)("/api/workspace/sharing");

    expect(answered.status).toBe(401);
    expect(
      gateway.lines().filter((line) => line.endsWith("/sharing")),
    ).toHaveLength(2);
  });

  it("refuses with the reason when the workspace cannot be reached as its owner", async () => {
    const { reach, gateway, id } = world();
    gateway.isUp = false;

    await expect(
      reach.shellFetcher(id)("/api/workspace/status"),
    ).rejects.toThrow("The workspace is not answering.");
  });

  it("asks the connector where the workspace is again only once what it kept is old", async () => {
    const { reach, gateway, connector, clock, id, machine } = world();
    gateway.session = "OWNER";
    const statusLine = `GET /shares/${machine.host_id}/status`;
    const statusReads = () =>
      connector.lines().filter((line) => line === statusLine).length;

    await reach.ensureOwner(id);
    await reach.ensureOwner(id);
    expect(statusReads()).toBe(1);

    await clock.advance(SHARE_ADDRESS_KEPT_MS);
    await reach.ensureOwner(id);
    expect(statusReads()).toBe(2);
  });
});

describe("webCarriersOwnAnswer", () => {
  const page = (status: number) =>
    new Response("<html></html>", {
      status,
      headers: { "Content-Type": "text/html; charset=utf-8" },
    });

  it("names the gateway's refusal of the session and its own pages", () => {
    expect(
      webCarriersOwnAnswer(new Response("", { status: 401 })),
    ).not.toBeNull();
    expect(webCarriersOwnAnswer(page(403))).toBe(
      "the workspace's gateway answered for itself (HTTP 403)",
    );
    expect(webCarriersOwnAnswer(page(503))).not.toBeNull();
  });

  it("leaves the workspace's own answers to the workspace", () => {
    expect(webCarriersOwnAnswer(jsonResponse({}))).toBeNull();
    expect(
      webCarriersOwnAnswer(jsonResponse({ code: "SETUP_RUNNING" }, 409)),
    ).toBeNull();
    expect(
      webCarriersOwnAnswer(jsonResponse({ detail: "Forbidden" }, 403)),
    ).toBeNull();
    expect(
      webCarriersOwnAnswer(jsonResponse({ detail: "down" }, 503)),
    ).toBeNull();
    // A shell from before the routes answers its own page.
    expect(webCarriersOwnAnswer(page(200))).toBeNull();
    expect(webCarriersOwnAnswer(page(404))).toBeNull();
  });
});

describe("a workspace's routes over the web's reach", () => {
  const STATUS = {
    schema: 1,
    template_ref: "minds-v9.9.9",
    operations: ["sharing.read"],
    compatibility: 1,
  };

  it("calls a route the workspace serves, from the page, with the handoff run first", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.shellAnswer = (request) =>
      request.url.endsWith("/api/workspace/status")
        ? jsonResponse(STATUS)
        : jsonResponse({ grants: [] });
    const routes = createWebWorkspaceRoutes(
      reach,
      { onNewerWorkspace: () => undefined },
      clock.now,
    );

    const call = await after(
      clock,
      HANDOFF_ASK_INTERVAL_MS,
      routes.call(id, {
        operation: "sharing.read",
        method: "GET",
        path: "/api/workspace/sharing",
      }),
    );

    expect(call).toMatchObject({ reach: "SERVED", answer: { grants: [] } });
    expect(gateway.framesOpened).toHaveLength(1);
  });

  it("hands on each answer a workspace gives of its backup state, and none when the read was not answered", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "OWNER";
    const state = {
      destination: "IMBUE_CLOUD",
      setup: {
        state: "READY",
        detail: "",
        started_at: null,
        finished_at: null,
        retry_at: null,
      },
      is_configured: true,
      is_verification_enabled: true,
      repository: "rest:https://backups.example.com/u/w/",
      credentials_digest: "ab".repeat(32),
      lease: null,
    };
    let backups: Response = jsonResponse(state);
    gateway.shellAnswer = (request) =>
      request.url.endsWith("/api/workspace/status")
        ? jsonResponse({ ...STATUS, operations: ["backups.read"] })
        : backups.clone();
    const heard: unknown[] = [];
    const routes = createWebWorkspaceRoutes(
      reach,
      {
        onNewerWorkspace: () => undefined,
        onBackupsRead: (workspaceId, read) => heard.push([workspaceId, read]),
      },
      clock.now,
    );
    const read = () =>
      routes.call(id, {
        operation: "backups.read",
        method: "GET",
        path: "/api/workspace/backups",
      });

    await read();
    // A workspace that says nothing of its runs or its settings is heard as
    // saying nothing of them.
    expect(heard).toEqual([[id, { ...state, runs: null, settings: null }]]);

    // A workspace that fails the read, or answers something that is no
    // backup state, has said nothing of the credentials it uses.
    backups = jsonResponse({ detail: "boom" }, 500);
    await read();
    backups = jsonResponse({ destination: "SOMEWHERE_NEW" });
    await read();
    gateway.isUp = false;
    await read();
    expect(heard).toHaveLength(1);
  });

  it("says the tab is behind when a workspace's status reads as too new, whoever asked for it", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "OWNER";
    gateway.shellAnswer = () => jsonResponse({ ...STATUS, compatibility: 2 });
    let behindCount = 0;
    const routes = createWebWorkspaceRoutes(
      reach,
      {
        onNewerWorkspace: () => {
          behindCount += 1;
        },
      },
      clock.now,
    );

    expect((await routes.status(id, { isFresh: true })).isTooNew).toBe(true);

    expect(behindCount).toBe(1);
  });

  it("reads a workspace this browser cannot act on as one that was not reached, with why", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.onFrame = () => undefined;
    const routes = createWebWorkspaceRoutes(
      reach,
      { onNewerWorkspace: () => undefined },
      clock.now,
    );

    const read = await after(clock, HANDOFF_LIMIT_MS, routes.status(id));

    expect(read).toEqual({
      reach: "NOT_REACHED",
      status: null,
      isTooNew: false,
      isLoginLapsed: false,
      failureDetail: UNSUPPORTED_BROWSER_SENTENCE,
    });
  });

  it("reads the gateway's own page as a workspace that was not reached", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "OWNER";
    gateway.shellAnswer = () =>
      new Response("<html>Starting up</html>", {
        status: 503,
        headers: { "Content-Type": "text/html" },
      });
    const routes = createWebWorkspaceRoutes(
      reach,
      { onNewerWorkspace: () => undefined },
      clock.now,
    );

    expect(await routes.status(id)).toMatchObject({
      reach: "NOT_REACHED",
      failureDetail: "the workspace's gateway answered for itself (HTTP 503)",
    });
  });
});

describe("the addresses learned", () => {
  it("are kept as they are read, taken when handed over, and dropped when a workspace is forgotten", async () => {
    const { reach, gateway, id, machine } = world();
    gateway.session = "OWNER";
    expect(reach.addresses.get(id)).toBeNull();

    await reach.probe(id);
    expect(reach.addresses.get(id)).toEqual({
      hostId: machine.host_id,
      domain: WORKSPACE_DOMAIN,
      entryLabel: SHELL_LABEL,
    });

    const learned = {
      hostId: "host-ff",
      domain: "other.example",
      entryLabel: "shell-1",
    };
    reach.addresses.learn("agent-ff", learned);
    expect([...reach.addresses.all().keys()]).toEqual([id, "agent-ff"]);

    reach.forget(id);
    expect(reach.addresses.get(id)).toBeNull();
    expect(reach.addresses.get("agent-ff")).toEqual(learned);
  });

  it("are asked at with no request to the connector when handed over, until the connector is asked again", async () => {
    const { reach, gateway, connector, clock, id, machine } = world();
    gateway.session = "OWNER";
    // What the share of a workspace just created says, until its tunnel has
    // claimed a label.
    connector.shares.set(machine.host_id, {
      state: "active",
      workspace_domain: WORKSPACE_DOMAIN,
      entry_label: null,
    });
    const statusLine = `GET /shares/${machine.host_id}/status`;
    const statusReads = () =>
      connector.lines().filter((line) => line === statusLine).length;
    reach.addresses.learn(id, {
      hostId: machine.host_id,
      domain: WORKSPACE_DOMAIN,
      entryLabel: SHELL_LABEL,
    });

    expect((await reach.ensureOwner(id)).isOwner).toBe(true);
    expect(statusReads()).toBe(0);
    expect(gateway.lines()).toEqual([`GET ${SHELL_ORIGIN}/_health`]);

    await clock.advance(SHARE_ADDRESS_KEPT_MS);
    expect(refusalOf(await reach.ensureOwner(id)).state).toBe("NOT_ANSWERING");
    expect(statusReads()).toBe(1);
  });
});

describe("the machine origin's fetcher", () => {
  const SIGNED_HEADERS = {
    "Content-Type": "application/vnd.imbue.doorway-envelope",
    "Content-Digest": "sha-256=:AA==:",
    Signature: "sig1=:AA==:",
    "Signature-Input": "sig1=()",
    "X-Exec-Audience": "vm:host-1",
    "X-Exec-Public-Key": "ssh-ed25519 AAAA",
  };

  function signedAnswer(status = 200): Response {
    return new Response("{}", {
      status,
      headers: {
        "Content-Type": "application/vnd.imbue.doorway-envelope",
        "Content-Digest": "sha-256=:BB==:",
        Signature: "sig1=:BB==:",
        "Signature-Input": "sig1=()",
      },
    });
  }

  it("sends a signed request to the origin the gateway names for the machine, with the owner's session", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    gateway.serveMachine(() => signedAnswer());

    const response = await reach.machineFetcher(id)("/doorway/v1/signed", {
      method: "POST",
      headers: SIGNED_HEADERS,
      body: "{}",
    });

    const sent = gateway.sent[gateway.sent.length - 1];
    expect(sent.url).toBe(`${MACHINE_ORIGIN}/doorway/v1/signed`);
    expect(sent.init.credentials).toBe("include");
    expect(sent.init.mode).toBe("cors");
    expect(Object.fromEntries(new Headers(sent.init.headers))).toEqual(
      Object.fromEntries(new Headers(SIGNED_HEADERS)),
    );
    // The answer's own signature is what its caller verifies it by.
    expect(response.headers.get("Content-Digest")).toBe("sha-256=:BB==:");
    expect(response.headers.get("Signature")).toBe("sig1=:BB==:");
    expect(response.headers.get("Signature-Input")).toBe("sig1=()");
  });

  it("names the machine origin of an owner's workspace, and none for a gateway that lists no machine", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";

    const without = await reach.ensureOwner(id);
    gateway.serveMachine(() => signedAnswer());
    const withMachine = await reach.ensureOwner(id);

    expect(without).toMatchObject({ isOwner: true, machineOrigin: null });
    expect(withMachine).toMatchObject({
      isOwner: true,
      machineOrigin: MACHINE_ORIGIN,
    });
  });

  it("refuses with no machine origin for a gateway that names none, and sends nothing", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";

    await expect(
      reach.machineFetcher(id)("/doorway/v1/signed/key"),
    ).rejects.toBeInstanceOf(NoMachineOriginError);
    // Whatever origin it might have gone to: the gateway was asked who this is, and nothing else.
    expect(gateway.sent).toHaveLength(gateway.healthAskCount());
  });

  it("finds the machine origin without sending the machine anything, and asks the gateway once for it and a request after", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    gateway.serveMachine(() => signedAnswer());

    const origin = await reach.findMachineOrigin(id);
    const asksAfterFinding = gateway.healthAskCount();
    await reach.machineFetcher(id)("/doorway/v1/signed/key");

    expect(origin).toBe(MACHINE_ORIGIN);
    expect(asksAfterFinding).toBe(1);
    expect(gateway.healthAskCount()).toBe(1);
  });

  it("finds no machine origin for a gateway that names none", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";

    await expect(reach.findMachineOrigin(id)).rejects.toBeInstanceOf(
      NoMachineOriginError,
    );
  });

  it("refuses with no machine origin for a workspace with no web access", async () => {
    const { reach, connector, machine, id } = world();
    connector.shares.delete(machine.host_id);

    await expect(
      reach.machineFetcher(id)("/doorway/v1/signed/key"),
    ).rejects.toBeInstanceOf(NoMachineOriginError);
  });

  it("refuses as a workspace that was not reached, and not as one with no machine origin, when nothing answers", async () => {
    const { reach, gateway, id } = world();
    gateway.isUp = false;

    const failed = await reach
      .machineFetcher(id)("/doorway/v1/signed/key")
      .then(
        () => null,
        (error: unknown) => error,
      );

    expect(failed).toBeInstanceOf(Error);
    expect(failed).not.toBeInstanceOf(NoMachineOriginError);
  });

  it.each(["PUT", "DELETE"])(
    "takes no %s request, which the gateway does not admit for the machine",
    async (method) => {
      const { reach, gateway, id } = world();
      gateway.session = "OWNER";
      gateway.serveMachine(() => signedAnswer());

      await expect(
        reach.machineFetcher(id)("/doorway/v1/signed", { method }),
      ).rejects.toThrow(
        `a workspace takes no ${method} request from this page`,
      );
    },
  );

  it("takes no header the gateway does not admit for the machine, and takes the signed ones the shell's fetcher refuses", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    gateway.serveMachine(() => signedAnswer());

    await expect(
      reach.machineFetcher(id)("/doorway/v1/signed", {
        method: "POST",
        headers: { ...SIGNED_HEADERS, Authorization: "Bearer x" },
      }),
    ).rejects.toThrow(
      "a workspace takes no authorization header from this page",
    );
    await expect(
      reach.shellFetcher(id)("/api/workspace/status", {
        headers: { Signature: "sig1=:AA==:" },
      }),
    ).rejects.toThrow("a workspace takes no signature header from this page");
  });

  it("runs the handoff once more on the gateway's 401, and sends the request once more", async () => {
    const { reach, gateway, clock, id } = world();
    gateway.session = "OWNER";
    gateway.serveMachine(() => signedAnswer());
    await reach.machineFetcher(id)("/doorway/v1/signed/key");
    // The session lapsed: the gateway refuses it until the handoff has run.
    gateway.session = "NONE";

    const response = await after(
      clock,
      HANDOFF_ASK_INTERVAL_MS,
      reach.machineFetcher(id)("/doorway/v1/signed/key"),
    );

    expect(response.status).toBe(200);
    expect(gateway.framesOpened).toHaveLength(1);
    expect(
      gateway
        .lines()
        .filter(
          (line) => line === `GET ${MACHINE_ORIGIN}/doorway/v1/signed/key`,
        ),
    ).toHaveLength(3);
  });

  it("hands back the doorway's own 401, which refuses a signature and not the session", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    gateway.serveMachine(
      () =>
        new Response(JSON.stringify({ code: "CLOCK_REFUSED", now: 1 }), {
          status: 401,
          headers: { "Content-Type": "application/vnd.imbue.doorway-refusal" },
        }),
    );

    const response = await reach.machineFetcher(id)("/doorway/v1/signed/key");

    expect(response.status).toBe(401);
    expect(gateway.framesOpened).toEqual([]);
    expect(
      gateway.lines().filter((line) => line.includes(MACHINE_ORIGIN)),
    ).toHaveLength(1);
  });

  it("gives a request to the machine the minute a request to the workspace's routes is given", async () => {
    const clock = new FakeClock();
    const connector = new FakeConnector(clock);
    const machine = connector.addMachine("garden");
    const limits: number[] = [];
    const reach = createWorkspaceReach({
      accountId: () => OWNER_USER_ID,
      connector: connector.fetcher,
      hostIdOf: async () => machine.host_id,
      fetchWorkspace: (url) =>
        Promise.resolve(
          url.endsWith("/_health")
            ? jsonResponse({
                owner: true,
                backend: "ok",
                services: { machine: "machine-1" },
              })
            : signedAnswer(),
        ),
      askLimit: (milliseconds) => {
        limits.push(milliseconds);
        return new AbortController().signal;
      },
      now: clock.now,
    });

    await reach.machineFetcher(machine.agent_id)("/doorway/v1/signed/key");

    expect(limits).toEqual([HEALTH_ASK_LIMIT_MS, WORKSPACE_REQUEST_LIMIT_MS]);
  });

  it("uses no label of the gateway's that could name another host", async () => {
    const { reach, gateway, id } = world();
    gateway.session = "OWNER";
    gateway.serviceLabels = {
      ...SERVICE_LABELS,
      machine: "evil.example.com/x",
    };

    await expect(
      reach.machineFetcher(id)("/doorway/v1/signed/key"),
    ).rejects.toBeInstanceOf(NoMachineOriginError);
  });
});
