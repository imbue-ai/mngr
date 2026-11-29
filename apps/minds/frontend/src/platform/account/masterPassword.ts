import type { RequestResult } from "../result";

/** The master password the signed-in accounts' secrets sync under. */
export interface AccountMasterPassword {
  /** Change it for every account, and answer how each account's change went. */
  change(newPassword: string, confirmPassword: string): Promise<RequestResult>;
}
