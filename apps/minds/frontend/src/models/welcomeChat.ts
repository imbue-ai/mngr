// The new workspace's first chat. Every creation page asks the desktop client to seed its workspace with the
// first-run arrival (specs/onboarding-tweaks, 2.4): the workspace then owes its owner the provider page and opens
// its main chat on its own first conversation. The seed's body is the desktop client's, so the page sends none.

import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import { TextResponseBody } from "./errors";
import type { ResponseBody } from "./errors";
import type { WelcomeChatLanding } from "./welcomeChatArrival";

/**
 * What a refusal's body says, as a suffix for the error: the route's message and, on a
 * 502, the seeding script's own verdict under `detail`. Empty when the body carries neither.
 */
function refusalReason(body: ResponseBody): string {
  if (body === null || body instanceof TextResponseBody) return "";
  const parts = [body.error, body.detail].filter(
    (part): part is string => typeof part === "string" && part !== "",
  );
  return parts.length === 0 ? "" : `: ${parts.join(" -- ")}`;
}

/**
 * Ask for the attempt's workspace to be seeded. Resolves with the seeded chat's id once
 * the attempt is done, or with "" while it is still being built: the desktop client owes
 * the seed from then on and runs it when the attempt finishes.
 */
export async function postWelcomeChat(
  createAttemptId: string,
  platform: PlatformAdapter = getPlatform(),
): Promise<string> {
  const result = await platform.workspace.welcomeChat.seed(createAttemptId);
  if (!result.ok) {
    throw new Error(
      `Asking for the workspace's first chat failed (${result.status})${refusalReason(result.body)}`,
    );
  }
  const payload = result.body as { chat_id?: unknown } | null;
  if (typeof payload?.chat_id !== "string")
    throw new Error("Asking for the workspace's first chat answered without a chat id");
  return payload.chat_id;
}

/** Tell the desktop client how the cover over the new workspace came to lift, for its log. */
export async function postWelcomeChatLanding(
  createAttemptId: string,
  landing: WelcomeChatLanding,
  waitedMs: number,
): Promise<void> {
  const result = await getPlatform().workspace.welcomeChat.recordLanding(createAttemptId, landing, waitedMs);
  if (!result.ok) throw new Error(`Recording the landing in the workspace failed (${result.status})`);
}
