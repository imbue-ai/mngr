import type { ComputerBrowserImport } from "../../computer/browserImport";
import type { DesktopTransport } from "../transport";

const BROWSER_IMPORT_PATH = "/ui/api/settings/browser-import";

export function createDesktopBrowserImport(
  transport: DesktopTransport,
): ComputerBrowserImport {
  return {
    status: () =>
      transport.request(BROWSER_IMPORT_PATH, { credentials: "same-origin" }),
    run: () =>
      transport.request(BROWSER_IMPORT_PATH, {
        method: "POST",
        credentials: "same-origin",
      }),
    markOffered: () =>
      transport.request(`${BROWSER_IMPORT_PATH}/offered`, {
        method: "POST",
        credentials: "same-origin",
      }),
  };
}
