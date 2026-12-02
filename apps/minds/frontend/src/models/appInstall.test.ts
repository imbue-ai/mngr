import { describe, expect, it } from "vitest";
import type { PlatformAdapter } from "../platform/adapter";
import { jsonResponse, platformOverFetch, withCapabilities } from "../testing";
import { addAppToWorkspace } from "./appInstall";

const APP_URL = "https://github.com/example/todo-app-64418";

function answering(status: number, body: unknown): {
  platform: PlatformAdapter;
  requests: [string, RequestInit | undefined][];
} {
  const requests: [string, RequestInit | undefined][] = [];
  return {
    requests,
    platform: platformOverFetch((url, init) => {
      requests.push([String(url), init]);
      return Promise.resolve(jsonResponse(body, status));
    }),
  };
}

describe("addAppToWorkspace", () => {
  it("asks the desktop client to install the app in the workspace and answers its sentence", async () => {
    const { platform, requests } = answering(200, {
      result: "INSTALLED",
      message: "todo is installed. A chat in the workspace is setting it up with you.",
    });

    const addition = await addAppToWorkspace("agent-aa11", APP_URL, "v1.4.0", platform);

    expect(addition).toEqual({
      isAdded: true,
      message: "todo is installed. A chat in the workspace is setting it up with you.",
    });
    const [[url, init]] = requests;
    expect(url).toBe("/ui/api/apps/install");
    expect(init?.method).toBe("POST");
    expect(JSON.parse(String(init?.body))).toEqual({
      workspace_agent_id: "agent-aa11",
      git_url: APP_URL,
      branch: "v1.4.0",
    });
  });

  it("carries a refusal's own sentence, with the installer's words in its details", async () => {
    const { platform } = answering(502, {
      error: "The app wasn't installed: the workspace couldn't reach it.",
      detail: "could not resolve host",
      code: "UNREACHABLE",
    });

    const addition = await addAppToWorkspace("agent-aa11", APP_URL, "", platform);

    expect(addition.isAdded).toBe(false);
    if (addition.isAdded) return;
    expect(addition.error.message).toBe("The app wasn't installed: the workspace couldn't reach it.");
    expect(addition.error.details).toContain("could not resolve host");
  });

  it("asks nothing on a platform that offers no templates, and says the app was not added", async () => {
    const { platform, requests } = answering(200, { message: "todo is installed." });

    const addition = await addAppToWorkspace(
      "agent-aa11",
      APP_URL,
      "",
      withCapabilities(platform, { hasTemplateChoice: false }),
    );

    expect(addition.isAdded).toBe(false);
    expect(requests).toEqual([]);
  });
});
