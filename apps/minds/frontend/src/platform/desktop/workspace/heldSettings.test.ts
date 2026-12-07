import { describe, expect, it } from "vitest";
import { forwardedResponse, jsonResponse } from "../../../testing";
import { createDesktopAdapter } from "../adapter";
import { RecordingBackend } from "../recordingBackend.testing";
import type { SentRequest } from "../recordingBackend.testing";

const AGENT = "agent-" + "c".repeat(8);
const SOURCE_PATH = `/ui/api/workspaces/${AGENT}/held-settings`;
const SHELL = `/ui/api/passthrough/workspace/${AGENT}/system_interface`;

const SNAPSHOT = {
  snapshot_format: 1,
  account_id: "local",
  owner_user_id: "local",
  written_at: "2026-11-25T10:00:00+00:00",
  written_by: "device-1",
  keybindings: {},
};
const SOURCE = {
  profile_snapshot: SNAPSHOT,
  channel: "stable",
  feed_base_url: "https://updates.example.com",
  is_auto_update_enabled: false,
  window_start_hour: 2,
  window_end_hour: 5,
  own_auto_update: null,
  own_window_start_hour: null,
  own_window_end_hour: null,
};
const SETTINGS = {
  channel: "stable",
  feed_base_url: "https://updates.example.com",
  is_auto_update_enabled: false,
  is_auto_update_enabled_here: null,
  window_start_hour: 2,
  window_end_hour: 5,
};

/** The local backend of a desktop whose one workspace serves every route
 * and holds no update settings. */
function backend(source: () => Response): RecordingBackend {
  const recording = new RecordingBackend();
  recording.answer = (request: SentRequest) => {
    if (request.path === SOURCE_PATH) return source();
    switch (request.path.slice(SHELL.length)) {
      case "/api/workspace/status":
        return forwardedResponse({
          schema: 1,
          operations: [
            "profile.write",
            "timezone.write",
            "update.read",
            "update.settings.write",
          ],
        });
      case "/api/workspace/profile":
        return forwardedResponse({ is_written: true });
      case "/api/workspace/timezone":
        return forwardedResponse({ zone: "UTC", is_written: false });
      case "/api/workspace/update":
        return forwardedResponse({ settings: null });
      case "/api/workspace/update/settings":
        return forwardedResponse({ state: { settings: SETTINGS } });
      default:
        return jsonResponse({ error: "Not found" }, 404);
    }
  };
  return recording;
}

describe("the desktop's held settings", () => {
  it("reads the source from the local backend and sends the workspace's routes under its pass-through", async () => {
    const recording = backend(() => jsonResponse(SOURCE));
    const platform = createDesktopAdapter(recording.transport);

    const write = await platform.workspace.heldSettings.write(AGENT);

    expect(write).toEqual({
      reach: "ASKED",
      profile: { outcome: "WRITTEN", detail: "" },
      timezone: { outcome: "UNCHANGED", detail: "" },
      updateSettings: { outcome: "WRITTEN", detail: "" },
      updateSettingsAnswer: { state: { settings: SETTINGS } },
      failureDetail: "",
    });
    expect(recording.lines()).toEqual([
      `GET ${SHELL}/api/workspace/status`,
      `GET ${SOURCE_PATH}`,
      `PUT ${SHELL}/api/workspace/profile`,
      `PUT ${SHELL}/api/workspace/timezone`,
      `GET ${SHELL}/api/workspace/update`,
      `PUT ${SHELL}/api/workspace/update/settings`,
    ]);
    const bodyOf = (line: string): unknown =>
      recording.sent[recording.lines().indexOf(line)].body;
    expect(bodyOf(`PUT ${SHELL}/api/workspace/profile`)).toEqual(SNAPSHOT);
    expect(bodyOf(`PUT ${SHELL}/api/workspace/timezone`)).toEqual({
      zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      is_replacing: false,
    });
    // The account's settings alone: what is the workspace's own is left out.
    const { is_auto_update_enabled_here: _ownAnswer, ...accountSettings } =
      SETTINGS;
    expect(bodyOf(`PUT ${SHELL}/api/workspace/update/settings`)).toEqual(
      accountSettings,
    );
  });

  it("answers the source the backend gave for a workspace's owning account", async () => {
    const recording = backend(() => jsonResponse(SOURCE));
    const platform = createDesktopAdapter(recording.transport);

    const result = await platform.account.heldSettings.forWorkspace(AGENT);

    expect(result).toEqual({ ok: true, status: 200, body: SOURCE });
    expect(recording.sent).toEqual([
      { method: "GET", path: SOURCE_PATH, credentials: "same-origin" },
    ]);
  });

  it("answers a failure for the backend's refusal, and for an answer that is no source", async () => {
    const refused = createDesktopAdapter(
      backend(() => jsonResponse({ error: "Not authenticated" }, 401))
        .transport,
    );
    const unreadable = createDesktopAdapter(
      backend(() => jsonResponse({ ...SOURCE, window_start_hour: "two" }))
        .transport,
    );
    const halfAWindow = createDesktopAdapter(
      backend(() => jsonResponse({ ...SOURCE, own_window_start_hour: 1 }))
        .transport,
    );

    expect(await refused.account.heldSettings.forWorkspace(AGENT)).toEqual({
      ok: false,
      status: 401,
      body: { error: "Not authenticated" },
      answeredBy: "backend",
    });
    const result = await unreadable.account.heldSettings.forWorkspace(AGENT);
    expect(result.ok).toBe(false);
    expect(result.ok ? null : result.body).toEqual({
      error: "the app answered with something this page cannot read",
    });
    expect(
      (await halfAWindow.account.heldSettings.forWorkspace(AGENT)).ok,
    ).toBe(false);
  });
});
