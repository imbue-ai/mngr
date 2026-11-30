import { describe, expect, it } from "vitest";
import type { RequestResult } from "./errors";
import { addAppToWorkspace } from "./appInstall";

const APP_URL = "https://github.com/example/todo-app-64418";

function answering(result: RequestResult): {
  fetchJson: (url: string, init?: RequestInit) => Promise<RequestResult>;
  requests: [string, RequestInit | undefined][];
} {
  const requests: [string, RequestInit | undefined][] = [];
  return {
    requests,
    fetchJson: (url, init) => {
      requests.push([url, init]);
      return Promise.resolve(result);
    },
  };
}

describe("addAppToWorkspace", () => {
  it("asks the desktop client to install the app in the workspace and answers its sentence", async () => {
    const { fetchJson, requests } = answering({
      ok: true,
      status: 200,
      body: { result: "INSTALLED", message: "todo is installed. A chat in the workspace is setting it up with you." },
    });

    const addition = await addAppToWorkspace("agent-aa11", APP_URL, "v1.4.0", fetchJson);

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
    const { fetchJson } = answering({
      ok: false,
      status: 502,
      body: {
        error: "The app wasn't installed: the workspace couldn't reach it.",
        detail: "could not resolve host",
        code: "UNREACHABLE",
      },
    });

    const addition = await addAppToWorkspace("agent-aa11", APP_URL, "", fetchJson);

    expect(addition.isAdded).toBe(false);
    if (addition.isAdded) return;
    expect(addition.error.message).toBe("The app wasn't installed: the workspace couldn't reach it.");
    expect(addition.error.details).toContain("could not resolve host");
  });
});
