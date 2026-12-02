import type { RequestResult } from "../result";

/** Importing this computer's Chrome sign-ins, so a browser a sign-in opens is already logged in. */
export interface ComputerBrowserImport {
  /** Whether there is anything to import into, and whether the import has been offered yet. */
  status(): Promise<RequestResult>;
  /** Run the import, answering how it went. */
  run(): Promise<RequestResult>;
  /** Record that the import has been offered. */
  markOffered(): Promise<RequestResult>;
}
