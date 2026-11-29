import type { WorkspaceImages } from "../../workspace/images";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

function workspacePath(workspaceId: string): string {
  return `/ui/api/workspaces/${segment(workspaceId)}`;
}

export function createDesktopImages(
  transport: DesktopTransport,
): WorkspaceImages {
  return {
    appIconUrl: (workspaceId, appName, version) =>
      `${workspacePath(workspaceId)}/apps/${segment(appName)}/icon.svg?v=${encodeURIComponent(version)}`,
    wallpaperUrl: (workspaceId, version) =>
      `${workspacePath(workspaceId)}/wallpaper?v=${encodeURIComponent(version)}`,
    refreshWallpaper: (workspaceId) =>
      transport.request(`${workspacePath(workspaceId)}/wallpaper/refresh`, {
        method: "POST",
        credentials: "same-origin",
      }),
  };
}
