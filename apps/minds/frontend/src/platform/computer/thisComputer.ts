import type { RequestResult } from "../result";

/** Who this computer is, as a grant for its files or its commands names it,
 * and what it can do for a workspace: its device id and hostname, the user's
 * home directory, whether agents may run commands here, and whether a shared
 * folder can be kept in sync. */
export interface ComputerThisComputer {
  get(): Promise<RequestResult>;
}
