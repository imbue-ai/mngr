import { describe, expect, it } from "vitest";
import {
  doorwayStatusResponse,
  forwardedResponse,
  isMachineStatusRequest,
  jsonResponse,
  noDoorwayResponse,
  platformOverFetch,
} from "../../../testing";
import { requireComputer } from "../../adapter";
import {
  machineCatalog,
  machineSnapshot,
  machineUpdate,
  permissionRequest,
} from "../../machine/fixtures.testing";
import { PASSTHROUGH_HEADER } from "../transport";

const AGENT = "agent-" + "d".repeat(32);
const DOORWAY = `/ui/api/passthrough/machine/${AGENT}/doorway/v1`;
const BACKEND = `/ui/api/workspaces/${AGENT}/machine`;

interface Sent {
  path: string;
  method: string;
  body: unknown;
  isPassthrough: boolean;
  isKeptAlive: boolean;
}

/** The desktop's machine client over a backend that records each request.
 * `status` answers each read of the doorway's status in turn, the last one
 * again once they run out; `answer` answers everything else. */
function harness(
  status: (() => Response)[],
  answer: (sent: Sent) => Response | Promise<Response> = () => forwardedResponse(machineSnapshot()),
) {
  const sent: Sent[] = [];
  let statusReads = 0;
  const platform = platformOverFetch(async (path, init) => {
    if (isMachineStatusRequest(path)) {
      const respond = status[Math.min(statusReads, status.length - 1)];
      statusReads += 1;
      return respond();
    }
    const request: Sent = {
      path,
      method: init?.method ?? "GET",
      body: typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : null,
      isPassthrough: new Headers(init?.headers).get(PASSTHROUGH_HEADER) === "1",
      isKeptAlive: init?.keepalive === true,
    };
    sent.push(request);
    return answer(request);
  });
  return { machine: platform.machine, computer: requireComputer(platform), sent, statusReads: () => statusReads };
}

const serving = (...operations: string[]) => () => doorwayStatusResponse(operations);

describe("where the desktop sends a machine's operation", () => {
  it("sends it to the doorway when the status names it", async () => {
    const { machine, sent } = harness([serving("snapshot")]);

    const result = await machine.state.snapshot(AGENT);

    expect(result).toEqual({ ok: true, status: 200, body: machineSnapshot() });
    expect(sent).toEqual([
      { path: `${DOORWAY}/snapshot`, method: "GET", body: null, isPassthrough: true, isKeptAlive: false },
    ]);
  });

  it("sends it to the backend when the status does not name it", async () => {
    const { machine, sent } = harness([serving("catalog")], () => jsonResponse(machineSnapshot()));

    const result = await machine.state.snapshot(AGENT);

    expect(result.ok).toBe(true);
    expect(sent.map((request) => `${request.method} ${request.path}`)).toEqual([`GET ${BACKEND}/snapshot`]);
    expect(sent[0].isPassthrough).toBe(false);
  });

  it("sends it to the backend for a machine that runs no doorway", async () => {
    const { machine, sent } = harness([noDoorwayResponse], () => jsonResponse(machineCatalog()));

    const result = await machine.state.catalog(AGENT);

    expect(result).toEqual({ ok: true, status: 200, body: machineCatalog() });
    expect(sent.map((request) => request.path)).toEqual([`${BACKEND}/catalog`]);
  });

  it("sends the same body to either, under the operation's path", async () => {
    const change = { scope: "slack-api", account: "", permission: "slack-chat-read", is_enabled: true };
    const answer = (): Response => forwardedResponse({ snapshot: machineSnapshot() });
    const throughDoorway = harness([serving("policy.toggle")], answer);
    const throughBackend = harness([noDoorwayResponse], answer);

    await throughDoorway.machine.policy.toggle(AGENT, change);
    await throughBackend.machine.policy.toggle(AGENT, change);

    expect(throughDoorway.sent).toEqual([
      { path: `${DOORWAY}/policy/toggle`, method: "POST", body: change, isPassthrough: true, isKeptAlive: false },
    ]);
    expect(throughBackend.sent).toEqual([
      { path: `${BACKEND}/policy/toggle`, method: "POST", body: change, isPassthrough: false, isKeptAlive: false },
    ]);
  });

  it("chooses for each operation by itself", async () => {
    const { machine, sent } = harness([serving("snapshot", "policy.grant")], (request) =>
      request.path.endsWith("/snapshot")
        ? forwardedResponse(machineSnapshot())
        : forwardedResponse({ snapshot: machineSnapshot() }),
    );

    await machine.state.snapshot(AGENT);
    await machine.policy.grant(AGENT, { scope: "slack-api", account: "", permissions: ["any"] });
    await machine.policy.revoke(AGENT, { service: "slack", account: "" });

    expect(sent.map((request) => request.path)).toEqual([
      `${DOORWAY}/snapshot`,
      `${DOORWAY}/policy/grant`,
      `${BACKEND}/policy/revoke`,
    ]);
  });

  it("reads a machine's status once, and keeps it", async () => {
    const withDoorway = harness([serving("snapshot")]);
    const withoutDoorway = harness([noDoorwayResponse], () => jsonResponse(machineSnapshot()));

    for (const { machine } of [withDoorway, withoutDoorway]) {
      await Promise.all([machine.state.snapshot(AGENT), machine.state.snapshot(AGENT)]);
      await machine.state.snapshot(AGENT);
    }

    expect(withDoorway.statusReads()).toBe(1);
    expect(withoutDoorway.statusReads()).toBe(1);
  });

  it("keeps each machine's status apart", async () => {
    const other = "agent-" + "e".repeat(32);
    const { machine, statusReads } = harness([serving("snapshot")]);

    await machine.state.snapshot(AGENT);
    await machine.state.snapshot(other);

    expect(statusReads()).toBe(2);
  });
});

