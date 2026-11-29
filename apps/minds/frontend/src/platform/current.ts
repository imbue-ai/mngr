// The adapter of the running app, created on first use.
//
// Models are constructed with the client they need and default to this
// adapter's, so a test hands a model a client over its own fake. A test of
// something that takes this adapter's own clears it between cases.

import type { PlatformAdapter } from "./adapter";
import { createDesktopAdapter } from "./desktop/adapter";

let current: PlatformAdapter | null = null;

export function getPlatform(): PlatformAdapter {
  current ??= createDesktopAdapter();
  return current;
}

/** Test-only: forget the adapter, and with it what its clients hold between
 * calls, so that the next case's first use makes a fresh one. */
export function clearPlatformForTests(): void {
  current = null;
}
