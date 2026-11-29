import type { WorkspaceWelcomeChat } from "../../workspace/welcomeChat";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

function welcomeChatPath(createAttemptId: string): string {
  return `/ui/api/create/attempts/${segment(createAttemptId)}/welcome-chat`;
}

export function createDesktopWelcomeChat(
  transport: DesktopTransport,
): WorkspaceWelcomeChat {
  return {
    seed: (createAttemptId) =>
      transport.request(welcomeChatPath(createAttemptId), {
        method: "POST",
        credentials: "same-origin",
      }),
    recordLanding: (createAttemptId, landing, waitedMs) =>
      transport.request(`${welcomeChatPath(createAttemptId)}/landing`, {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({ landing, waited_ms: waitedMs }),
      }),
  };
}
