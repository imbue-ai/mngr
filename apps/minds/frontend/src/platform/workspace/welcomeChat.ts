import type { WelcomeChatLanding } from "../../models/welcomeChatArrival";
import type { RequestResult } from "../result";

/** The first chat of the workspace a create attempt builds, which the workspace opens itself. */
export interface WorkspaceWelcomeChat {
  /** Record how the cover over the new workspace came to lift, and after how long. */
  recordLanding(
    createAttemptId: string,
    landing: WelcomeChatLanding,
    waitedMs: number,
  ): Promise<RequestResult>;
}
