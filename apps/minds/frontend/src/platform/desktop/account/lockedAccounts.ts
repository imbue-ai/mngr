import type { AccountLockedAccounts } from "../../account/lockedAccounts";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopLockedAccounts(
  transport: DesktopTransport,
): AccountLockedAccounts {
  return {
    unlock: (password) =>
      transport.request("/_chrome/sync-unlock", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({ password }),
      }),
  };
}
