// A message sent to one of a workspace's chats. The chat app delivers it to
// whichever agent is taking the chat's messages, or holds it while the chat
// is between agents.
//
// A platform that reaches the chat app sends through its own send route. The
// chat app admits a request from no other site, so a page a server serves
// sends through a route of the workspace's shell, which passes the message
// on, as the shell passes the suggestion switches on.

import { requestJson } from "../result";
import type { ClientResult } from "../result";
import { loginLapsedFailure, newerWorkspaceFailure } from "./refusals";
import type { WorkspaceRoutes } from "./routes";
import type { WorkspaceServiceFetcher } from "./suggestionSettings";

export interface ChatMessage {
  text: string;
  /** Names the send: the chat app delivers one id once, however often it is
   * sent, so a message two clients both send reaches the agent once. */
  messageId: string;
}

export interface WorkspaceChatMessages {
  /** Send a message to the chat `chatId` of a workspace. One request, and no
   * second try: a workspace that is not reached is answered as a failure. */
  send(
    workspaceId: string,
    chatId: string,
    message: ChatMessage,
  ): Promise<ClientResult<unknown>>;
}

const CHAT_SERVICE_NAME = "chat";

function sendPath(chatId: string): string {
  return `/api/chats/${encodeURIComponent(chatId)}/message`;
}

/** `chatAppFetcher` reaches a workspace's chat app. */
export function createChatMessages(
  chatAppFetcher: WorkspaceServiceFetcher,
): WorkspaceChatMessages {
  return {
    send: (workspaceId, chatId, message) =>
      requestJson(
        chatAppFetcher(workspaceId, CHAT_SERVICE_NAME),
        sendPath(chatId),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            message: message.text,
            message_id: message.messageId,
          }),
        },
      ),
  };
}

function shellSendPath(chatId: string): string {
  return `/api/workspace/chats/${encodeURIComponent(chatId)}/message`;
}

const HTTP_NOT_FOUND = 404;
const HTTP_BAD_GATEWAY = 502;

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
      if (call.isLoginLapsed) return loginLapsedFailure();
      switch (call.reach) {
        case "NEWER_WORKSPACE":
          return newerWorkspaceFailure(routes.gettingCurrent);
        case "NOT_REACHED":
          return { ok: false, status: 0, body: null, answeredBy: "nobody" };
        case "NOT_SERVED":
          return {
            ok: false,
            status: HTTP_NOT_FOUND,
            body: { detail: "the workspace serves no route for a message to a chat" },
            answeredBy: "upstream",
          };
        case "FAILED":
          return {
            ok: false,
            status: call.status ?? HTTP_BAD_GATEWAY,
            body: { detail: call.failureDetail },
            answeredBy: "upstream",
          };
        case "SERVED":
          return call.refusal === null
            ? { ok: true, status: call.status ?? 200, body: call.answer }
            : {
                ok: false,
                status: call.refusal.status,
                body: call.refusal.body,
                answeredBy: "upstream",
              };
      }
    },
  };
}
