// A workspace's suggestion switches: whether its chat offers suggested
// replies after a reply, and things to try on a new chat. The switches are
// the chat app's, and the workspace's own routes read and write them there:
// the workspace's shell passes each request on, so the chat app keeps the
// one lock on its settings and tells its open pages of a change.
//
// A workspace on a template from before those routes is asked through the
// chat app's own routes, on a platform that reaches them.

import { TextResponseBody, requestJson } from "../result";
import type { ClientResult, Fetcher, RequestResult } from "../result";
import { loginLapsedFailure, newerWorkspaceFailure } from "./refusals";
import type { WorkspaceRouteCall, WorkspaceRoutes } from "./routes";

/** The switches as they stand in the workspace. */
export interface SuggestionSwitches {
  is_next_step_suggestions_enabled: boolean;
  is_new_chat_suggestions_enabled: boolean;
}

export interface WorkspaceSuggestionSettings {
  /** The switches as they stand. */
  get(workspaceId: string): Promise<ClientResult<SuggestionSwitches>>;
  /** Change the switches named, and answer all of them as they stand afterwards. */
  put(
    workspaceId: string,
    change: Readonly<Partial<SuggestionSwitches>>,
  ): Promise<ClientResult<SuggestionSwitches>>;
}

/** How a request reaches one service of one workspace. */
export type WorkspaceServiceFetcher = (
  workspaceId: string,
  serviceName: string,
) => Fetcher;

const SUGGESTIONS_PATH = "/api/workspace/suggestions";
// What the route answers when no app of the workspace holds switches it can
// read: the workspace's chat app is from before them.
const HTTP_NOT_IMPLEMENTED = 501;

const CHAT_SERVICE_NAME = "chat";
const CHAT_SETTINGS_PATH = "/api/settings";
const CHAT_SUGGESTION_SETTINGS_PATH = "/api/settings/suggestions";

/** Why the switches could not be read or changed: the failure's `code`. */
export type SuggestionSettingsFailureKind = "UNREACHABLE" | "UNSUPPORTED";

const FAILURE_STATUS = 502;
const FAILURE_SENTENCES: Record<SuggestionSettingsFailureKind, string> = {
  // The chat app gave no usable answer: the workspace is down, starting, or failing.
  UNREACHABLE:
    "Couldn't reach this workspace's suggestion settings. Make sure it's running, then try again.",
  // The chat app answered, but it is from before the switches.
  UNSUPPORTED:
    "This workspace doesn't have suggestion settings yet. Update the workspace, then try again.",
};

// What a chat app with no such route answers: its template is from before the switches.
const MISSING_ROUTE_STATUSES: ReadonlySet<number> = new Set([404, 405]);
// The statuses with which whatever carried the request says it never reached the workspace.
const UNDELIVERED_STATUSES: ReadonlySet<number> = new Set([0, 502, 504]);

function failure(
  kind: SuggestionSettingsFailureKind,
  detail: string,
): ClientResult<SuggestionSwitches> {
  return {
    ok: false,
    status: FAILURE_STATUS,
    body: { error: FAILURE_SENTENCES[kind], detail, code: kind },
    answeredBy: "upstream",
  };
}

function detailOf(result: RequestResult): string {
  if (result.ok || result.body === null) return `HTTP ${result.status}`;
  const detail = (result.body as { detail?: unknown }).detail;
  return typeof detail === "string" && detail !== ""
    ? detail
    : `HTTP ${result.status}`;
}

/** The switches out of the chat app's answer to either settings route, or
 * which failure the answer is. */
