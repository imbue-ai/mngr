import { describe, expect, it } from "vitest";
import {
  forwardedResponse,
  jsonResponse,
  platformOverFetch,
  settle,
  sharedWorkspaceEntry,
  workspacesMessage,
} from "../testing";
import type { UiWorkspaceEntry } from "../platform/feed/messages";
import { putAccountSettings } from "./accountSettings";
import {
  runningWorkspaceIdsOf,
  writeHeldSettings,
  writeHeldSettingsToEvery,
} from "./heldSettings";

const STATUS_SUFFIX = "/system_interface/api/workspace/status";

/** A desktop whose backend records every request, answers a settings PUT
 * with `putStatus`, and whose workspaces are all on a template from before
 * the routes. */
function desktop(putStatus = 200) {
  const sent: string[] = [];
  const platform = platformOverFetch(async (path, init) => {
    sent.push(`${init?.method ?? "GET"} ${path}`);
    if (path.endsWith(STATUS_SUFFIX))
      return forwardedResponse({ detail: "Not found" }, 404);
    return jsonResponse({}, putStatus);
  });
  return { platform, sent };
}

function statusLine(workspaceId: string): string {
  return `GET /ui/api/passthrough/workspace/${workspaceId}${STATUS_SUFFIX}`;
}

function entry(overrides: Partial<UiWorkspaceEntry>): UiWorkspaceEntry {
  return { ...workspacesMessage().workspaces[0], ...overrides };
}

describe("writing held settings in the background", () => {
  it("asks one workspace what it serves, and waits for nothing", async () => {
    const { platform, sent } = desktop();

    writeHeldSettings(platform, "agent-aa11");
    await settle();

    expect(sent).toEqual([statusLine("agent-aa11")]);
  });

  it("writes into every workspace named", async () => {
    const { platform, sent } = desktop();

    writeHeldSettingsToEvery(platform, ["agent-aa11", "agent-bb22"]);
    await settle();

    expect(sent).toEqual([statusLine("agent-aa11"), statusLine("agent-bb22")]);
  });
});

describe("the workspaces an account's changed settings are written into", () => {
  it("are the account's own running workspaces", () => {
    const entries = [
      entry({ id: "agent-running", account_user_id: "user-7" }),
      entry({
        id: "agent-stopped",
        account_user_id: "user-7",
        liveness: "STOPPED",
      }),
      entry({
        id: "agent-starting",
        account_user_id: "user-7",
        liveness: "STARTING",
      }),
      // A machine this app cannot stop is sent with no liveness, and is
      // never read as stopped.
      entry({
        id: "agent-unstoppable",
        account_user_id: "user-7",
        supports_shutdown: false,
        liveness: "",
      }),
      entry({ id: "agent-other", account_user_id: "user-8" }),
      entry({ id: "agent-device" }),
    ];

    expect(runningWorkspaceIdsOf(entries, "user-7")).toEqual([
      "agent-running",
      "agent-unstoppable",
    ]);
    expect(runningWorkspaceIdsOf(entries, "user-8")).toEqual(["agent-other"]);
    // A workspace associated with no account is the device's own.
    expect(runningWorkspaceIdsOf(entries, "local")).toEqual(["agent-device"]);
  });

  it("never include a workspace someone else shared with the account", () => {
    const shared = {
      ...sharedWorkspaceEntry(),
      account_user_id: "user-7",
      liveness: "RUNNING",
    };

    expect(runningWorkspaceIdsOf([shared], "user-7")).toEqual([]);
  });
});

describe("changing an account's settings", () => {
  it("writes the change into the account's running workspaces once it is saved", async () => {
    const { platform, sent } = desktop();
    const asked: string[] = [];

    const result = await putAccountSettings(
      platform,
      "user-7",
      { auto_update_workspaces: true },
      (accountId) => {
        asked.push(accountId);
        return ["agent-aa11"];
      },
    );
    await settle();

    expect(result.ok).toBe(true);
    expect(asked).toEqual(["user-7"]);
    expect(sent).toEqual([
      "PUT /ui/api/settings/user-7",
      statusLine("agent-aa11"),
    ]);
  });

  it("writes nothing when the change was refused", async () => {
    const { platform, sent } = desktop(409);

    const result = await putAccountSettings(
      platform,
      "user-7",
      { auto_update_workspaces: true },
      () => ["agent-aa11"],
    );
    await settle();

    expect(result.ok).toBe(false);
    expect(sent).toEqual(["PUT /ui/api/settings/user-7"]);
  });
});
