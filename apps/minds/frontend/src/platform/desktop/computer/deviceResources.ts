import type { ComputerDeviceResources } from "../../computer/deviceResources";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopDeviceResources(
  transport: DesktopTransport,
): ComputerDeviceResources {
  return {
    get: () =>
      transport.request("/ui/api/device-resources", {
        credentials: "same-origin",
      }),
    saveSettings: (settings) =>
      transport.request("/ui/api/device-resources/settings", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify(settings),
      }),
  };
}