describe("a machine that changed since its status was read", () => {
  it("follows a machine that no longer runs a doorway to the backend", async () => {
    const { machine, sent, statusReads } = harness([serving("snapshot"), noDoorwayResponse], (request) =>
      request.isPassthrough ? noDoorwayResponse() : jsonResponse(machineSnapshot()),
    );

    const result = await machine.state.snapshot(AGENT);

    expect(result.ok).toBe(true);
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/snapshot`, `${BACKEND}/snapshot`]);
    expect(statusReads()).toBe(2);
  });

  it("follows a doorway that stopped serving the operation to the backend", async () => {
    const { machine, sent } = harness([serving("snapshot"), serving()], (request) =>
      request.isPassthrough
        ? forwardedResponse({ code: "NOT_FOUND", error: "No such operation.", detail: null }, 404)
        : jsonResponse(machineSnapshot()),
    );

    const result = await machine.state.snapshot(AGENT);

    expect(result.ok).toBe(true);
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/snapshot`, `${BACKEND}/snapshot`]);
  });

  it("sends the operation once more, and no more, to a doorway that still names it", async () => {
    const notFound = { code: "NOT_FOUND", error: "No such operation.", detail: null };
    const { machine, sent, statusReads } = harness([serving("snapshot")], () => forwardedResponse(notFound, 404));

    const result = await machine.state.snapshot(AGENT);

    expect(result).toEqual({ ok: false, status: 404, body: notFound, answeredBy: "upstream" });
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/snapshot`, `${DOORWAY}/snapshot`]);
    expect(statusReads()).toBe(2);
  });

  it("keeps what it then read", async () => {
    const { machine, sent, statusReads } = harness([serving("snapshot"), noDoorwayResponse], (request) =>
      request.isPassthrough ? noDoorwayResponse() : jsonResponse(machineSnapshot()),
    );

    await machine.state.snapshot(AGENT);
    await machine.state.snapshot(AGENT);

    expect(sent.map((request) => request.path)).toEqual([
      `${DOORWAY}/snapshot`,
      `${BACKEND}/snapshot`,
      `${BACKEND}/snapshot`,
    ]);
    expect(statusReads()).toBe(2);
  });

  it("does not read the status again for a refusal of the operation itself", async () => {
    const refusal = { code: "UNKNOWN_SERVICE", error: "No such service.", detail: null };
    const { machine, sent, statusReads } = harness([serving("policy.revoke")], () => forwardedResponse(refusal, 404));

    const result = await machine.policy.revoke(AGENT, { service: "nope", account: "" });

    expect(result).toEqual({ ok: false, status: 404, body: refusal, answeredBy: "upstream" });
    expect(sent).toHaveLength(1);
    expect(statusReads()).toBe(1);
  });
});

describe("a machine that came to serve an operation since its status was read", () => {
  const change = { scope: "slack-api", account: "", permission: "slack-chat-read", is_enabled: true };
  const ownedByMachine = {
    code: "OPERATION_OWNED_BY_MACHINE",
    error: "The machine's doorway makes this change, through an operation it names.",
    detail: "Nothing was sent to the machine of host host-1: it names the operation policy.route",
  };
  const answer = (request: Sent): Response =>
    request.isPassthrough ? forwardedResponse({ snapshot: machineSnapshot() }) : jsonResponse(ownedByMachine, 409);

  it("follows it to the doorway when the backend answers that the machine makes the change", async () => {
    const { machine, sent, statusReads } = harness([noDoorwayResponse, serving("policy.toggle")], answer);

    const result = await machine.policy.toggle(AGENT, change);
    const later = await machine.policy.toggle(AGENT, change);

    expect(result).toEqual({ ok: true, status: 200, body: { snapshot: machineSnapshot() } });
    expect(later.ok).toBe(true);
    expect(sent.map((request) => request.path)).toEqual([
      `${BACKEND}/policy/toggle`,
      `${DOORWAY}/policy/toggle`,
      `${DOORWAY}/policy/toggle`,
    ]);
    expect(statusReads()).toBe(2);
  });

  it("reads the status between the backend's answer and the doorway's", async () => {
    const order: string[] = [];
    const platform = platformOverFetch(async (path) => {
      if (isMachineStatusRequest(path)) {
        order.push("status");
        return order.length === 1 ? doorwayStatusResponse([]) : doorwayStatusResponse(["policy.toggle"]);
      }
      const isDoorway = path.startsWith(DOORWAY);
      order.push(isDoorway ? "doorway" : "backend");
      return isDoorway ? forwardedResponse({ snapshot: machineSnapshot() }) : jsonResponse(ownedByMachine, 409);
    });

    await platform.machine.policy.toggle(AGENT, change);

    expect(order).toEqual(["status", "backend", "status", "doorway"]);
  });

  it("answers the backend's refusal when the status still does not name the operation", async () => {
    const { machine, sent, statusReads } = harness([serving("snapshot")], answer);

    const result = await machine.policy.toggle(AGENT, change);

    expect(result).toEqual({ ok: false, status: 409, body: ownedByMachine, answeredBy: "backend" });
    expect(sent.map((request) => request.path)).toEqual([`${BACKEND}/policy/toggle`]);
    expect(statusReads()).toBe(2);
  });

  it("does not follow the same answer from a doorway", async () => {
    const { machine, sent, statusReads } = harness([serving("policy.toggle")], () =>
      forwardedResponse(ownedByMachine, 409),
    );

    const result = await machine.policy.toggle(AGENT, change);

    expect(result.ok).toBe(false);
    expect(sent).toHaveLength(1);
    expect(statusReads()).toBe(1);
  });
});

describe("two operations that find a machine changed at the same moment", () => {
  it("share the one new reading of its status", async () => {
    const notFound = { code: "NOT_FOUND", error: "No such operation.", detail: null };
    const { machine, sent, statusReads } = harness([serving("snapshot", "catalog"), noDoorwayResponse], (request) => {
      if (request.isPassthrough) return forwardedResponse(notFound, 404);
      return jsonResponse(request.path.endsWith("/snapshot") ? machineSnapshot() : machineCatalog());
    });

    const [snapshot, catalog] = await Promise.all([machine.state.snapshot(AGENT), machine.state.catalog(AGENT)]);

    expect([snapshot.ok, catalog.ok]).toEqual([true, true]);
    expect(sent.map((request) => request.path)).toEqual([
      `${DOORWAY}/snapshot`,
      `${DOORWAY}/catalog`,
      `${BACKEND}/snapshot`,
      `${BACKEND}/catalog`,
    ]);
    expect(statusReads()).toBe(2);
  });
});

describe("a machine whose status could not be read", () => {
  const unreachable = (): Response =>
    jsonResponse({ error: "Couldn't reach this workspace's machine.", code: "UPSTREAM_UNREACHABLE" }, 502);

  it("answers that failure and sends nothing", async () => {
    const { machine, sent } = harness([unreachable]);

    const result = await machine.state.snapshot(AGENT);

    expect(result).toEqual({
      ok: false,
      status: 502,
      body: { error: "Couldn't reach this workspace's machine.", code: "UPSTREAM_UNREACHABLE" },
      answeredBy: "backend",
    });
    expect(sent).toEqual([]);
  });

  it("asks again with the next operation", async () => {
    const { machine, sent, statusReads } = harness([unreachable, serving("snapshot")]);

    await machine.state.snapshot(AGENT);
    const result = await machine.state.snapshot(AGENT);

    expect(result.ok).toBe(true);
    expect(statusReads()).toBe(2);
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/snapshot`]);
  });
});