function switchesFromAnswer(
  result: RequestResult,
): ClientResult<SuggestionSwitches> {
  if (!result.ok) {
    if (result.answeredBy !== "upstream") {
      // The request never reached the workspace. What carried it says why in
      // its own words, apart from a workspace it could not reach, which reads
      // as it does when the workspace itself fails.
      return UNDELIVERED_STATUSES.has(result.status)
        ? failure("UNREACHABLE", detailOf(result))
        : result;
    }
    if (MISSING_ROUTE_STATUSES.has(result.status))
      return failure(
        "UNSUPPORTED",
        `the chat app has no such route (HTTP ${result.status})`,
      );
    return failure("UNREACHABLE", `the chat app answered ${detailOf(result)}`);
  }
  const body = result.body;
  const isBodyUnreadable =
    body === null ||
    typeof body !== "object" ||
    Array.isArray(body) ||
    body instanceof TextResponseBody;
  if (isBodyUnreadable)
    return failure("UNREACHABLE", "the chat app's answer could not be read");
  const settings = (body as { settings?: unknown }).settings ?? {};
  if (typeof settings !== "object" || Array.isArray(settings))
    return failure("UNREACHABLE", "the chat app's answer could not be read");
  const {
    is_next_step_suggestions_enabled: nextStep,
    is_new_chat_suggestions_enabled: newChat,
  } = settings as Record<string, unknown>;
  const isUnreadable = [nextStep, newChat].some(
    (value) =>
      value !== undefined && value !== null && typeof value !== "boolean",
  );
  if (isUnreadable)
    return failure("UNREACHABLE", "the chat app's answer could not be read");
  if (typeof nextStep !== "boolean" || typeof newChat !== "boolean")
    return failure(
      "UNSUPPORTED",
      "the chat app's settings carry no suggestion switches",
    );
  return {
    ok: true,
    status: 200,
    body: {
      is_next_step_suggestions_enabled: nextStep,
      is_new_chat_suggestions_enabled: newChat,
    },
  };
}

/** The switches out of a call of either workspace route, or which failure
 * the call is; null for a workspace whose template is from before the route. */
function switchesFromCall(
  routes: WorkspaceRoutes,
  call: WorkspaceRouteCall<Partial<Record<keyof SuggestionSwitches, unknown>>>,
): ClientResult<SuggestionSwitches> | null {
  if (call.isLoginLapsed) return loginLapsedFailure();
  switch (call.reach) {
    case "NOT_SERVED":
      return null;
    case "NEWER_WORKSPACE":
      return newerWorkspaceFailure(routes.gettingCurrent);
    case "NOT_REACHED":
      return failure("UNREACHABLE", call.failureDetail);
    case "FAILED":
      return failure(
        call.status === HTTP_NOT_IMPLEMENTED ? "UNSUPPORTED" : "UNREACHABLE",
        call.failureDetail,
      );
    case "SERVED": {
      if (call.refusal !== null)
        return failure("UNREACHABLE", call.refusal.detail);
      const {
        is_next_step_suggestions_enabled: nextStep,
        is_new_chat_suggestions_enabled: newChat,
      } = call.answer ?? {};
      if (typeof nextStep !== "boolean" || typeof newChat !== "boolean")
        return failure(
          "UNREACHABLE",
          "the workspace's answer could not be read",
        );
      return {
        ok: true,
        status: 200,
        body: {
          is_next_step_suggestions_enabled: nextStep,
          is_new_chat_suggestions_enabled: newChat,
        },
      };
    }
  }
}

/** `chatAppFetcher`, when given, reaches the chat app of a workspace on a
 * template from before the workspace's own suggestion routes.
 * CLEANUP: `chatAppFetcher` and everything that reads the chat app's own
 * answers goes once SECURITY_FLOOR_VERSION reaches the first template release
 * that serves `suggestions.read`. */
export function createSuggestionSettings(
  routes: WorkspaceRoutes,
  chatAppFetcher: WorkspaceServiceFetcher | null = null,
): WorkspaceSuggestionSettings {
  const askChatApp = async (
    workspaceId: string,
    path: string,
    init?: RequestInit,
  ): Promise<ClientResult<SuggestionSwitches>> => {
    if (chatAppFetcher === null)
      return failure("UNSUPPORTED", "the workspace has no such route");
    return switchesFromAnswer(
      await requestJson(
        chatAppFetcher(workspaceId, CHAT_SERVICE_NAME),
        path,
        init,
      ),
    );
  };
  return {
    get: async (workspaceId) =>
      switchesFromCall(
        routes,
        await routes.call(workspaceId, {
          operation: "suggestions.read",
          method: "GET",
          path: SUGGESTIONS_PATH,
        }),
      ) ?? askChatApp(workspaceId, CHAT_SETTINGS_PATH),
    put: async (workspaceId, change) =>
      switchesFromCall(
        routes,
        await routes.call(workspaceId, {
          operation: "suggestions.write",
          method: "PUT",
          path: SUGGESTIONS_PATH,
          body: { ...change },
        }),
      ) ??
      askChatApp(workspaceId, CHAT_SUGGESTION_SETTINGS_PATH, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(change),
      }),
  };
}
