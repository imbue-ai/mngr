import type { AccountMasterPassword } from "../../account/masterPassword";
import { JSON_HEADERS } from "../paths";
import type { DesktopTransport } from "../transport";

export function createDesktopMasterPassword(
  transport: DesktopTransport,
): AccountMasterPassword {
  return {
    change: (newPassword, confirmPassword) =>
      transport.request("/_chrome/backup-password", {
        method: "POST",
        credentials: "same-origin",
        headers: JSON_HEADERS,
        body: JSON.stringify({
          new_password: newPassword,
          new_password_confirm: confirmPassword,
        }),
      }),
  };
}
