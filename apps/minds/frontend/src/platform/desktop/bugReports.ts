// The desktop files a bug report through its backend, which collects what
// the report asks for from the user's computer and from the workspace it
// names, and sends the report on.

import type { PlatformBugReports } from "../bugReports/platform";
import { JSON_HEADERS } from "./paths";
import type { DesktopTransport } from "./transport";

export function createDesktopBugReports(
  transport: DesktopTransport,
): PlatformBugReports {
  return {
    file: (report) =>
      transport.request("/help/report", {
        credentials: "same-origin",
        method: "POST",
        headers: JSON_HEADERS,
        body: JSON.stringify(report),
      }),
  };
}
