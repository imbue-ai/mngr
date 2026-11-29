import type { WelcomeChatLanding } from "../../models/welcomeChatArrival";
import type { RequestResult } from "../result";

/** The first chat of a new workspace, seeded for the create attempt that builds it. */
export interface WorkspaceWelcomeChat {
  /** Ask for the attempt's workspace to be seeded with its first chat. */
  seed(createAttemptId: string): Promise<RequestResult>;
  /** Record how the cover over the new workspace came to lift, and after how long. */
  recordLanding(
    createAttemptId: string,
    landing: WelcomeChatLanding,
    waitedMs: number,
  ): Promise<RequestResult>;
}
