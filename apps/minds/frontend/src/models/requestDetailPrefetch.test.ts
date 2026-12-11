import { afterEach, describe, expect, it, vi } from "vitest";
import type { PlatformAdapter } from "../platform/adapter";
import { jsonResponse } from "../testing";
import { inboxBackend, inboxCatalog, machineRoute, slackRequest, slackSnapshot } from "./inbox.testing";
import type { InboxWorld, SentRequest } from "./inbox.testing";
import {
  forgetWarmedRequestDetails,
  readWarmedRequestDetail,
  retainWarmedRequestDetails,
  warmRequestDetail,
} from "./requestDetailPrefetch";

afterEach(() => {
  forgetWarmedRequestDetails();
  vi.useRealTimers();
});

const WORKSPACE = "agent-alpha";

const REQUEST = slackRequest({ request_id: "evt-1" });
const OTHER_REQUEST = slackRequest({ request_id: "evt-2" });

function world(): InboxWorld {
  return { requests: [REQUEST, OTHER_REQUEST] };
}

/** How many times a request was read from the backend. */
function requestReads(sent: readonly SentRequest[]): string[] {
  return sent.map((request) => request.path).filter((path) => /\/machine\/requests\/[^/]+$/.test(path));
}

/** A platform whose backend answers `answer` for the path that ends with `suffix`. */
function platformAnswering(suffix: string, answer: () => Response | Promise<Response>): PlatformAdapter {
  return inboxBackend(world(), (sent) => (sent.path.endsWith(suffix) ? answer() : null)).platform;
}

