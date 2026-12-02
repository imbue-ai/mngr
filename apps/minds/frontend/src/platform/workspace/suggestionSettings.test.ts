import { describe, expect, it } from "vitest";
import {
  forwardedResponse,
  forwardedTextResponse,
  jsonResponse,
  workspaceStatusResponse,
} from "../../testing";
import {
  desktopTransportOverFetch,
  workspaceServiceFetcher,
} from "../desktop/transport";
import { createDesktopWorkspaceRoutes } from "../desktop/workspace/routes";
import { NEWER_WORKSPACE_SENTENCE, createWorkspaceRoutes } from "./routes";
import { createSuggestionSettings } from "./suggestionSettings";

const AGENT = "agent-" + "c".repeat(8);
const ALL_ON = {
  is_next_step_suggestions_enabled: true,
  is_new_chat_suggestions_enabled: true,
};
const UNREACHABLE_SENTENCE =
  "Couldn't reach this workspace's suggestion settings. Make sure it's running, then try again.";
const UNSUPPORTED_SENTENCE =
  "This workspace doesn't have suggestion settings yet. Update the workspace, then try again.";

interface Sent {
  path: string;
  method: string;
  body: unknown;
}

const SHELL = `/ui/api/passthrough/workspace/${AGENT}/system_interface`;
const STATUS_PATH = `${SHELL}/api/workspace/status`;
const ROUTE_PATH = `${SHELL}/api/workspace/suggestions`;

function statusNaming(operations: readonly string[]): () => Response {
  return () => workspaceStatusResponse(operations);
}

const SERVING = statusNaming(["suggestions.read", "suggestions.write"]);
/** A workspace on a template from before the workspace's own suggestion routes. */
const OLDER_TEMPLATE = statusNaming(["sharing.read"]);

/** The suggestion settings over the desktop's workspace pass-through, with
 * every request the local backend would receive, but the read of the
 * workspace's status, recorded. `answer` answers each of them. */
function harness(
  answer: () => Response | Promise<Response>,
  status: () => Response = OLDER_TEMPLATE,
) {
  const sent: Sent[] = [];
  const fetcher = async (path: string, init?: RequestInit) => {
    if (path === STATUS_PATH) return status();
    sent.push({
      path,
      method: init?.method ?? "GET",
      body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
    });
    return answer();
  };
  const settings = createSuggestionSettings(
    createDesktopWorkspaceRoutes(desktopTransportOverFetch(fetcher)),
    (workspaceId, serviceName) =>
      workspaceServiceFetcher(fetcher, workspaceId, serviceName),
  );
  return { settings, sent };
}