describe("the status the desktop chose by", () => {
  it("is answered as it was read, without asking the doorway again", async () => {
    const serving = { state: "SERVING", reason: null };
    const { machine, statusReads } = harness([
      () => doorwayStatusResponse(["snapshot"], { role: "desktop", agent_listener: serving }),
    ]);

    await machine.state.snapshot(AGENT);
    const kept = await machine.doorway.keptStatus(AGENT);

    expect(kept.ok && [kept.body.role, kept.body.agent_listener]).toEqual(["desktop", serving]);
    expect(statusReads()).toBe(1);
  });

  it("is read when the desktop holds none, and then chosen by", async () => {
    const { machine, sent, statusReads } = harness([serving("snapshot")]);

    const kept = await machine.doorway.keptStatus(AGENT);
    await machine.state.snapshot(AGENT);

    expect(kept.ok && kept.body.operations).toEqual(["snapshot"]);
    expect(statusReads()).toBe(1);
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/snapshot`]);
  });

  it("is the refusal of a machine that runs no doorway", async () => {
    const { machine, statusReads } = harness([noDoorwayResponse]);

    const first = await machine.doorway.keptStatus(AGENT);
    const second = await machine.doorway.keptStatus(AGENT);

    expect(first).toMatchObject({ ok: false, status: 409, body: { code: "NO_DOORWAY" } });
    expect(second).toEqual(first);
    expect(statusReads()).toBe(1);
  });
});

describe("the read of the update of a machine's own software, on the desktop", () => {
  it("goes to the machine's doorway, by the doorway's own path", async () => {
    const held = machineUpdate();
    const { machine, sent } = harness([serving("update")], () => forwardedResponse(held));

    const read = await machine.update.read(AGENT);

    expect(read).toEqual({ ok: true, status: 200, body: held });
    expect(sent).toEqual([
      { path: `${DOORWAY}/update`, method: "GET", body: null, isPassthrough: true, isKeptAlive: false },
    ]);
  });

  it("is never sent to the backend, which answers no such read", async () => {
    const refusal = { error: "This workspace's machine runs no doorway", code: "NO_DOORWAY" };
    const { machine, sent } = harness([noDoorwayResponse], () => jsonResponse(refusal, 409));

    const read = await machine.update.read(AGENT);

    expect(read).toMatchObject({ ok: false, status: 409, body: { code: "NO_DOORWAY" } });
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/update`]);
  });
});

