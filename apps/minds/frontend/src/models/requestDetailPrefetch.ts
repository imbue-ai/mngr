// Warms what a permission request's dialog is drawn from before the popup
// asks for it.
//
// Opening a request costs the request itself and, for a third-party service,
// a read of the workspace's machine, which for a remote machine is a round
// trip to it. Nothing in the "Waiting on you" row covers that (the row has a
// title and a reason; the dialog needs the service's accounts and its
// permissions), so the popup genuinely has to go and ask.
//
// It does not have to ask LATE, though. The row is on screen and pointed at
// well before it is clicked, so the read starts on the way in and the click
// finds it done or nearly so.

import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import { loadRequestMaterial } from "./requestMaterial";
import type { RequestMaterial } from "./requestMaterial";

/**
 * How long a warm may answer for. The gap it covers is a request arriving and
 * its reader opening it. Past that the popup is better off reading for itself:
 * the approval runs from what the warm read, and the machine's accounts, its
 * services and where the request is kept change underneath.
 */
const WARM_TTL_MS = 60_000;

interface Warm {
  startedAt: number;
  pending: Promise<RequestMaterial | null>;
}

/** In-flight and settled warms, by request id. Module-level because the
 * warming surface (the Permissions tab) and the surface that spends it (the
 * popup) are different components with no shared parent to hold it. */
const warmed = new Map<string, Warm>();

/** The warm for `id` that is still young enough to answer, or null. */
function liveWarm(id: string): Warm | null {
  const warm = warmed.get(id);
  if (warm === undefined) return null;
  if (Date.now() - warm.startedAt <= WARM_TTL_MS) return warm;
  warmed.delete(id);
  return null;
}

async function readMaterial(
  id: string,
  workspaceId: string,
  platform: PlatformAdapter,
): Promise<RequestMaterial | null> {
  // A warm is an optimization: a failure here is not reported anywhere, and
  // the popup's own read reports for real when the user actually opens it.
  try {
    const material = await loadRequestMaterial(platform, workspaceId, id);
    return material.kind === "UNAVAILABLE" || material.kind === "MACHINE_UNREADABLE" ? null : material;
  } catch {
    return null;
  }
}

/**
 * Start reading what `id`'s dialog is drawn from unless a live warm already
 * covers it. `workspaceId` is the workspace the request belongs to.
 *
 * Idempotent per id while the warm lives, so pointing at the same row
 * repeatedly costs one read -- the work behind it reaches the workspace's
 * machine, which is exactly what must not be repeated per mouse event.
 */
export function warmRequestDetail(id: string, workspaceId: string, platform: PlatformAdapter = getPlatform()): void {
  if (liveWarm(id) !== null) return;
  warmed.set(id, { startedAt: Date.now(), pending: readMaterial(id, workspaceId, platform) });
}

/**
 * The warm for `id`, or null when there is none live for it.
 *
 * Kept rather than consumed: closing the popup and opening the same request
 * again is a normal thing to do, and it should not be the slow one. A warm's
 * life ends with its age, with `forgetWarmedRequestDetails`, and with its
 * request dropping out of the pending set.
 */
export function readWarmedRequestDetail(id: string): Promise<RequestMaterial | null> | null {
  return liveWarm(id)?.pending ?? null;
}

/** Drop every warm. Called when a request is resolved or the Permissions pane
 * writes (what any of them offer can change with it). */
export function forgetWarmedRequestDetails(): void {
  warmed.clear();
}

/** Drop the warms for requests that are no longer pending, keeping the rest.
 * A request that has left the set cannot be opened, and its answer is stale. */
export function retainWarmedRequestDetails(pendingIds: readonly string[]): void {
  const keep = new Set(pendingIds);
  for (const id of [...warmed.keys()]) {
    if (!keep.has(id)) warmed.delete(id);
  }
}
