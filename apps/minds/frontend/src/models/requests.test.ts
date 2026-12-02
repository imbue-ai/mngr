import { afterEach, describe, expect, it } from "vitest";
import { inboxBackend, machineRoute, slackRequest } from "./inbox.testing";
import type { SentRequest } from "./inbox.testing";
import { NotificationsStore } from "./notifications";
import { RequestsStore } from "./requests";
import {
  forgetWarmedRequestDetails,
  readWarmedRequestDetail,
} from "./requestDetailPrefetch";

afterEach(() => {
  forgetWarmedRequestDetails();
});

const REQUEST_A = slackRequest();
const REQUEST_B = slackRequest({ request_id: "evt-b", workspace_id: "agent-beta", workspace_name: "beta" });

function requestsMessage(ids: string[], workspaceByRequestId?: Record<string, string>) {
  return {
    type: "requests" as const,
    count: ids.length,
    request_ids: ids,
    ...(workspaceByRequestId === undefined ? {} : { workspace_agent_id_by_request_id: workspaceByRequestId }),
  };
}

/** How many times each request was read from the backend. */
function requestReads(sent: readonly SentRequest[]): string[] {
  return sent.map((request) => request.path).filter((path) => /\/machine\/requests\/[^/]+$/.test(path));
}

describe("RequestsStore", () => {
  it("records the pending set", () => {
    const store = new RequestsStore();

    store.applyRequestsMessage(requestsMessage(["evt-a", "evt-b"]));

    expect(store.requestIds).toEqual(["evt-a", "evt-b"]);
  });

  it("keeps the workspace each pending request belongs to, for as long as it is pending", () => {
    const store = new RequestsStore(null);

    store.applyRequestsMessage(requestsMessage(["evt-a", "evt-b"], { "evt-a": "agent-alpha" }));

    expect(store.workspaceIdOf("evt-a")).toBe("agent-alpha");
    // A request whose workspace could not be named is absent from the message.
    expect(store.workspaceIdOf("evt-b")).toBeNull();
    expect(store.workspaceIdOf("evt-never")).toBeNull();
    // A request id is not a property name: nothing an object inherits answers for one.
    expect(store.workspaceIdOf("constructor")).toBeNull();

    store.applyRequestsMessage(requestsMessage(["evt-b"]));

    expect(store.workspaceIdOf("evt-a")).toBeNull();
  });

  it("keeps a request whose machine went unread as lapsed, until its machine is read again", () => {
    const store = new RequestsStore(null);
    const workspaces = { "evt-a": "agent-alpha", "evt-b": "agent-beta" };
    store.applyRequestsMessage(requestsMessage(["evt-a", "evt-b"], workspaces), [], ["agent-alpha", "agent-beta"]);

    // Beta's machine answered without its request, and alpha's was not read.
    store.applyRequestsMessage(requestsMessage([]), [], ["agent-beta"]);
    const lapsedWhileUnread = store.lapsedRequestIds;
    store.applyRequestsMessage(requestsMessage([]), [], ["agent-beta"]);
    const lapsedWhileStillUnread = store.lapsedRequestIds;
    store.applyRequestsMessage(requestsMessage([]), [], ["agent-alpha", "agent-beta"]);

    expect(lapsedWhileUnread).toEqual(["evt-a"]);
    expect(lapsedWhileStillUnread).toEqual(["evt-a"]);
    expect(store.lapsedRequestIds).toEqual([]);
  });

  it("holds no request as lapsed for a feed that is sent the set, where one that left has its verdict", () => {
    const store = new RequestsStore(null);
    store.applyRequestsMessage(requestsMessage(["evt-a"], { "evt-a": "agent-alpha" }));

    store.applyRequestsMessage(requestsMessage([]));

    expect(store.lapsedRequestIds).toEqual([]);
  });

  it("warms each pending request it knows the workspace of, so any way in opens on data already here", async () => {
    // The in-chat card's button and a "Waiting on you" row are different
    // surfaces with different hover stories; warming from the pending set
    // itself is what makes every one of them open on a request rather than a
    // spinner.
    const { platform, sent } = inboxBackend({ requests: [REQUEST_A, REQUEST_B] });
    const store = new RequestsStore(platform);

    store.applyRequestsMessage(
      requestsMessage(["evt-a", "evt-b"], { "evt-a": "agent-alpha", "evt-b": "agent-beta" }),
    );

    await expect(readWarmedRequestDetail("evt-a")).resolves.toMatchObject({ kind: "THIRD_PARTY", request: REQUEST_A });
    await expect(readWarmedRequestDetail("evt-b")).resolves.toMatchObject({ kind: "THIRD_PARTY", request: REQUEST_B });
    // Each is read from its own workspace.
    expect(requestReads(sent)).toEqual([
      machineRoute("agent-alpha", "requests/evt-a"),
      machineRoute("agent-beta", "requests/evt-b"),
    ]);
  });

  it("warms only the requests its feed names, and still records every pending one", async () => {
    // A feed for which a read ahead costs the request's machine a round trip
    // of its own names the requests of the workspace the page shows.
    const { platform, sent } = inboxBackend({ requests: [REQUEST_A, REQUEST_B] });
    const store = new RequestsStore(platform);

    store.applyRequestsMessage(
      requestsMessage(["evt-a", "evt-b"], { "evt-a": "agent-alpha", "evt-b": "agent-beta" }),
      ["evt-b"],
    );

    await readWarmedRequestDetail("evt-b");
    expect(readWarmedRequestDetail("evt-a")).toBeNull();
    expect(requestReads(sent)).toEqual([machineRoute("agent-beta", "requests/evt-b")]);
    expect(store.requestIds).toEqual(["evt-a", "evt-b"]);
    expect(store.workspaceIdOf("evt-a")).toBe("agent-alpha");
  });

  it("warms nothing for a request whose workspace it does not know", async () => {
    // There is no machine to read it from; the popup asks the pending list
    // when the request is opened.
    const { platform, sent } = inboxBackend({ requests: [REQUEST_A, REQUEST_B] });
    const store = new RequestsStore(platform);

    store.applyRequestsMessage(requestsMessage(["evt-a", "evt-b"], { "evt-a": "agent-alpha" }));

    await readWarmedRequestDetail("evt-a");
    expect(readWarmedRequestDetail("evt-b")).toBeNull();
    expect(requestReads(sent)).toEqual([machineRoute("agent-alpha", "requests/evt-a")]);
  });

  it("does not re-read a request it is already holding", async () => {
    // The channel repeats the pending set on every push, so this is the common
    // case, and each read behind it reaches the workspace's machine.
    const { platform, sent } = inboxBackend({ requests: [REQUEST_A] });
    const store = new RequestsStore(platform);
    const message = requestsMessage(["evt-a"], { "evt-a": "agent-alpha" });

    store.applyRequestsMessage(message);
    store.applyRequestsMessage(message);
    store.applyRequestsMessage(message);

    await readWarmedRequestDetail("evt-a");
    expect(requestReads(sent)).toHaveLength(1);
  });

  it("drops the warm of a request that has left the pending set", async () => {
    const { platform } = inboxBackend({ requests: [REQUEST_A, REQUEST_B] });
    const store = new RequestsStore(platform);
    store.applyRequestsMessage(
      requestsMessage(["evt-a", "evt-b"], { "evt-a": "agent-alpha", "evt-b": "agent-beta" }),
    );
    await readWarmedRequestDetail("evt-a");

    store.applyRequestsMessage(requestsMessage(["evt-b"], { "evt-b": "agent-beta" }));

    expect(readWarmedRequestDetail("evt-a")).toBeNull();
    expect(readWarmedRequestDetail("evt-b")).not.toBeNull();
    await readWarmedRequestDetail("evt-b");
  });

  it("records the set even where there is nothing to read with", () => {
    // A store given no platform still tracks what is pending, which is what
    // every surface reads.
    const store = new RequestsStore(null);

    store.applyRequestsMessage(requestsMessage(["evt-a"], { "evt-a": "agent-alpha" }));

    expect(store.requestIds).toEqual(["evt-a"]);
    expect(readWarmedRequestDetail("evt-a")).toBeNull();
  });
});

it("keeps the workspace permission badge when the notification feed is cleared, until the request resolves", () => {
  const requests = new RequestsStore();
  const notifications = new NotificationsStore();
  requests.applyRequestsMessage({
    ...requestsMessage(["evt-a"]),
    workspace_agent_ids: ["agent-aa11"],
  });
  notifications.applyNotificationsMessage({ entries: [], unresolved_count: 0 });
  expect(notifications.unresolvedCount).toBe(0);
  expect(requests.hasPendingForWorkspace("agent-aa11")).toBe(true);
  expect(requests.hasPendingForWorkspace("agent-bb22")).toBe(false);
  expect(requests.hasPendingForWorkspace(null)).toBe(false);
  requests.applyRequestsMessage({
    ...requestsMessage([]),
    workspace_agent_ids: [],
  });
  expect(requests.hasPendingForWorkspace("agent-aa11")).toBe(false);
});