describe("a workspace's suggestion settings, through its own routes", () => {
  it("reads the switches through the workspace's route when its status names the operation", async () => {
    const { settings, sent } = harness(
      () =>
        forwardedResponse({
          ...ALL_ON,
          is_new_chat_suggestions_enabled: false,
        }),
      SERVING,
    );

    expect(await settings.get(AGENT)).toEqual({
      ok: true,
      status: 200,
      body: { ...ALL_ON, is_new_chat_suggestions_enabled: false },
    });
    expect(sent).toEqual([{ path: ROUTE_PATH, method: "GET", body: null }]);
  });

  it("writes only the switches named, and answers both as they then stand", async () => {
    const { settings, sent } = harness(
      () =>
        forwardedResponse({
          ...ALL_ON,
          is_next_step_suggestions_enabled: false,
        }),
      SERVING,
    );

    const result = await settings.put(AGENT, {
      is_next_step_suggestions_enabled: false,
    });

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { ...ALL_ON, is_next_step_suggestions_enabled: false },
    });
    expect(sent).toEqual([
      {
        path: ROUTE_PATH,
        method: "PUT",
        body: { is_next_step_suggestions_enabled: false },
      },
    ]);
  });

  it("says the workspace could not be reached while its chat app does not answer the workspace", async () => {
    const { settings } = harness(
      () =>
        forwardedResponse(
          {
            detail: "The chat app is not running.",
            code: "SUGGESTIONS_UNAVAILABLE",
          },
          503,
        ),
      SERVING,
    );

    const result = await settings.get(AGENT);

    expect(result.ok ? null : result.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "The chat app is not running.",
      code: "UNREACHABLE",
    });
  });

  it("says the workspace predates the switches when no app of it holds any the route can read", async () => {
    const { settings } = harness(
      () =>
        forwardedResponse(
          {
            detail: "No app of this workspace holds suggestion switches.",
            code: "SUGGESTIONS_UNSUPPORTED",
          },
          501,
        ),
      SERVING,
    );

    const result = await settings.put(AGENT, {
      is_new_chat_suggestions_enabled: true,
    });

    expect(result.ok ? null : result.body).toEqual({
      error: UNSUPPORTED_SENTENCE,
      detail: "No app of this workspace holds suggestion switches.",
      code: "UNSUPPORTED",
    });
  });

  it.each([
    ["a switch that is missing", { is_next_step_suggestions_enabled: true }],
    [
      "a switch that is not a boolean",
      { ...ALL_ON, is_new_chat_suggestions_enabled: "yes" },
    ],
  ])("reads %s as an answer it cannot use", async (_name, answer) => {
    const { settings } = harness(() => forwardedResponse(answer), SERVING);

    const result = await settings.get(AGENT);

    expect(result.ok ? null : result.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "the workspace's answer could not be read",
      code: "UNREACHABLE",
    });
  });

  it("answers a refusal of the route's own with the route's words", async () => {
    const { settings } = harness(
      () =>
        forwardedResponse(
          { detail: "A preview cannot change the workspace.", code: "PREVIEW" },
          403,
        ),
      SERVING,
    );

    const result = await settings.put(AGENT, {
      is_new_chat_suggestions_enabled: true,
    });

    expect(result.ok ? null : result.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "A preview cannot change the workspace.",
      code: "UNREACHABLE",
    });
  });

  it("refuses a workspace that is too new, and asks neither the route nor the chat app", async () => {
    const { settings, sent } = harness(
      () => forwardedResponse(ALL_ON),
      () => workspaceStatusResponse([], { compatibility: 2 }),
    );

    const result = await settings.get(AGENT);

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: { error: NEWER_WORKSPACE_SENTENCE, code: "NEWER_WORKSPACE" },
    });
    expect(sent).toEqual([]);
  });

  it("says a workspace on an older template has no switches on a platform that does not reach its chat app", async () => {
    const settings = createSuggestionSettings(
      createWorkspaceRoutes(
        () => async () => workspaceStatusResponse([]),
        () => null,
        "RELOAD_PAGE",
      ),
    );

    const result = await settings.get(AGENT);

    expect(result.ok ? null : result.body).toEqual({
      error: UNSUPPORTED_SENTENCE,
      detail: "the workspace has no such route",
      code: "UNSUPPORTED",
    });
  });
});

