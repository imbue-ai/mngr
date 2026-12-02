import type { RequestResult } from "../result";

/** Freeing an account's backup space, which this computer carries out. */
export interface ComputerBackupTrim {
  start(accountId: string): Promise<RequestResult>;
}
