import { describe, expect, it } from "vitest";
import { machineSnapshot } from "../platform/machine/fixtures.testing";
import type { MachineSnapshot } from "../platform/machine/operations";
import { buildRequestedProxy, decideProxy, describeRouteForAgent, proxyNoteFor } from "./requestedProxy";
import { NO_COMPUTER } from "./thisComputer";
import { thisComputer } from "./thisComputer.testing";

const THIS_DEVICE_ID = "desktop-this-2946";
const OTHER_DEVICE_ID = "desktop-other-8153";
const THIS_DESKTOP = { device_id: THIS_DEVICE_ID, is_this_computer: true };
const OTHER_DESKTOP = { device_id: OTHER_DEVICE_ID, is_this_computer: false };

const THIS_COMPUTER = thisComputer(THIS_DEVICE_ID);

/** A machine of the workspace's own, which is what lets its services be routed through a desktop. */
function ownMachine(slackRoute: string[] | null = null, overrides: Partial<MachineSnapshot> = {}): MachineSnapshot {
  return machineSnapshot({
    is_store_shared: false,
    routes: slackRoute === null ? [] : [{ service: "slack", route: slackRoute }],
    ...overrides,
  });
}

/** A workspace whose credentials live in this computer's store: no route can be set for it. */
const SHARED_STORE = machineSnapshot({ is_store_shared: true });

describe("a route spelled out for the agent", () => {
  it.each([
    { name: "one desktop", route: [THIS_DEVICE_ID], expected: `the desktop ${THIS_DEVICE_ID}` },
    { name: "the machine itself", route: ["self"], expected: "your machine itself" },
    {
      name: "desktops, then the machine",
      route: [THIS_DEVICE_ID, OTHER_DEVICE_ID, "self"],
      expected: `the desktop ${THIS_DEVICE_ID}, then the desktop ${OTHER_DEVICE_ID}, then your machine itself`,
    },
  ])("names each place in order: $name", ({ route, expected }) => {
    expect(describeRouteForAgent(route)).toBe(expected);
  });
});

describe("the sentence a grant's notice adds about the proxy", () => {
  it("names the service and where its requests now leave from", () => {
    const note = proxyNoteFor(
      { kind: "PUT_FIRST", route: [THIS_DEVICE_ID, "self"], currentRoute: ["self"] },
      "Slack",
    );

    expect(note).toBe(` Requests to Slack now leave from the desktop ${THIS_DEVICE_ID}, then your machine itself.`);
  });

  it("says the proxy changed nothing for a route that already names this computer", () => {
    const note = proxyNoteFor({ kind: "PUT_FIRST", route: null, currentRoute: [THIS_DEVICE_ID, "self"] }, "Slack");

    expect(note).toBe(
      ` Requests to Slack already leave from the desktop ${THIS_DEVICE_ID}, then your machine itself, so the ` +
        "proxy you asked for changed nothing.",
    );
  });

  it("gives the reason a proxy was not set up", () => {
    expect(proxyNoteFor({ kind: "NOT_SET_UP", reason: "the user turned it off." }, "Slack")).toBe(
      " The proxy you asked for was not set up: the user turned it off.",
    );
  });

  it("is empty for a request that asked for no proxy", () => {
    expect(proxyNoteFor({ kind: "NOT_ASKED" }, "Slack")).toBe("");
  });
});

describe("what the dialog draws the proxy switch from", () => {
  it("is this computer ahead of the machine for a service with no route yet", () => {
    expect(buildRequestedProxy(true, "slack", ownMachine(), THIS_COMPUTER)).toEqual({
      resulting_route: [THIS_DEVICE_ID, "self"],
      desktops: [THIS_DESKTOP],
    });
  });

  it.each([
    { name: "another desktop only", route: [OTHER_DEVICE_ID] },
    { name: "another desktop, then the machine", route: [OTHER_DEVICE_ID, "self"] },
  ])("is this computer ahead of the service's route of $name", ({ route }) => {
    expect(buildRequestedProxy(true, "slack", ownMachine(route), THIS_COMPUTER)).toEqual({
      resulting_route: [THIS_DEVICE_ID, ...route],
      desktops: [THIS_DESKTOP, OTHER_DESKTOP],
    });
  });

  it("does not list a desktop only another service's route names", () => {
    const snapshot = ownMachine(null, { routes: [{ service: "github", route: [OTHER_DEVICE_ID, "self"] }] });

    expect(buildRequestedProxy(true, "slack", snapshot, THIS_COMPUTER)).toEqual({
      resulting_route: [THIS_DEVICE_ID, "self"],
      desktops: [THIS_DESKTOP],
    });
  });

  it.each([
    { name: "alone", route: [THIS_DEVICE_ID] },
    { name: "first", route: [THIS_DEVICE_ID, OTHER_DEVICE_ID, "self"] },
    { name: "later", route: [OTHER_DEVICE_ID, THIS_DEVICE_ID] },
  ])("is nothing when the route already names this computer ($name)", ({ route }) => {
    expect(buildRequestedProxy(true, "slack", ownMachine(route), THIS_COMPUTER)).toBeNull();
  });

  it("is nothing when the request asks for no proxy", () => {
    expect(buildRequestedProxy(false, "slack", ownMachine(), THIS_COMPUTER)).toBeNull();
  });

  it("is nothing for a workspace with no machine of its own", () => {
    expect(buildRequestedProxy(true, "slack", SHARED_STORE, THIS_COMPUTER)).toBeNull();
  });

  it("is nothing on a computer with no device id", () => {
    expect(buildRequestedProxy(true, "slack", ownMachine(), NO_COMPUTER)).toBeNull();
  });
});