describe("warmRequestDetail", () => {
  it("reads what the popup would ask for: the request, and the machine its dialog is built from", async () => {
    const { platform, sent } = inboxBackend(world());

    warmRequestDetail("evt-1", WORKSPACE, platform);

    await expect(readWarmedRequestDetail("evt-1")).resolves.toEqual({
      kind: "THIRD_PARTY",
      request: REQUEST,
      state: { snapshot: slackSnapshot(), catalog: inboxCatalog() },
      thisComputer: {
        deviceId: "",
        homeDirectory: "/home/me",
        isCommandExecutionAllowed: false,
        isFolderSyncSupported: true,
        accountChoosingSignInServices: [],
      },
      isLimitedGrantServed: false,
      isKeptOnMachine: false,
    });
    expect(sent.map((request) => request.path)).toEqual(
      expect.arrayContaining([
        machineRoute(WORKSPACE, "requests/evt-1"),
        machineRoute(WORKSPACE, "snapshot"),
        machineRoute(WORKSPACE, "catalog"),
      ]),
    );
    // A warm reads, and nothing else: whether the accounts still work is asked
    // when the dialog is drawn.
    expect(sent.every((request) => request.method === "GET")).toBe(true);
  });

  it("warms a request for a computer's own feature with the dialog the backend computed", async () => {
    const fileRequest = slackRequest({ request_id: "evt-1", kind: "file-sharing", payload: { path: "/home/user/doc.txt" } });
    const detail = { kind: "file_sharing", request_id: "evt-1", file_path: "/home/user/doc.txt" };
    const { platform, sent } = inboxBackend({ requests: [fileRequest], details: { "evt-1": detail } });

    warmRequestDetail("evt-1", WORKSPACE, platform);

    await expect(readWarmedRequestDetail("evt-1")).resolves.toEqual({
      kind: "COMPUTER",
      request: fileRequest,
      detail,
      otherDeviceIds: null,
      isClientWithoutComputer: false,
      isKeptOnMachine: false,
    });
    // Nothing of the machine is read for it.
    expect(sent.map((request) => request.path)).toEqual([machineRoute(WORKSPACE, "requests/evt-1")]);
  });

  it("reads once however many times the row is pointed at", async () => {
    // The read reaches the workspace's machine, so one per mouse event is
    // exactly what must not happen.
    const { platform, sent } = inboxBackend(world());

    warmRequestDetail("evt-1", WORKSPACE, platform);
    warmRequestDetail("evt-1", WORKSPACE, platform);
    warmRequestDetail("evt-1", WORKSPACE, platform);

    await readWarmedRequestDetail("evt-1");
    expect(requestReads(sent)).toHaveLength(1);
  });

  it("keeps the warm for a reopen, which is the same pending request", async () => {
    // Closing the popup and opening the same request again is ordinary; it was
    // the slow open before, because the first open spent the warm.
    const { platform, sent } = inboxBackend(world());
    warmRequestDetail("evt-1", WORKSPACE, platform);

    await readWarmedRequestDetail("evt-1");

    expect(readWarmedRequestDetail("evt-1")).not.toBeNull();
    expect(requestReads(sent)).toHaveLength(1);
  });

  it("stops answering once it is too old to trust", async () => {
    // The approval runs from what the warm read: the machine's accounts, its
    // services and where the request is kept all have time to change.
    vi.useFakeTimers({ toFake: ["Date"] });
    const { platform } = inboxBackend(world());
    warmRequestDetail("evt-1", WORKSPACE, platform);
    await readWarmedRequestDetail("evt-1");

    vi.advanceTimersByTime(60_000);
    expect(readWarmedRequestDetail("evt-1")).not.toBeNull();
    vi.advanceTimersByTime(1);

    expect(readWarmedRequestDetail("evt-1")).toBeNull();
  });

  it("reads again for a request whose warm has expired", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    const { platform, sent } = inboxBackend(world());
    warmRequestDetail("evt-1", WORKSPACE, platform);
    await readWarmedRequestDetail("evt-1");

    vi.advanceTimersByTime(60_001);
    warmRequestDetail("evt-1", WORKSPACE, platform);
    await readWarmedRequestDetail("evt-1");

    expect(requestReads(sent)).toHaveLength(2);
    expect(readWarmedRequestDetail("evt-1")).not.toBeNull();
  });

  it("drops the warms for requests that are no longer pending", async () => {
    // Their answers cannot be opened any more, and would be stale if they were.
    const { platform } = inboxBackend(world());
    warmRequestDetail("evt-1", WORKSPACE, platform);
    warmRequestDetail("evt-2", WORKSPACE, platform);
    const kept = readWarmedRequestDetail("evt-2");

    retainWarmedRequestDetails(["evt-2"]);

    expect(readWarmedRequestDetail("evt-1")).toBeNull();
    expect(readWarmedRequestDetail("evt-2")).toBe(kept);
    await kept;
  });

  it("reports nothing warmed for a request nobody pointed at", () => {
    expect(readWarmedRequestDetail("evt-never")).toBeNull();
  });

  it("resolves to null when the warm fails, so the open can report for itself", async () => {
    // A warm is an optimization with no surface of its own: a failure here must
    // not be what the user is told, and must not stand in for a real answer.
    warmRequestDetail("evt-gone", WORKSPACE, inboxBackend(world()).platform);
    await expect(readWarmedRequestDetail("evt-gone")).resolves.toBeNull();

    warmRequestDetail(
      "evt-1",
      WORKSPACE,
      platformAnswering("/requests/evt-1", () => jsonResponse({ error: "boom" }, 500)),
    );
    await expect(readWarmedRequestDetail("evt-1")).resolves.toBeNull();

    warmRequestDetail(
      "evt-2",
      WORKSPACE,
      platformAnswering("/requests/evt-2", () => Promise.reject(new Error("offline"))),
    );
    await expect(readWarmedRequestDetail("evt-2")).resolves.toBeNull();
  });

  it("resolves to null when the request's machine cannot be read, so the open reads it for itself", async () => {
    // The reason the machine gave belongs to the dialog, which words it and
    // offers to read again; a warm that kept it would show a stale failure.
    warmRequestDetail(
      "evt-1",
      WORKSPACE,
      platformAnswering("/machine/snapshot", () =>
        jsonResponse({ code: "UPSTREAM_UNREACHABLE", error: "The machine is out of reach.", detail: null }, 502),
      ),
    );

    await expect(readWarmedRequestDetail("evt-1")).resolves.toBeNull();
  });

  it("forgets every warm when asked", async () => {
    const { platform } = inboxBackend(world());
    warmRequestDetail("evt-1", WORKSPACE, platform);
    warmRequestDetail("evt-2", WORKSPACE, platform);
    const warms = [readWarmedRequestDetail("evt-1"), readWarmedRequestDetail("evt-2")];

    forgetWarmedRequestDetails();

    expect(readWarmedRequestDetail("evt-1")).toBeNull();
    expect(readWarmedRequestDetail("evt-2")).toBeNull();
    await Promise.all(warms);
  });
});
