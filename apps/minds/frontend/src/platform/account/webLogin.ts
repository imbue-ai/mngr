import type { RequestResult } from "../result";

/** Signing in through the system browser. */
export interface AccountWebLogin {
  /** Start a sign-in, or join the one still waiting, and answer its flow. */
  start(): Promise<RequestResult>;
  /** How a sign-in's flow stands. */
  status(flowId: string): Promise<RequestResult>;
}
