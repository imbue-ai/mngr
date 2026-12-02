import type { RequestResult } from "../result";

/** The pictures a workspace is drawn with: its wallpaper and its apps' icons. */
export interface WorkspaceImages {
  /** Where one of the workspace's own apps' icon is served, at the version named. */
  appIconUrl(workspaceId: string, appName: string, version: string): string;
  /** Where the workspace's wallpaper is served, at the version named. */
  wallpaperUrl(workspaceId: string, version: string): string;
  /** Read the wallpaper from the workspace again. */
  refreshWallpaper(workspaceId: string): Promise<RequestResult>;
}
