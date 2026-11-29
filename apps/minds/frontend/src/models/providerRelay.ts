import { askComputer } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";

/** Whether the desktop is relaying a sign-in, and when it is not, why not if it said. */
export interface ProviderRelayAnswer {
  relay: boolean;
  reason?: string;
}

/**
 * Arms the desktop's relay for a workspace's provider sign-in.
 *
 * The backend validates the URL, listens on its loopback callback port, and opens the page in the
 * browser Settings names. Any failure -- a refused URL, a port it cannot bind, no reachable
 * backend -- reads as "cannot relay". A refusal the backend answered carries its reason, so the
 * workspace can start again on a fresh port when the port was taken; otherwise it signs in
 * manually.
 */
export async function armProviderRelay(
  workspaceId: string,
  flowId: string,
  url: string,
  platform: PlatformAdapter = getPlatform(),
): Promise<ProviderRelayAnswer> {
  const result = await askComputer(platform, "hasComputer", (computer) =>
    computer.providerRelay.arm(workspaceId, flowId, url),
  );
  if (!result.ok || result.body === null || typeof result.body !== "object") return { relay: false };
  const body = result.body as { relay?: unknown; reason?: unknown };
  if (body.relay === true) return { relay: true };
  return typeof body.reason === "string" ? { relay: false, reason: body.reason } : { relay: false };
}

/** Stop the relay for a workspace's sign-in that has ended. */
export function stopProviderRelay(
  workspaceId: string,
  flowId: string,
  platform: PlatformAdapter = getPlatform(),
): void {
  void askComputer(platform, "hasComputer", (computer) => computer.providerRelay.stop(workspaceId, flowId));
}
