// The adapter of the running app in the web build, where the build's
// configuration (vite.web.config.ts) resolves `current.ts` to this module.

import m from "mithril";
import type { PlatformAdapter } from "./adapter";
import { createWebAdapter } from "./web/adapter";

let current: PlatformAdapter | null = null;

export function getPlatform(): PlatformAdapter {
  current ??= createWebAdapter({ redraw: () => m.redraw() });
  return current;
}
