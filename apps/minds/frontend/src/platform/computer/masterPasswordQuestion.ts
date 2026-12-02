import type { RequestResult } from "../result";

/** The question the backups of a workspace raise about a master password,
 * as this installation keeps its answer: whether to set one, asked when a
 * workspace that is not on Imbue Cloud is to be backed up under an account
 * that has none. */
export interface ComputerMasterPasswordQuestion {
  /** Record "Not now" for the account on this computer, which is not asked
   * again for it. */
  declineLocalBackups(accountId: string): Promise<RequestResult>;
}
