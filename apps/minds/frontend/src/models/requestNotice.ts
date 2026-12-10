// Telling an agent what was decided about a request it filed, for a machine
// that keeps its requests: such a machine records the verdict and tells no
// one, so whoever answered sends the notice to the request's chat.

import type { ResolutionWord } from "../machine/wording";
import type { PlatformAdapter } from "../platform/adapter";
import type { PermissionRequest } from "../platform/machine/operations";
import type { ChatMessageFailureKind } from "../platform/workspace/chatMessages";
import { responseDetails } from "./errors";

/** Whether an agent was told a verdict, and why not when it was not. */
export type AgentTold = "TOLD" | ChatMessageFailureKind;

/** Send `notice` to the chat of the agent that filed `request`, and say
 * whether the chat took it, or why it did not. Sent once: a workspace that
 * was not reached is not tried again, and its chat shows the verdict on the
 * request's card when it is next opened. */
export async function tellAgent(
  platform: PlatformAdapter,
  request: PermissionRequest,
  notice: string,
  resolution: ResolutionWord,
): Promise<AgentTold> {
  const sent = await platform.workspace.chatMessages.send(request.workspace_id, request.agent_id, {
    text: notice,
    // One id for a request's verdict, so two clients that both recorded it tell the agent once.
    messageId: `permission-${request.request_id}-${resolution}`,
  });
  if (sent.ok) return "TOLD";
  // The answer goes in the line's own text: the desktop keeps the console as text, where an object reads
  // "[object Object]".
  console.warn(
    `The notice of request ${request.request_id} did not get to chat ${request.agent_id} of workspace ` +
      `${request.workspace_id}: ${sent.kind}, answered by ${sent.answeredBy ?? "backend"}: ${responseDetails(sent)}`,
  );
  return sent.kind;
}
