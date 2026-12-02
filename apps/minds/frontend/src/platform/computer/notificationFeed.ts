import type { RequestResult } from "../result";

/** The feed of notifications this installation keeps. */
export interface ComputerNotificationFeed {
  /** Take one entry out of the feed. */
  clear(entryId: string): Promise<RequestResult>;
  /** Take every entry out of the feed. */
  clearAll(): Promise<RequestResult>;
}
