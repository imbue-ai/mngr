import type { ComputerAppSettings } from "../../computer/appSettings";
import type { RequestResult } from "../../result";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

/** A write the backend refuses when the setting has changed since `version`
 * was read. */
function versionedWrite(
  transport: DesktopTransport,
  path: string,
  version: string,
  body: Record<string, unknown>,
): Promise<RequestResult> {
  return transport.request(path, {
    method: "POST",
    credentials: "same-origin",
    headers: { ...JSON_HEADERS, "If-Match": version },
    body: JSON.stringify(body),
  });
}

export function createDesktopAppSettings(
  transport: DesktopTransport,
): ComputerAppSettings {
  return {
    get: (accountId) =>
      transport.request(
        `/ui/api/settings?account=${encodeURIComponent(accountId)}`,
        { credentials: "same-origin" },
      ),
    setErrorReporting: (version, isEnabled) =>
      versionedWrite(transport, "/ui/api/settings/error-reporting", version, {
        report_unexpected_errors: isEnabled,
      }),
    setRemoteExecution: (version, isAllowed) =>
      versionedWrite(transport, "/ui/api/settings/remote-execution", version, {
        allow_agent_command_execution: isAllowed,
      }),
    setSignInBrowser: (browserId) =>
      transport.request("/ui/api/settings/sign-in-browser", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({ browser_id: browserId }),
      }),
    setNotificationStyle: (version, style) =>
      versionedWrite(transport, "/ui/api/settings/notifications", version, {
        style,
      }),
    sendTestNotification: () =>
      transport.request("/ui/api/settings/notifications/test", {
        method: "POST",
        credentials: "same-origin",
      }),
  };
}
