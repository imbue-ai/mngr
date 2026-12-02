import type { RequestResult } from "../result";

/** What this installation knows that the home page shows beside an account's workspaces. */
export interface ComputerLanding {
  /** Removals under way, locked accounts, and whether discovery has finished. */
  extras(accountId: string): Promise<RequestResult>;
}