describe("what an approval does about the service's route", () => {
  it("changes nothing, and adds no sentence, for a request that asked for no proxy", () => {
    const decision = decideProxy(false, false, false, "slack", ownMachine(), THIS_COMPUTER, true);

    expect(decision).toEqual({ kind: "NOT_ASKED" });
    expect(proxyNoteFor(decision, "Slack")).toBe("");
  });

  it("puts this computer first when the switch was left on", () => {
    const decision = decideProxy(true, true, true, "slack", ownMachine(), THIS_COMPUTER, true);

    expect(decision).toEqual({ kind: "PUT_FIRST", route: [THIS_DEVICE_ID, "self"], currentRoute: ["self"] });
    expect(proxyNoteFor(decision, "Slack")).toBe(
      ` Requests to Slack now leave from the desktop ${THIS_DEVICE_ID}, then your machine itself.`,
    );
  });

  it("puts this computer ahead of the desktops the route already names", () => {
    const decision = decideProxy(true, true, true, "slack", ownMachine([OTHER_DEVICE_ID, "self"]), THIS_COMPUTER, true);

    expect(decision).toEqual({
      kind: "PUT_FIRST",
      route: [THIS_DEVICE_ID, OTHER_DEVICE_ID, "self"],
      currentRoute: [OTHER_DEVICE_ID, "self"],
    });
    expect(proxyNoteFor(decision, "Slack")).toBe(
      ` Requests to Slack now leave from the desktop ${THIS_DEVICE_ID}, then the desktop ${OTHER_DEVICE_ID},` +
        " then your machine itself.",
    );
  });

  it("tells the agent when the user turned the proxy off", () => {
    const decision = decideProxy(true, true, false, "slack", ownMachine(), THIS_COMPUTER, true);

    expect(decision.kind).toBe("NOT_SET_UP");
    expect(proxyNoteFor(decision, "Slack")).toBe(" The proxy you asked for was not set up: the user turned it off.");
  });

  it("sets no route when the dialog drew no switch for a route without this computer", () => {
    const decision = decideProxy(true, false, false, "slack", ownMachine([OTHER_DEVICE_ID]), THIS_COMPUTER, true);

    expect(decision.kind).toBe("NOT_SET_UP");
    expect(proxyNoteFor(decision, "Slack")).toBe(
      " The proxy you asked for was not set up: the approval dialog could not offer it. Ask again to set it up.",
    );
  });

  it("tells the agent its proxy needs a computer when the client that approved has none", () => {
    const decision = decideProxy(true, false, false, "slack", ownMachine(), NO_COMPUTER, false);

    expect(decision.kind).toBe("NOT_SET_UP");
    expect(proxyNoteFor(decision, "Slack")).toBe(
      " The proxy you asked for was not set up: the client the user approved from has no computer to send " +
        "requests through. The user can set it up by approving from Imbue Studio on a computer, so ask again " +
        "only if they say they are at one.",
    );
  });

  it("tells the agent its proxy was not set up for a workspace that cannot be routed", () => {
    const decision = decideProxy(true, false, false, "slack", SHARED_STORE, THIS_COMPUTER, true);

    expect(decision.kind).toBe("NOT_SET_UP");
    const note = proxyNoteFor(decision, "Slack");
    expect(note).toContain(
      " The proxy you asked for was not set up: This workspace does not run on a machine of its own",
    );
  });

  it("leaves a route that already names this computer as it is, and says the proxy changed nothing", () => {
    const route = [OTHER_DEVICE_ID, THIS_DEVICE_ID];

    const decision = decideProxy(true, false, false, "slack", ownMachine(route), THIS_COMPUTER, true);

    expect(decision).toEqual({ kind: "PUT_FIRST", route: null, currentRoute: route });
    expect(proxyNoteFor(decision, "Slack")).toBe(
      ` Requests to Slack already leave from the desktop ${OTHER_DEVICE_ID}, then the desktop ${THIS_DEVICE_ID},` +
        " so the proxy you asked for changed nothing.",
    );
  });

  it("leaves a route the machine already has this computer on as it is when the switch was left on", () => {
    const route = [THIS_DEVICE_ID, "self"];

    const decision = decideProxy(true, true, true, "slack", ownMachine(route), THIS_COMPUTER, true);

    expect(decision).toEqual({ kind: "PUT_FIRST", route: null, currentRoute: route });
  });

  it("stops the approval when the switch was left on for a workspace that can no longer have a proxy", () => {
    const decision = decideProxy(true, true, true, "slack", SHARED_STORE, THIS_COMPUTER, true);

    expect(decision).toEqual({
      kind: "NO_LONGER_SUPPORTED",
      reason: expect.stringContaining("does not run on a machine of its own"),
    });
  });

  it("names a custom service by its origin in the sentence the agent is sent", () => {
    const serviceName = "custom_https_api_example_com";
    const baseApiUrl = "https://api.example.com/";
    const added = decideProxy(true, true, true, serviceName, ownMachine(), THIS_COMPUTER, true);
    const alreadyThere = decideProxy(
      true,
      false,
      false,
      serviceName,
      ownMachine(null, { routes: [{ service: serviceName, route: [OTHER_DEVICE_ID, THIS_DEVICE_ID] }] }),
      THIS_COMPUTER,
      true,
    );

    expect(proxyNoteFor(added, baseApiUrl)).toBe(
      ` Requests to ${baseApiUrl} now leave from the desktop ${THIS_DEVICE_ID}, then your machine itself.`,
    );
    expect(proxyNoteFor(alreadyThere, baseApiUrl)).toBe(
      ` Requests to ${baseApiUrl} already leave from the desktop ${OTHER_DEVICE_ID}, then the desktop ` +
        `${THIS_DEVICE_ID}, so the proxy you asked for changed nothing.`,
    );
  });
});