describe("a kept status that names another version than a read of the machine's update", () => {
  const on = (version: string, ...operations: string[]) => () =>
    doorwayStatusResponse(operations, { package_version: version });
  const answering = (version: string) => (request: Sent) =>
    request.path.endsWith("/update")
      ? forwardedResponse(machineUpdate({ installed_version: version }))
      : forwardedResponse(machineSnapshot());

  it("is dropped, so the next ask reads it again and an operation is chosen by what it then names", async () => {
    const { machine, sent, statusReads } = harness(
      [on("0.2.0", "update"), on("0.3.0", "update", "snapshot")],
      answering("0.3.0"),
    );
    await machine.state.snapshot(AGENT);

    await machine.update.read(AGENT);
    // Nothing is read until something asks.
    expect(statusReads()).toBe(1);
    const kept = await machine.doorway.keptStatus(AGENT);
    await machine.state.snapshot(AGENT);

    expect(kept.ok && kept.body.package_version).toBe("0.3.0");
    expect(statusReads()).toBe(2);
    // The operation the first status left out went to the backend, and goes to the doorway now.
    expect(sent.map((request) => request.path)).toEqual([
      `${BACKEND}/snapshot`,
      `${DOORWAY}/update`,
      `${DOORWAY}/snapshot`,
    ]);
  });

  it("is kept while the read names the version it names", async () => {
    const { machine, statusReads } = harness([on("0.2.0", "update")], answering("0.2.0"));
    await machine.doorway.keptStatus(AGENT);

    await machine.update.read(AGENT);
    await machine.doorway.keptStatus(AGENT);

    expect(statusReads()).toBe(1);
  });

  it("is kept when the read was not answered", async () => {
    const { machine, statusReads } = harness([on("0.2.0", "update")], () =>
      jsonResponse({ error: "The machine did not answer.", code: "UPSTREAM_UNREACHABLE" }, 502),
    );
    await machine.doorway.keptStatus(AGENT);

    const read = await machine.update.read(AGENT);
    await machine.doorway.keptStatus(AGENT);

    expect(read.ok).toBe(false);
    expect(statusReads()).toBe(1);
  });

  it("is not asked for by a read that finds none kept", async () => {
    const { machine, statusReads } = harness([on("0.2.0", "update")], answering("0.3.0"));

    await machine.update.read(AGENT);

    expect(statusReads()).toBe(0);
  });
});

