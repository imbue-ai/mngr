import type { ComputerWindows } from "../../computer/windows";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopWindows(
  transport: DesktopTransport,
): ComputerWindows {
  return {
    switchAccount: (request) =>
      transport.request("/ui/api/windows/switch-account", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify(request),
      }),
    routeAccount: (path, query) => {
      const params = new URLSearchParams({ path, query });
      return transport.request(
        `/ui/api/windows/route-account?${params.toString()}`,
        { credentials: "same-origin" },
      );
    },
  };
}