describe("a workspace's suggestion settings, on a template from before its own routes for them", () => {
  it("reads the switches from the chat app's settings, through the workspace pass-through", async () => {
    const { settings, sent } = harness(() =>
      forwardedResponse({
        settings: {
          ...ALL_ON,
          is_new_chat_suggestions_enabled: false,
          theme: "dark",
        },
      }),
    );

    const result = await settings.get(AGENT);

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { ...ALL_ON, is_new_chat_suggestions_enabled: false },
    });
    expect(sent).toEqual([
      {
        path: `/ui/api/passthrough/workspace/${AGENT}/chat/api/settings`,
        method: "GET",
        body: null,
      },
    ]);
  });

  it("writes only the switches named, and answers all of them as the chat app has them afterwards", async () => {
    const { settings, sent } = harness(() =>
      forwardedResponse({
        settings: { ...ALL_ON, is_next_step_suggestions_enabled: false },
      }),
    );

    const result = await settings.put(AGENT, {
      is_next_step_suggestions_enabled: false,
    });

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { ...ALL_ON, is_next_step_suggestions_enabled: false },
    });
    expect(sent).toEqual([
      {
        path: `/ui/api/passthrough/workspace/${AGENT}/chat/api/settings/suggestions`,
        method: "PUT",
        body: { is_next_step_suggestions_enabled: false },
      },
    ]);
  });

  it.each([404, 405])(
    "says the workspace predates the switches when its chat app has no such route (%d)",
    async (status) => {
      const { settings } = harness(() =>
        forwardedResponse({ detail: "Not Found" }, status),
      );

      const result = await settings.get(AGENT);

      expect(result).toEqual({
        ok: false,
        status: 502,
        body: {
          error: UNSUPPORTED_SENTENCE,
          detail: `the chat app has no such route (HTTP ${status})`,
          code: "UNSUPPORTED",
        },
        answeredBy: "upstream",
      });
    },
  );

  it("says the workspace predates the switches when its settings carry none", async () => {
    const { settings } = harness(() =>
      forwardedResponse({ settings: { theme: "dark" } }),
    );

    const result = await settings.get(AGENT);

    expect(result.ok).toBe(false);
    expect(result.ok ? null : result.body).toEqual({
      error: UNSUPPORTED_SENTENCE,
      detail: "the chat app's settings carry no suggestion switches",
      code: "UNSUPPORTED",
    });
  });

  it("says the workspace could not be reached when its chat app fails, in the chat app's own words when it gave some", async () => {
    const worded = harness(() =>
      forwardedResponse({ detail: "settings file is locked" }, 500),
    );
    const bare = harness(() =>
      forwardedTextResponse("Service Unavailable", 503),
    );

    const wordedResult = await worded.settings.get(AGENT);
    const bareResult = await bare.settings.get(AGENT);

    expect(wordedResult.ok ? null : wordedResult.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "the chat app answered settings file is locked",
      code: "UNREACHABLE",
    });
    expect(bareResult.ok ? null : bareResult.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "the chat app answered HTTP 503",
      code: "UNREACHABLE",
    });
  });

  it.each([
    ["an answer that is not an object", "[]"],
    ["an answer that is not JSON", "<html>"],
    [
      "a switch that is not a boolean",
      JSON.stringify({
        settings: { ...ALL_ON, is_new_chat_suggestions_enabled: "yes" },
      }),
    ],
  ])("says the workspace could not be reached for %s", async (_name, text) => {
    const { settings } = harness(() => forwardedTextResponse(text));

    const result = await settings.get(AGENT);

    expect(result.ok ? null : result.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "the chat app's answer could not be read",
      code: "UNREACHABLE",
    });
  });

  it("says the workspace could not be reached when the pass-through could not reach its chat app, or nothing answered", async () => {
    const undelivered = harness(() =>
      jsonResponse(
        {
          error: "Couldn't reach this workspace.",
          code: "UPSTREAM_UNREACHABLE",
          detail: "ConnectError",
        },
        502,
      ),
    );
    const silent = harness(() => {
      throw new TypeError("Failed to fetch");
    });

    const undeliveredResult = await undelivered.settings.get(AGENT);
    const silentResult = await silent.settings.put(AGENT, {
      is_new_chat_suggestions_enabled: true,
    });

    expect(undeliveredResult.ok ? null : undeliveredResult.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "ConnectError",
      code: "UNREACHABLE",
    });
    expect(silentResult.ok ? null : silentResult.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "HTTP 0",
      code: "UNREACHABLE",
    });
  });

  it("says the workspace could not be reached when the backend passes nothing on to it", async () => {
    const refusal = (): Response =>
      jsonResponse(
        {
          error: "This workspace was shared with you by someone else.",
          code: "not_owned",
        },
        403,
      );
    const { settings, sent } = harness(refusal, refusal);

    const result = await settings.get(AGENT);

    expect(result.ok ? null : result.body).toEqual({
      error: UNREACHABLE_SENTENCE,
      detail: "the app did not pass the request on (HTTP 403)",
      code: "UNREACHABLE",
    });
    expect(sent).toEqual([]);
  });

  it("answers a lapsed window login as the backend's own refusal, whether the status read or the route call met it", async () => {
    const lapse = (): Response =>
      jsonResponse({ error: "Not authenticated" }, 401);
    const atStatus = harness(lapse, lapse);
    const atCall = harness(lapse, SERVING);

    const atStatusResult = await atStatus.settings.get(AGENT);
    const atCallResult = await atCall.settings.put(AGENT, {
      is_new_chat_suggestions_enabled: false,
    });

    const refusal = {
      ok: false,
      status: 401,
      body: { error: "Not authenticated" },
      answeredBy: "backend",
    };
    expect(atStatusResult).toEqual(refusal);
    expect(atCallResult).toEqual(refusal);
    expect(atStatus.sent).toEqual([]);
    expect(atCall.sent.map((request) => request.path)).toEqual([ROUTE_PATH]);
  });
});
