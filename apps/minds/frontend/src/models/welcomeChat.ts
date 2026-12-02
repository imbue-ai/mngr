// How the cover over a new workspace came to lift, told to the desktop client for its log.

import { getPlatform } from "../platform/current";
import type { WelcomeChatLanding } from "./welcomeChatArrival";

/** Tell the desktop client how the cover over the new workspace came to lift, for its log. */
export async function postWelcomeChatLanding(
  createAttemptId: string,
  landing: WelcomeChatLanding,
  waitedMs: number,
): Promise<void> {
  const result = await getPlatform().workspace.welcomeChat.recordLanding(createAttemptId, landing, waitedMs);
  if (!result.ok) throw new Error(`Recording the landing in the workspace failed (${result.status})`);
}
