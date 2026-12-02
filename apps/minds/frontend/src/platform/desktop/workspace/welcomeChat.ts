import type { WorkspaceWelcomeChat } from "../../workspace/welcomeChat";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopWelcomeChat(
  transport: DesktopTransport,
): WorkspaceWelcomeChat {
  return {
    recordLanding: (createAttemptId, landing, waitedMs) =>
      transport.request(`/ui/api/create/attempts/${segment(createAttemptId)}/welcome-chat/landing`, {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({ landing, waited_ms: waitedMs }),
      }),
  };
}
