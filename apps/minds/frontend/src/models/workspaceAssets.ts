// The per-workspace images the home page draws (specs/home-screen-redesign,
// 4.10 and 4.12): where an app's icon and a workspace's wallpaper are served,
// and the refresh that fetches a loaded workspace's wallpaper.

import type { UiWorkspaceApp } from "../generated/ui";
import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";

/** The served icon of an own app, or null when the app has no usable icon (a monogram stands in). */
export function appIconUrl(
  agentId: string,
  app: UiWorkspaceApp,
  platform: PlatformAdapter = getPlatform(),
): string | null {
  const version = app.icon_version ?? "";
  if (version === "") return null;
  return platform.workspace.images.appIconUrl(agentId, app.name, version);
}

/** The cached wallpaper of a workspace, or null when none is cached (the card is its accent tile). */
export function wallpaperUrl(
  agentId: string,
  wallpaperVersion: string,
  platform: PlatformAdapter = getPlatform(),
): string | null {
  if (wallpaperVersion === "") return null;
  return platform.workspace.images.wallpaperUrl(agentId, wallpaperVersion);
}

/** Ask the desktop to read the workspace's wallpaper now that the workspace is up; fire-and-forget. */
export async function requestWallpaperRefresh(
  agentId: string,
  platform: PlatformAdapter = getPlatform(),
): Promise<void> {
  const result = await platform.workspace.images.refreshWallpaper(agentId);
  if (result.ok) return;
  if (result.status === 0) console.warn(`[wallpaper] could not ask for a refresh of ${agentId}: no response arrived`);
  else console.warn(`[wallpaper] the refresh of ${agentId} was refused: HTTP ${result.status}`);
}
