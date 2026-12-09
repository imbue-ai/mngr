import { describe, expect, it } from "vitest";
import type { SentRequest } from "../../testing";
import {
  forwardedResponse,
  forwardedTextResponse,
  jsonResponse,
  sentRequest,
  workspaceStatusResponse,
} from "../../testing";
import { desktopTransportOverFetch } from "../desktop/transport";
import { createDesktopWorkspaceRoutes } from "../desktop/workspace/routes";
import { createAccountConnectors } from "./accountConnectors";
import { NEWER_WORKSPACE_SENTENCE } from "./routes";

const AGENT = "agent-" + "c".repeat(8);
const SHELL = `/ui/api/passthrough/workspace/${AGENT}/system_interface`;
const STATUS_PATH = `${SHELL}/api/workspace/status`;
const ROUTE_PATH = `${SHELL}/api/workspace/cloud-connections`;
const UNREACHABLE_SENTENCE =
  "Couldn't reach this workspace's connectors setting. Make sure it's running, then try again.";
const UNSUPPORTED_SENTENCE =
  "This workspace doesn't have a connectors setting yet. Update the workspace, then try again.";

const SERVING = () =>
  workspaceStatusResponse([
    "cloud_connections.read",
    "cloud_connections.write",
  ]);

/** The setting over the desktop's workspace pass-through, with every request
 * the local backend would receive, but the read of the workspace's status,
 * recorded. `answer` answers each of them. */
function harness(
  answer: () => Response | Promise<Response>,
  status: () => Response = SERVING,
) {
  const sent: SentRequest[] = [];
  const fetcher = async (path: string, init?: RequestInit) => {
    if (path === STATUS_PATH) return status();
    sent.push(sentRequest(path, init));
    return answer();
  };
  const connectors = createAccountConnectors(
    createDesktopWorkspaceRoutes(desktopTransportOverFetch(fetcher)),
  );
  return { connectors, sent };
}

describe("a workspace's connectors setting, through its own routes", () => {
  it.each([true, false])(
    "reads a setting whose is_enabled is %s, and nothing else of the answer",
    async (isEnabled) => {
      const { connectors, sent } = harness(() =>
        forwardedResponse({ is_enabled: isEnabled, extra: 1 }),
      );

      expect(await connectors.get(AGENT)).toEqual({
        ok: true,
        status: 200,
        body: { is_enabled: isEnabled },
      });
      expect(sent).toEqual([{ url: ROUTE_PATH, method: "GET", body: null }]);
    },
  );

  it.each([true, false])(
    "writes is_enabled as %s, and answers the setting as it then stands",
    async (isEnabled) => {
      const { connectors, sent } = harness(() =>
        forwardedResponse({ is_enabled: isEnabled }),
      );

      expect(await connectors.put(AGENT, isEnabled)).toEqual({
        ok: true,
        status: 200,
        body: { is_enabled: isEnabled },
      });
      expect(sent).toEqual([
        { url: ROUTE_PATH, method: "PUT", body: { is_enabled: isEnabled } },
      ]);
    },
  );

  it.each([
    ["OWNER_ONLY", "Only the workspace's owner may change it."],
    ["PREVIEW", "A preview cannot change the workspace."],
  ])(
    "answers any other refusal of the route's (%s) with the route's words",
    async (code, detail) => {
      const { connectors } = harness(() =>
        forwardedResponse({ detail, code }, 403),
      );

      const result = await connectors.put(AGENT, false);

      expect(result.ok ? null : result.body).toEqual({
        error: UNREACHABLE_SENTENCE,
        detail,
        code: "UNREACHABLE",
      });
    },
  );

  it("says the workspace could not be reached while its chat app does not answer the workspace", async () => {
    const { connectors } = harness(() =>
      forwardedResponse(
        {
          detail: "The app is not running.",
          code: "CLOUD_CONNECTIONS_UNAVAILABLE",
        },
        503,
      ),
    );

    const result = await connectors.get(AGENT);

    expect(result.ok ? null : result.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "The app is not running.",
      code: "UNREACHABLE",
    });
  });

  it("says the workspace predates the setting when no app of it holds one the route can read", async () => {
    const { connectors } = harness(() =>
      forwardedResponse(
        {
          detail: "No app of this workspace holds the setting.",
          code: "CLOUD_CONNECTIONS_UNSUPPORTED",
        },
        501,
      ),
    );

    const result = await connectors.put(AGENT, true);

    expect(result.ok ? null : result.body).toEqual({
      error: UNSUPPORTED_SENTENCE,
      detail: "No app of this workspace holds the setting.",
      code: "UNSUPPORTED",
    });
  });

  it("says the workspace predates the setting, and sends nothing, when its status names no such operation", async () => {
    const { connectors, sent } = harness(
      () => forwardedResponse({ is_enabled: true }),
      () => workspaceStatusResponse(["suggestions.read"]),
    );

    const read = await connectors.get(AGENT);
    const written = await connectors.put(AGENT, true);

    for (const result of [read, written])
      expect(result.ok ? null : result.body).toEqual({
        error: UNSUPPORTED_SENTENCE,
        detail: "the workspace has no such route",
        code: "UNSUPPORTED",
      });
    expect(sent).toEqual([]);
  });

  it("refuses a workspace that is too new, and sends nothing", async () => {
    const { connectors, sent } = harness(
      () => forwardedResponse({ is_enabled: true }),
      () => workspaceStatusResponse([], { compatibility: 2 }),
    );

    expect(await connectors.get(AGENT)).toMatchObject({
      ok: false,
      status: 409,
      body: { error: NEWER_WORKSPACE_SENTENCE, code: "NEWER_WORKSPACE" },
    });
    expect(sent).toEqual([]);
  });

  it.each([
    ["no is_enabled", { enabled: true }],
    ["an is_enabled that is no boolean", { is_enabled: "yes" }],
  ])("reads an answer with %s as one it cannot use", async (_name, answer) => {
    const { connectors } = harness(() => forwardedResponse(answer));

    const result = await connectors.get(AGENT);

    expect(result.ok ? null : result.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "the workspace's answer could not be read",
      code: "UNREACHABLE",
    });
  });

  it("reads an answer that is no JSON as one it cannot use", async () => {
    const { connectors } = harness(() => forwardedTextResponse("<html>"));

    const result = await connectors.get(AGENT);

    expect(result.ok ? null : result.body).toMatchObject({
      code: "UNREACHABLE",
    });
  });

  it("says the workspace could not be reached when the pass-through could not deliver the request", async () => {
    const { connectors } = harness(() =>
      jsonResponse({ error: "Couldn't reach the workspace." }, 502),
    );

    const result = await connectors.put(AGENT, false);

    expect(result.ok ? null : result.body).toMatchObject({
      error: UNREACHABLE_SENTENCE,
      code: "UNREACHABLE",
    });
  });

  it("answers a lapsed window login as the backend's own refusal, whether the status read or the route call met it", async () => {
    const lapse = (): Response =>
      jsonResponse({ error: "Not authenticated" }, 401);
    const atStatus = harness(lapse, lapse);
    const atCall = harness(lapse);

    const atStatusResult = await atStatus.connectors.get(AGENT);
    const atCallResult = await atCall.connectors.put(AGENT, false);

    const refusal = {
      ok: false,
      status: 401,
      body: { error: "Not authenticated" },
      answeredBy: "backend",
    };
    expect(atStatusResult).toEqual(refusal);
    expect(atCallResult).toEqual(refusal);
    expect(atStatus.sent).toEqual([]);
    expect(atCall.sent.map((request) => request.url)).toEqual([ROUTE_PATH]);
  });
});
