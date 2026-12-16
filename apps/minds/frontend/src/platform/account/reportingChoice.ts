import type { ClientResult } from "../result";

/** The account's own choice on whether the client reports its errors, on a
 * platform where that choice is the account's (`hasAccountReportingChoice`).
 * An answer of null is an account that never gave one. */
export interface AccountReportingChoice {
  /** The answer the account has stored. */
  read(accountId: string): Promise<ClientResult<boolean | null>>;
  /** Store the account's answer, and answer it as stored. A no holds on this
   * client from the moment it is asked for, and a yes once it is stored. */
  write(
    accountId: string,
    isAllowed: boolean,
  ): Promise<ClientResult<boolean | null>>;
  /** Call `listener` with what another window of this client learned of an
   * account's stored answer. Answers a function that takes the listener off. */
  onLearnedElsewhere(
    listener: (accountId: string, answer: boolean | null) => void,
  ): () => void;
  /** Call `listener` with the account this window asks for its answer, and
   * with null while it asks none: now, and each time that changes. An
   * account that never answered is asked once a failure of the window's page
   * waits on its answer, and not before. Answers a function that takes the
   * listener off. */
  onAsked(listener: (accountId: string | null) => void): () => void;
}