describe("a kept status that says the agent listener is not serving", () => {
  const listener = (state: string) => () =>
    doorwayStatusResponse(["snapshot"], {
      role: "desktop",
      agent_listener: { state, reason: state === "SERVING" ? null : "LISTEN_FAILED" },
    });

  it("is read again each time it is asked for, so a listener that came up is seen", async () => {
    const { machine, statusReads } = harness([listener("NOT_SERVING"), listener("NOT_SERVING"), listener("SERVING")]);

    const first = await machine.doorway.keptStatus(AGENT);
    const second = await machine.doorway.keptStatus(AGENT);
    const third = await machine.doorway.keptStatus(AGENT);
    const fourth = await machine.doorway.keptStatus(AGENT);

    expect([first, second, third, fourth].map((status) => status.ok && status.body.agent_listener.state)).toEqual([
      "NOT_SERVING",
      "NOT_SERVING",
      "SERVING",
      "SERVING",
    ]);
    // The read that found none held is not followed by another, and a serving listener is kept.
    expect(statusReads()).toBe(3);
  });

  it("is not read again for an operation, which is chosen by the operations it names", async () => {
    const { machine, statusReads } = harness([listener("NOT_SERVING")]);

    await machine.state.snapshot(AGENT);
    await machine.state.snapshot(AGENT);

    expect(statusReads()).toBe(1);
  });

  it("is read once for callers that ask at the same moment", async () => {
    const { machine, statusReads } = harness([listener("NOT_SERVING")]);
    await machine.doorway.keptStatus(AGENT);

    await Promise.all([machine.doorway.keptStatus(AGENT), machine.doorway.keptStatus(AGENT)]);

    expect(statusReads()).toBe(2);
  });

  it("is not read again by a caller that asked while the reading it holds was on its way", async () => {
    const { machine, statusReads } = harness([listener("NOT_SERVING")]);

    const [, kept] = await Promise.all([machine.state.snapshot(AGENT), machine.doorway.keptStatus(AGENT)]);

    expect(kept.ok && kept.body.agent_listener.state).toBe("NOT_SERVING");
    expect(statusReads()).toBe(1);
  });

  it("is asked for again by the next operation when the new read was not answered", async () => {
    const unanswered = (): Response => jsonResponse({ error: "unreachable", code: "UPSTREAM_UNREACHABLE" }, 502);
    const { machine, sent, statusReads } = harness([listener("NOT_SERVING"), unanswered, listener("SERVING")]);
    await machine.doorway.keptStatus(AGENT);

    const reread = await machine.doorway.keptStatus(AGENT);
    await machine.state.snapshot(AGENT);

    expect(reread.ok).toBe(false);
    expect(statusReads()).toBe(3);
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/snapshot`]);
  });
});

describe("an answer the front end cannot read", () => {
  it("is a failure, whichever answered it", async () => {
    const throughDoorway = harness([serving("snapshot")], () => forwardedResponse({ accounts: "none" }));
    const throughBackend = harness([noDoorwayResponse], () => jsonResponse({ snapshot: null }));

    const forwarded = await throughDoorway.machine.state.snapshot(AGENT);
    const answered = await throughBackend.machine.policy.revoke(AGENT, { service: "slack", account: "" });

    expect(forwarded.ok).toBe(false);
    expect(forwarded.status).toBe(502);
    expect(answered.ok).toBe(false);
    expect(answered.status).toBe(502);
  });
});

describe("the routes only the desktop has", () => {
  it("runs a sign-in, and ends one, through the backend whatever the doorway serves", async () => {
    const { machine, sent, statusReads } = harness([serving("credentials.add")], (request) =>
      request.path.endsWith("/cancel")
        ? jsonResponse({})
        : jsonResponse({ snapshot: machineSnapshot(), account: "me@example.com" }),
    );
    const signIn = { service: "slack", account: null, is_new_account: false, method: null };

    const signedIn = await machine.credentials.signIn(AGENT, signIn);
    const cancelled = await machine.credentials.cancelSignIn(AGENT);

    expect(signedIn.ok && signedIn.body.account).toBe("me@example.com");
    expect(cancelled.ok).toBe(true);
    expect(sent.map((request) => [request.method, request.path, request.body])).toEqual([
      ["POST", `${BACKEND}/credentials/sign-in`, signIn],
      ["POST", `${BACKEND}/credentials/sign-in/cancel`, {}],
    ]);
    expect(statusReads()).toBe(0);
  });


  it("lists every workspace's requests, and reads and resolves one under its workspace", async () => {
    const request = permissionRequest();
    const { machine, sent } = harness([serving()], (received) => {
      if (received.path === "/ui/api/requests") return jsonResponse({ requests: [request] });
      if (received.method === "GET") return jsonResponse({ request, detail: null });
      return jsonResponse({});
    });
    const denial = { verdict: "DENIED" as const, notice: "Your request was denied. (resolution: denied, request_id: req-1)" };
    const approval = { verdict: "GRANTED" as const, notice: "Granted. (resolution: granted, request_id: req-1)" };

    const listed = await machine.requests.list();
    const read = await machine.requests.get(AGENT, "req-1");
    await machine.requests.resolve(AGENT, "req-1", denial);
    await machine.requests.resolve(AGENT, "req-1", approval);

    expect(listed).toEqual({ ok: true, status: 200, body: { requests: [request] } });
    expect(read).toEqual({ ok: true, status: 200, body: { request, detail: null } });
    expect(sent.map((received) => [received.method, received.path, received.body, received.isKeptAlive])).toEqual([
      ["GET", "/ui/api/requests", null, false],
      ["GET", `${BACKEND}/requests/req-1`, null, false],
      ["POST", `${BACKEND}/requests/req-1/resolve`, denial, true],
      ["POST", `${BACKEND}/requests/req-1/resolve`, approval, false],
    ]);
  });
});

describe("a service's route", () => {
  const route = { service: "slack", route: ["host-here", "self"] };

  it("is the machine's own operation where its status names it", async () => {
    const { machine, sent } = harness([serving("policy.route")], () =>
      forwardedResponse({ snapshot: machineSnapshot({ routes: [route] }) }),
    );

    const routed = await machine.policy.route(AGENT, route);

    expect(routed).toEqual({ ok: true, status: 200, body: { snapshot: machineSnapshot({ routes: [route] }) } });
    expect(sent).toEqual([
      { path: `${DOORWAY}/policy/route`, method: "POST", body: route, isPassthrough: true, isKeptAlive: false },
    ]);
  });

  it("is the backend's for a doorway that does not name it, which may answer no snapshot", async () => {
    const { machine, sent } = harness([serving("policy.grant")], () => jsonResponse({ snapshot: null }));

    const routed = await machine.policy.route(AGENT, route);

    expect(routed).toEqual({ ok: true, status: 200, body: { snapshot: null } });
    expect(sent.map((request) => [request.path, request.body, request.isPassthrough])).toEqual([
      [`${BACKEND}/policy/route`, route, false],
    ]);
  });

  it("is the backend's for a machine that runs no doorway", async () => {
    const { machine, sent } = harness([noDoorwayResponse], () => jsonResponse({ snapshot: machineSnapshot() }));

    const routed = await machine.policy.route(AGENT, route);

    expect(routed.ok).toBe(true);
    expect(sent.map((request) => request.path)).toEqual([`${BACKEND}/policy/route`]);
  });

  it("is refused as the machine refused it", async () => {
    const refusal = { code: "INVALID_ROUTE", error: "A route names no place twice.", detail: null };
    const { machine } = harness([serving("policy.route")], () => forwardedResponse(refusal, 422));

    const routed = await machine.policy.route(AGENT, { service: "slack", route: ["self", "self"] });

    expect(routed).toEqual({ ok: false, status: 422, body: refusal, answeredBy: "upstream" });
  });

  it("travels with a grant that names the computer to put first", async () => {
    const grant = { scope: "slack-api", account: "", permissions: ["any"], proxy_device_id: "host-here" };
    const { machine, sent } = harness([serving("policy.grant")], () =>
      forwardedResponse({ snapshot: machineSnapshot() }),
    );

    await machine.policy.grant(AGENT, grant);

    expect(sent.map((request) => [request.path, request.body])).toEqual([[`${DOORWAY}/policy/grant`, grant]]);
  });
});

describe("the requests a machine keeps", () => {
  const pending = {
    request_id: "req-1",
    agent_id: "agent-" + "f".repeat(8),
    kind: "file-sharing",
    payload: { path: "/home/me/notes" },
    rationale: "I need the notes.",
    created_at: "2026-11-28T00:54:44.270Z",
    devices: ["host-here"],
  };
  const verdict = {
    request_id: "req-0",
    agent_id: "agent-" + "f".repeat(8),
    kind: "predefined",
    verdict: "GRANTED",
    resolved_at: "2026-11-28T00:50:00.000Z",
  };

  it("are read from the machine's own doorway", async () => {
    const answer = { pending: [pending, { ...pending, request_id: "req-2", devices: "*" }], resolved: [verdict] };
    const { machine, sent } = harness([serving("requests", "requests.resolve")], () => forwardedResponse(answer));

    const listed = await machine.requests.listKept(AGENT);

    expect(listed).toEqual({ ok: true, status: 200, body: answer });
    expect(sent).toEqual([
      { path: `${DOORWAY}/requests`, method: "GET", body: null, isPassthrough: true, isKeptAlive: false },
    ]);
  });

  it("are given a verdict there, with the grant it writes, and a denial outlives the page", async () => {
    const { machine, sent } = harness([serving("requests", "requests.resolve")], () =>
      forwardedResponse({ snapshot: machineSnapshot(), verdict: "GRANTED" }),
    );
    const grant = { scope: "slack-api", account: "", permissions: ["slack-chat-read"], proxy_device_id: "host-here" };
    const approval = { request_id: "req-1", verdict: "GRANTED" as const, grant };
    const denial = { request_id: "req-1", verdict: "DENIED" as const };

    const approved = await machine.requests.resolveKept(AGENT, approval);
    await machine.requests.resolveKept(AGENT, denial);

    expect(approved.ok && approved.body.snapshot).toEqual(machineSnapshot());
    expect(sent).toEqual([
      { path: `${DOORWAY}/requests/resolve`, method: "POST", body: approval, isPassthrough: true, isKeptAlive: false },
      { path: `${DOORWAY}/requests/resolve`, method: "POST", body: denial, isPassthrough: true, isKeptAlive: true },
    ]);
  });

  it("are granted for a number of requests there, by the operation of its own", async () => {
    const { machine, sent } = harness([serving("requests", "requests.resolve", "requests.grant-limited")], () =>
      forwardedResponse({ snapshot: machineSnapshot(), verdict: "GRANTED" }),
    );
    const grant = { scope: "slack-api", account: "", permissions: ["slack-chat-read"] };
    const once = { request_id: "req-1", grant, use_limit: 1 };

    const granted = await machine.requests.grantKeptLimited(AGENT, once);

    expect(granted.ok && granted.body.snapshot).toEqual(machineSnapshot());
    expect(sent).toEqual([
      { path: `${DOORWAY}/requests/grant-limited`, method: "POST", body: once, isPassthrough: true, isKeptAlive: false },
    ]);
  });

  it("answer the verdict another client gave first as a refusal that carries it", async () => {
    const refusal = { code: "REQUEST_RESOLVED", error: "The request was already granted.", detail: null, verdict: "GRANTED" };
    const { machine } = harness([serving("requests.resolve")], () => forwardedResponse(refusal, 409));

    const denied = await machine.requests.resolveKept(AGENT, { request_id: "req-1", verdict: "DENIED" });

    expect(denied).toEqual({ ok: false, status: 409, body: refusal, answeredBy: "upstream" });
  });

  it("are asked of the doorway alone, whatever its status names, and of no backend", async () => {
    const notFound = { code: "NOT_FOUND", error: "No such operation.", detail: null };
    const { machine, sent, statusReads } = harness([serving("snapshot")], () => forwardedResponse(notFound, 404));

    const listed = await machine.requests.listKept(AGENT);
    const resolved = await machine.requests.resolveKept(AGENT, { request_id: "req-1", verdict: "DENIED" });

    expect(listed.ok).toBe(false);
    expect(resolved.ok).toBe(false);
    expect(sent.map((request) => request.path)).toEqual([`${DOORWAY}/requests`, `${DOORWAY}/requests/resolve`]);
    expect(statusReads()).toBe(0);
  });

  it("are a failure when the answer is not one the front end reads", async () => {
    const { machine } = harness([serving("requests")], (request) =>
      request.method === "GET"
        ? forwardedResponse({ pending: [{ ...pending, devices: "everyone" }], resolved: [] })
        : forwardedResponse({ verdict: "GRANTED" }),
    );

    const listed = await machine.requests.listKept(AGENT);
    const resolved = await machine.requests.resolveKept(AGENT, { request_id: "req-1", verdict: "GRANTED" });

    expect([listed.ok, listed.status]).toEqual([false, 502]);
    expect([resolved.ok, resolved.status]).toEqual([false, 502]);
  });

  it("keep the routes the user's computer answers for a machine that keeps none", async () => {
    const request = permissionRequest();
    const { machine, sent } = harness([serving("requests", "requests.resolve")], (received) =>
      received.method === "GET" ? jsonResponse({ request, detail: null }) : jsonResponse({}),
    );

    await machine.requests.get(AGENT, "req-1");
    await machine.requests.resolve(AGENT, "req-1", { verdict: "DENIED", notice: "Denied." });

    expect(sent.map((received) => received.path)).toEqual([
      `${BACKEND}/requests/req-1`,
      `${BACKEND}/requests/req-1/resolve`,
    ]);
  });
});

describe("the grants this computer keeps for a workspace", () => {
  const OWN = [{ name: "minds-file-server-read-host-here:/home/me/notes", is_granted: true, is_defined: true }];

  it("are read from the backend, whatever the machine's doorway serves", async () => {
    const { computer, sent, statusReads } = harness([serving("policy.route")], () =>
      jsonResponse({ own_permissions: OWN }),
    );

    const read = await computer.deviceGrants.get(AGENT);

    expect(read).toEqual({ ok: true, status: 200, body: { own_permissions: OWN } });
    expect(sent).toEqual([
      { path: `${BACKEND}/device-grants`, method: "GET", body: null, isPassthrough: false, isKeptAlive: false },
    ]);
    expect(statusReads()).toBe(0);
  });

  it("are no list for a machine whose policy still holds them", async () => {
    const { computer } = harness([noDoorwayResponse], () => jsonResponse({ own_permissions: null }));

    const read = await computer.deviceGrants.get(AGENT);

    expect(read).toEqual({ ok: true, status: 200, body: { own_permissions: null } });
  });

  it("are written through the backend, each change under its own route", async () => {
    const { computer, sent } = harness([serving("policy.route")], () =>
      jsonResponse({ snapshot: null, own_permissions: OWN }),
    );

    const shared = await computer.deviceGrants.sharePath(AGENT, { path: "/home/me/notes", access: "READ" });
    await computer.deviceGrants.stopSharingPath(AGENT, { path: "/home/me/notes" });
    await computer.deviceGrants.setOwnPermission(AGENT, { permission: "minds-workspaces-read", is_enabled: false });
    await computer.deviceGrants.setRouteAgreement(AGENT, { service: "slack", is_agreed: true });

    expect(shared).toEqual({ ok: true, status: 200, body: { snapshot: null, own_permissions: OWN } });
    expect(sent.map((request) => [request.method, request.path, request.body])).toEqual([
      ["POST", `${BACKEND}/device-grants/share-path`, { path: "/home/me/notes", access: "READ" }],
      ["POST", `${BACKEND}/device-grants/stop-sharing-path`, { path: "/home/me/notes" }],
      ["POST", `${BACKEND}/device-grants/set-own-permission`, { permission: "minds-workspaces-read", is_enabled: false }],
      ["POST", `${BACKEND}/device-grants/route-agreement`, { service: "slack", is_agreed: true }],
    ]);
  });

  it("answer the machine's snapshot, and no list, for a machine whose policy holds them", async () => {
    const { computer } = harness([noDoorwayResponse], () =>
      jsonResponse({ snapshot: machineSnapshot(), own_permissions: null }),
    );

    const shared = await computer.deviceGrants.sharePath(AGENT, { path: "/home/me/notes", access: "WRITE" });

    expect(shared.ok && shared.body).toEqual({ snapshot: machineSnapshot(), own_permissions: null });
  });

  it("are a failure when a write's answer says neither", async () => {
    const { computer } = harness([noDoorwayResponse], () => jsonResponse({ snapshot: null }));

    const shared = await computer.deviceGrants.sharePath(AGENT, { path: "/home/me/notes", access: "READ" });

    expect([shared.ok, shared.status]).toEqual([false, 502]);
  });
});
