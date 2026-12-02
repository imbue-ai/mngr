import { describe, expect, it } from "vitest";
import { workspaceOptionsData } from "../../../testing";
import { RecordingBackend } from "../recordingBackend.testing";
import { createDesktopWorkspaceSettings } from "./settingsOptions";

const WORKSPACE = "agent-22";

describe("what a workspace's pages in Settings show, on the desktop", () => {
  it("is what the backend's options handler answers", async () => {
    const backend = new RecordingBackend();
    const options = workspaceOptionsData({
      agent_id: WORKSPACE,
      ssh_command: "ssh user@host",
    });
    backend.answerJson(options);

    const answered = await createDesktopWorkspaceSettings(
      backend.transport,
    ).options(WORKSPACE);

    expect(backend.sent).toEqual([
      {
        method: "GET",
        path: `/ui/api/workspaces/${WORKSPACE}/options`,
        credentials: "same-origin",
      },
    ]);
    expect(answered).toMatchObject({ ok: true, body: options });
  });

  it("is the backend's failure when the handler refuses", async () => {
    const backend = new RecordingBackend();
    backend.answerJson({ error: "Unknown workspace" }, 404);

    const answered = await createDesktopWorkspaceSettings(
      backend.transport,
    ).options(WORKSPACE);

    expect(answered).toMatchObject({
      ok: false,
      status: 404,
      body: { error: "Unknown workspace" },
    });
  });
});
