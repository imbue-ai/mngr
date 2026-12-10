// A message sent to one of a workspace's chats. The chat app delivers it to
// whichever agent is taking the chat's messages, or holds it while the chat
// is between agents.
//
// A platform that reaches the chat app sends through its own send route. The
// chat app admits a request from no other site, so a page a server serves
// sends through a route of the workspace's shell, which passes the message
// on, as the shell passes the suggestion switches on.

import { TextResponseBody, requestJson } from "../result";
import type { RequestOutcome } from "../result";
import { loginLapsedFailure, newerWorkspaceFailure } from "./refusals";
import type { CarrierAnswerReader, WorkspaceRoutes } from "./routes";
import type { WorkspaceServiceFetcher } from "./suggestionSettings";

export interface ChatMessage {
  text: string;
  /** Names the send: the chat app delivers one id once, however often it is
   * sent, so a message two clients both send reaches the agent once. */
  messageId: string;
}

/** Why a message did not get to its chat.
 *
 * - CHAT_NOT_FOUND: the chat app answered that the workspace has no such chat.
 * - NOT_REACHED: no answer came from the workspace: nothing answered, or
 *   whatever carried the request answered for itself with anything but the
 *   two refusals below.
 * - NOT_TAKEN: anything else: the chat app refused the message, the
 *   workspace serves no route for it or is too new for this build, or this
 *   client's login has lapsed. */
export type ChatMessageFailureKind =
  "CHAT_NOT_FOUND" | "NOT_REACHED" | "NOT_TAKEN";

export type ChatMessageFailure = {
  ok: false;
  kind: ChatMessageFailureKind;
} & RequestOutcome;

export type ChatMessageResult =
  { ok: true; status: number; body: unknown } | ChatMessageFailure;

export interface WorkspaceChatMessages {
  /** Send a message to the chat `chatId` of a workspace. One request, and no
   * second try: a workspace that is not reached is answered as a failure. */
  send(
    workspaceId: string,
    chatId: string,
    message: ChatMessage,
  ): Promise<ChatMessageResult>;
}

const CHAT_SERVICE_NAME = "chat";

const HTTP_NOT_FOUND = 404;
const HTTP_BAD_GATEWAY = 502;

function sendPath(chatId: string): string {
  return `/api/chats/${encodeURIComponent(chatId)}/message`;
}

/** `chatAppFetcher` reaches a workspace's chat app. `carriersOwnAnswer` says
 * when a response came from whatever carried the request there. */
export function createChatMessages(
  chatAppFetcher: WorkspaceServiceFetcher,
  carriersOwnAnswer: CarrierAnswerReader,
): WorkspaceChatMessages {
  return {
    send: async (workspaceId, chatId, message) => {
      const init: RequestInit = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: message.text,
          message_id: message.messageId,
        }),
      };
      let response: Response;
      try {
        response = await chatAppFetcher(workspaceId, CHAT_SERVICE_NAME)(
          sendPath(chatId),
          init,
        );
      } catch {
        return {
          ok: false,
          kind: "NOT_REACHED",
          status: 0,
          body: null,
          answeredBy: "nobody",
        };
      }
      const carrier = await carriersOwnAnswer(response);
      const result = await requestJson(() => Promise.resolve(response), "");
      if (result.ok) return result;
      if (result.status === 0 || typeof carrier === "string")
        return { ...result, kind: "NOT_REACHED" };
      // The chat app's own word that it has no such chat is a JSON refusal; a
      // 404 with any other body is not that route's answer.
      const isChatNotFound =
        carrier === null &&
        result.status === HTTP_NOT_FOUND &&
        result.body !== null &&
        !(result.body instanceof TextResponseBody);
      return {
        ...result,
        kind: isChatNotFound ? "CHAT_NOT_FOUND" : "NOT_TAKEN",
      };
    },
  };
}

function shellSendPath(chatId: string): string {
  return `/api/workspace/chats/${encodeURIComponent(chatId)}/message`;
}

/** The same send through the workspace's own routes, whose shell passes the
 * message on to the chat app and answers what it answers. A workspace whose
 * status does not name the operation is on a template from before the
 * route: nothing is sent to it, and the message is not sent any other way. */
export function createRouteChatMessages(
  routes: WorkspaceRoutes,
): WorkspaceChatMessages {
  return {
    send: async (workspaceId, chatId, message) => {
      const call = await routes.call(workspaceId, {
        operation: "chats.message.send",
        method: "POST",
        path: shellSendPath(chatId),
        body: { message: message.text, message_id: message.messageId },
      });
      if (call.isLoginLapsed)
        return { ...loginLapsedFailure<never>(), ok: false, kind: "NOT_TAKEN" };
      switch (call.reach) {
        case "NEWER_WORKSPACE":
          return {
            ...newerWorkspaceFailure<never>(routes.gettingCurrent),
            ok: false,
            kind: "NOT_TAKEN",
          };
        case "NOT_REACHED":
          return {
            ok: false,
            kind: "NOT_REACHED",
            status: 0,
            body: null,
            answeredBy: "nobody",
          };
        case "NOT_SERVED":
          return {
            ok: false,
            kind: "NOT_TAKEN",
            status: HTTP_NOT_FOUND,
            body: {
              detail: "the workspace serves no route for a message to a chat",
            },
            answeredBy: "upstream",
          };
        case "FAILED":
          return {
            ok: false,
            // The workspace still names the route, so its 404 is the chat
            // app's, passed on: it has no such chat.
            kind:
              call.status === HTTP_NOT_FOUND ? "CHAT_NOT_FOUND" : "NOT_TAKEN",
            status: call.status ?? HTTP_BAD_GATEWAY,
            body: { detail: call.failureDetail },
            answeredBy: "upstream",
          };
        case "SERVED":
          return call.refusal === null
            ? { ok: true, status: call.status ?? 200, body: call.answer }
            : {
                ok: false,
                kind: "NOT_TAKEN",
                status: call.refusal.status,
                body: call.refusal.body,
                answeredBy: "upstream",
              };
      }
    },
  };
}
