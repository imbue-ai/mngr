import type { ComputerNotificationFeed } from "../../computer/notificationFeed";
import type { RequestResult } from "../../result";
import type { DesktopTransport } from "../transport";

function feedAction(
  transport: DesktopTransport,
  path: string,
): Promise<RequestResult> {
  return transport.request(path, {
    method: "POST",
    credentials: "same-origin",
  });
}

export function createDesktopNotificationFeed(
  transport: DesktopTransport,
): ComputerNotificationFeed {
  return {
    clear: (entryId) =>
      feedAction(transport, `/ui/api/notifications/${entryId}/clear`),
    clearAll: () => feedAction(transport, "/ui/api/notifications/clear-all"),
  };
}
