import type { AccountSettingsDocument } from "../../account/settingsDocument";
import { JSON_HEADERS, segment } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopSettingsDocument(
  transport: DesktopTransport,
): AccountSettingsDocument {
  return {
    put: (accountId, write) =>
      transport.request(`/ui/api/settings/${segment(accountId)}`, {
        method: "PUT",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify(write),
      }),
  };
}
