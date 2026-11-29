import type { RequestResult } from "../result";

/** The accounts signed in on this installation. */
export interface AccountSessions {
  signOut(accountId: string): Promise<RequestResult>;
  /** Where the account this page is for is chosen (`hasAccountChoicePage`),
   * which brings the browser back to this page as that account. "" on a
   * platform that has no such page. */
  chooseAccountUrl(): string;
}
